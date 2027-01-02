from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.core.security import utcnow
from app.models.job import ProcessingJob
from app.models.meeting import AudioAsset, Meeting, Participant
from app.models.transcript import Speaker, SpeakerAssignment, Transcript, TranscriptSegment
from app.models.workspace import Workspace
from app.providers.embedding import EmbeddingProvider
from app.providers.llm import LLMProvider
from app.providers.transcription import (
    SegmentDraft,
    TinyASRSubprocessProvider,
    TranscriptionError,
    TranscriptionProvider,
    WordTimestamp,
    group_words_into_segments,
    merge_channel_segments_with_overlap,
)
from app.services.audio_processing import (
    AudioProcessingError,
    plan_audio_chunks,
    preprocess_audio_to_dir,
    temporary_audio_workdir,
)
from app.services.audit import record_audit_event
from app.services.intelligence_pipeline import execute_extract_stage
from app.services.jobs import (
    acquire_next_job,
    complete_job,
    enqueue_job,
    fail_job,
    heartbeat_job,
    recover_stale_leases,
    start_job,
    worker_owns_active_lease,
)
from app.services.search_indexing import enqueue_transcript_embed_job, execute_embed_stage
from app.services.storage import LocalAudioStorage

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class JobRunResult:
    job_id: uuid.UUID
    stage: str
    status: str
    detail: dict[str, Any]


def _default_provider(settings: Settings) -> TinyASRSubprocessProvider:
    return TinyASRSubprocessProvider(
        lib_path=settings.tinyasr_lib_path,
        model_path=settings.tinyasr_model_path,
        vad_path=settings.tinyasr_vad_path,
        threads=settings.tinyasr_threads,
        timeout_seconds=settings.tinyasr_subprocess_timeout_seconds,
    )


def _safe_delete_keys(
    storage: LocalAudioStorage,
    keys: list[str],
    *,
    context: str,
) -> None:
    """Attempt to remove every key independently, logging only safe exception types."""
    for key in keys:
        try:
            storage.delete(key)
        except Exception as exc:
            logger.warning(
                "Failed to remove audio asset during %s (%s).",
                context,
                type(exc).__name__,
            )


def _delete_unreferenced_keys(
    session_factory: sessionmaker[Session],
    storage: LocalAudioStorage,
    keys: list[str],
    *,
    context: str,
) -> None:
    """Delete only storage keys not referenced by any committed ``AudioAsset`` row."""
    if not keys:
        return
    try:
        with session_factory() as db:
            referenced = set(
                db.execute(select(AudioAsset.storage_key).where(AudioAsset.storage_key.in_(keys)))
                .scalars()
                .all()
            )
    except Exception as exc:
        logger.warning(
            "Skipping audio cleanup during %s because reference check failed (%s).",
            context,
            type(exc).__name__,
        )
        return
    unreferenced = [key for key in keys if key not in referenced]
    if unreferenced:
        _safe_delete_keys(storage, unreferenced, context=context)


_worker_owns_active_lease = worker_owns_active_lease


def _lock_job(db: Session, job_id: uuid.UUID) -> ProcessingJob | None:
    """Lock and freshly reload a ``ProcessingJob`` row before mutating state."""
    return db.execute(
        select(ProcessingJob)
        .where(ProcessingJob.id == job_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()


def _execute_normalize_stage(
    session_factory: sessionmaker[Session],
    *,
    job_id: uuid.UUID,
    worker_id: str,
    settings: Settings,
    storage: LocalAudioStorage,
) -> JobRunResult:
    # Phase A: short DB transaction to gather inputs & mark running.
    with session_factory() as db:
        job = _lock_job(db, job_id)
        if not _worker_owns_active_lease(job, worker_id):
            db.rollback()
            return JobRunResult(
                job_id=job_id,
                stage="normalize",
                status="lease_lost",
                detail={"error_code": "lease_lost"},
            )
        assert job is not None
        meeting = db.execute(select(Meeting).where(Meeting.id == job.meeting_id)).scalar_one()
        if job.audio_asset_id is None:
            fail_job(
                db,
                job=job,
                error_code="missing_audio_asset",
                error_detail="Normalize job has no associated audio asset.",
                retryable=False,
            )
            meeting.status = "failed"
            db.commit()
            return JobRunResult(job_id=job.id, stage="normalize", status=job.status, detail={})

        source_asset = db.execute(
            select(AudioAsset).where(
                AudioAsset.id == job.audio_asset_id,
                AudioAsset.workspace_id == job.workspace_id,
            )
        ).scalar_one_or_none()
        if source_asset is None:
            fail_job(
                db,
                job=job,
                error_code="audio_asset_not_found",
                error_detail="Source audio asset no longer exists.",
                retryable=False,
            )
            meeting.status = "failed"
            db.commit()
            return JobRunResult(job_id=job.id, stage="normalize", status=job.status, detail={})

        start_job(db, job=job, worker_id=worker_id)
        meeting.status = "processing"
        workspace_id = job.workspace_id
        meeting_id = job.meeting_id
        source_asset_id = source_asset.id
        source_storage_key = source_asset.storage_key
        source_filename = source_asset.original_filename
        ws_quota_bytes = int(
            db.execute(
                select(Workspace.storage_quota_bytes).where(Workspace.id == workspace_id)
            ).scalar_one()
        )
        db.commit()

    # Phase B: outside DB transaction — run ffprobe, stereo check, FFmpeg normalization.
    source_path = storage.resolve_safe_path(source_storage_key)
    saved_derived: list[tuple[uuid.UUID, str, str, int, int, float, dict[str, Any], str]] = []
    derived_total_bytes = 0
    try:
        with temporary_audio_workdir() as work_dir_str:
            from pathlib import Path

            result = preprocess_audio_to_dir(
                source_path,
                Path(work_dir_str),
                ffmpeg_bin=settings.ffmpeg_bin,
                ffprobe_bin=settings.ffprobe_bin,
                probe_timeout_seconds=settings.audio_probe_timeout_seconds,
                preprocess_timeout_seconds=settings.audio_preprocess_timeout_seconds,
                max_duration_seconds=settings.audio_max_duration_seconds,
                enable_dynaudnorm=settings.audio_enable_dynaudnorm,
                stereo_correlation_threshold=settings.audio_stereo_correlation_threshold,
            )
            derived_total_bytes = sum(out.path.stat().st_size for out in result.derived_files)
            if derived_total_bytes > ws_quota_bytes:
                raise AudioProcessingError(
                    code="workspace_quota_exceeded",
                    message="Normalized audio exceeds workspace storage quota.",
                    status_code=413,
                    retryable=False,
                )
            for out in result.derived_files:
                new_id = uuid.uuid4()
                with open(out.path, "rb") as fh:
                    stored = storage.save_stream(
                        workspace_id=workspace_id,
                        asset_id=new_id,
                        stream=fh,
                        original_filename=f"{out.kind}.wav",
                        max_bytes=ws_quota_bytes,
                        allowed_extensions=frozenset({".wav"}),
                    )
                saved_derived.append(
                    (
                        new_id,
                        out.kind,
                        stored.storage_key,
                        out.sample_rate,
                        out.channels,
                        out.duration_seconds,
                        out.metadata,
                        stored.sha256,
                    )
                )
    except AudioProcessingError as exc:
        with session_factory() as db:
            job = db.execute(
                select(ProcessingJob)
                .where(ProcessingJob.id == job_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            ).scalar_one_or_none()
            if not _worker_owns_active_lease(job, worker_id):
                db.rollback()
                _delete_unreferenced_keys(
                    session_factory,
                    storage,
                    [key for _, _, key, *_ in saved_derived],
                    context="normalize lease-lost error cleanup",
                )
                return JobRunResult(
                    job_id=job_id,
                    stage="normalize",
                    status="lease_lost",
                    detail={"error_code": "lease_lost"},
                )
            assert job is not None
            meeting = db.execute(select(Meeting).where(Meeting.id == meeting_id)).scalar_one()
            fail_job(
                db,
                job=job,
                error_code=exc.code,
                error_detail=exc.message,
                retryable=exc.retryable,
            )
            if job.status == "failed":
                meeting.status = "failed"
            db.commit()
            result_status = job.status
        _delete_unreferenced_keys(
            session_factory,
            storage,
            [key for _, _, key, *_ in saved_derived],
            context="normalize error cleanup",
        )
        return JobRunResult(
            job_id=job_id,
            stage="normalize",
            status=result_status,
            detail={"error_code": exc.code},
        )
    except Exception:
        _delete_unreferenced_keys(
            session_factory,
            storage,
            [key for _, _, key, *_ in saved_derived],
            context="unexpected normalize error cleanup",
        )
        raise

    # Phase C: short DB transaction to lock workspace quota, replace derived assets, enqueue.
    old_keys: list[str] = []
    quota_exceeded = False
    lease_lost = False
    committed = False
    new_keys = [key for _, _, key, *_ in saved_derived]
    try:
        with session_factory() as db:
            locked_ws = db.execute(
                select(Workspace).where(Workspace.id == workspace_id).with_for_update()
            ).scalar_one()
            job = _lock_job(db, job_id)
            if not _worker_owns_active_lease(job, worker_id):
                lease_lost = True
                db.rollback()
            else:
                assert job is not None
                meeting = db.execute(select(Meeting).where(Meeting.id == meeting_id)).scalar_one()
                source_asset = db.execute(
                    select(AudioAsset).where(AudioAsset.id == source_asset_id)
                ).scalar_one()

                existing_derived = (
                    db.execute(
                        select(AudioAsset).where(
                            AudioAsset.meeting_id == meeting_id,
                            AudioAsset.source_asset_id == source_asset_id,
                            AudioAsset.kind.in_(
                                ("normalized_mono", "normalized_ch0", "normalized_ch1")
                            ),
                        )
                    )
                    .scalars()
                    .all()
                )
                old_ids = [old.id for old in existing_derived]
                used_stmt = select(func.coalesce(func.sum(AudioAsset.size_bytes), 0)).where(
                    AudioAsset.workspace_id == workspace_id
                )
                if old_ids:
                    used_stmt = used_stmt.where(AudioAsset.id.notin_(old_ids))
                kept_bytes = int(db.execute(used_stmt).scalar_one())
                if kept_bytes + derived_total_bytes > locked_ws.storage_quota_bytes:
                    quota_exceeded = True
                    fail_job(
                        db,
                        job=job,
                        error_code="workspace_quota_exceeded",
                        error_detail="Normalized audio exceeds remaining workspace storage quota.",
                        retryable=False,
                    )
                    meeting.status = "failed"
                    db.commit()
                    committed = True
                else:
                    for old in existing_derived:
                        old_keys.append(old.storage_key)
                        db.delete(old)
                    db.flush()

                    source_asset.sample_rate = result.inspection.sample_rate
                    source_asset.channels = result.inspection.channels
                    source_asset.duration_seconds = result.inspection.duration_seconds
                    source_asset.metadata_json = {
                        **result.inspection.to_metadata(),
                        "stereo_analysis": result.stereo_analysis.to_metadata(),
                    }
                    meeting.duration_seconds = result.inspection.duration_seconds

                    for (
                        new_id,
                        kind,
                        storage_key,
                        sample_rate,
                        channels,
                        duration_s,
                        metadata,
                        sha256,
                    ) in saved_derived:
                        file_size = storage.resolve_safe_path(storage_key).stat().st_size
                        db.add(
                            AudioAsset(
                                id=new_id,
                                workspace_id=workspace_id,
                                meeting_id=meeting_id,
                                kind=kind,
                                storage_key=storage_key,
                                original_filename=f"{source_filename}.{kind}.wav"[:180],
                                sha256=sha256,
                                mime_type="audio/wav",
                                size_bytes=file_size,
                                sample_rate=sample_rate,
                                channels=channels,
                                duration_seconds=duration_s,
                                source_asset_id=source_asset_id,
                                metadata_json=metadata,
                            )
                        )

                    checkpoint: dict[str, Any] = {
                        "source_asset_id": str(source_asset_id),
                        "derived_kinds": [item[1] for item in saved_derived],
                        "stereo_mode": (
                            "split_channels" if result.stereo_analysis.is_dual_speaker else "mono"
                        ),
                        "dynaudnorm_applied": result.dynaudnorm_applied,
                        "preprocess_elapsed_s": result.elapsed_seconds,
                    }
                    complete_job(db, job=job, worker_id=worker_id, checkpoint=checkpoint)
                    meeting.status = "queued"
                    tx_job, _ = enqueue_job(
                        db,
                        workspace_id=workspace_id,
                        meeting_id=meeting_id,
                        audio_asset_id=source_asset_id,
                        stage="transcribe",
                        idempotency_key=f"transcribe:{source_asset_id}",
                        max_attempts=settings.job_default_max_attempts,
                        created_by=job.created_by,
                    )
                    record_audit_event(
                        db,
                        event_type="audio.normalized",
                        resource_type="audio_asset",
                        workspace_id=workspace_id,
                        actor_type="system",
                        outcome="succeeded",
                        resource_id=source_asset_id,
                        metadata={
                            "job_id": str(job_id),
                            "meeting_id": str(meeting_id),
                            "derived_count": len(saved_derived),
                            "stereo_mode": checkpoint["stereo_mode"],
                            "dynaudnorm_applied": result.dynaudnorm_applied,
                        },
                    )
                    next_job_id = str(tx_job.id)
                    db.commit()
                    committed = True
    except Exception:
        if not committed:
            _delete_unreferenced_keys(
                session_factory,
                storage,
                new_keys,
                context="normalize commit failure cleanup",
            )
            lost_in_handler = False
            try:
                with session_factory() as fail_db:
                    failed_job = fail_db.execute(
                        select(ProcessingJob)
                        .where(ProcessingJob.id == job_id)
                        .with_for_update()
                        .execution_options(populate_existing=True)
                    ).scalar_one_or_none()
                    if _worker_owns_active_lease(failed_job, worker_id):
                        assert failed_job is not None
                        fail_job(
                            fail_db,
                            job=failed_job,
                            error_code="normalize_persist_failed",
                            error_detail="Failed to persist normalized audio metadata.",
                            retryable=True,
                        )
                        if failed_job.status == "failed":
                            mtg = fail_db.execute(
                                select(Meeting).where(Meeting.id == meeting_id)
                            ).scalar_one_or_none()
                            if mtg is not None:
                                mtg.status = "failed"
                        fail_db.commit()
                    else:
                        fail_db.rollback()
                        lost_in_handler = True
                        logger.warning("Skipping normalize failure state update after lease loss.")
            except Exception as state_exc:
                logger.warning(
                    "Failed to record normalize failure state (%s).",
                    type(state_exc).__name__,
                )
            if lost_in_handler:
                return JobRunResult(
                    job_id=job_id,
                    stage="normalize",
                    status="lease_lost",
                    detail={"error_code": "lease_lost"},
                )
        raise

    if lease_lost:
        _delete_unreferenced_keys(
            session_factory,
            storage,
            new_keys,
            context="normalize lease-lost cleanup",
        )
        return JobRunResult(
            job_id=job_id,
            stage="normalize",
            status="lease_lost",
            detail={"error_code": "lease_lost"},
        )

    if quota_exceeded:
        _delete_unreferenced_keys(
            session_factory,
            storage,
            new_keys,
            context="normalize quota rejection cleanup",
        )
        return JobRunResult(
            job_id=job_id,
            stage="normalize",
            status="failed",
            detail={"error_code": "workspace_quota_exceeded"},
        )

    _delete_unreferenced_keys(
        session_factory,
        storage,
        old_keys,
        context="replaced derived audio cleanup",
    )

    return JobRunResult(
        job_id=job_id,
        stage="normalize",
        status="completed",
        detail={"next_job_id": next_job_id, **checkpoint},
    )


def _execute_transcribe_stage(
    session_factory: sessionmaker[Session],
    *,
    job_id: uuid.UUID,
    worker_id: str,
    settings: Settings,
    storage: LocalAudioStorage,
    provider: TranscriptionProvider,
) -> JobRunResult:
    # Phase A: short DB transaction to gather inputs & mark running.
    with session_factory() as db:
        job = _lock_job(db, job_id)
        if not _worker_owns_active_lease(job, worker_id):
            db.rollback()
            return JobRunResult(
                job_id=job_id,
                stage="transcribe",
                status="lease_lost",
                detail={"error_code": "lease_lost"},
            )
        assert job is not None
        meeting = db.execute(select(Meeting).where(Meeting.id == job.meeting_id)).scalar_one()
        participants = (
            db.execute(select(Participant.display_name).where(Participant.meeting_id == meeting.id))
            .scalars()
            .all()
        )
        source_asset_id = job.audio_asset_id
        derived_query = select(AudioAsset).where(
            AudioAsset.meeting_id == meeting.id,
            AudioAsset.workspace_id == job.workspace_id,
            AudioAsset.kind.in_(("normalized_mono", "normalized_ch0", "normalized_ch1")),
        )
        if source_asset_id is not None:
            derived_query = derived_query.where(AudioAsset.source_asset_id == source_asset_id)
        derived_assets = db.execute(derived_query.order_by(AudioAsset.kind.asc())).scalars().all()

        if not derived_assets:
            fail_job(
                db,
                job=job,
                error_code="missing_normalized_audio",
                error_detail="No normalized audio assets found for transcription.",
                retryable=False,
            )
            meeting.status = "failed"
            db.commit()
            return JobRunResult(job_id=job.id, stage="transcribe", status=job.status, detail={})

        start_job(db, job=job, worker_id=worker_id)
        meeting.status = "processing"
        workspace_id = job.workspace_id
        meeting_id = meeting.id
        meeting_title = meeting.title
        meeting_lang = meeting.language or "en"
        context_description = ", ".join(participants) if participants else None
        channels_to_run: list[tuple[str, int | None, str, float | None]] = []
        for asset in derived_assets:
            ch = (
                0
                if asset.kind == "normalized_ch0"
                else 1
                if asset.kind == "normalized_ch1"
                else None
            )
            channels_to_run.append((asset.kind, ch, asset.storage_key, asset.duration_seconds))
        duration_seconds = max((d for *_, d in channels_to_run if d is not None), default=None)
        db.commit()

    # Phase B: outside DB transaction — chunk & transcribe sequentially per channel.
    all_channel_segments: list[SegmentDraft] = []
    model_version: str | None = None
    resolved_language = meeting_lang
    total_chunks_processed = 0
    total_elapsed_s = 0.0
    max_peak_rss_mib: float | None = None
    chunk_summaries: list[dict[str, Any]] = []

    try:
        planned_per_channel = []
        total_chunks_all = 0
        for kind, ch_idx, storage_key, _dur in channels_to_run:
            wav_path = storage.resolve_safe_path(storage_key)
            chunks = plan_audio_chunks(
                wav_path,
                target_chunk_seconds=settings.audio_chunk_target_seconds,
                max_chunk_seconds=settings.audio_chunk_max_seconds,
            )
            planned_per_channel.append((kind, ch_idx, wav_path, chunks))
            total_chunks_all += len(chunks)

        for kind, ch_idx, wav_path, chunks in planned_per_channel:
            channel_words: list[WordTimestamp] = []
            for chunk in chunks:
                # Quick heartbeat + cooperative cancellation check between chunks.
                with session_factory() as db:
                    job = _lock_job(db, job_id)
                    if not _worker_owns_active_lease(job, worker_id):
                        db.rollback()
                        return JobRunResult(
                            job_id=job_id,
                            stage="transcribe",
                            status="lease_lost",
                            detail={"error_code": "lease_lost"},
                        )
                    assert job is not None
                    if job.cancel_requested_at is not None:
                        job.status = "cancelled"
                        job.lease_owner = None
                        job.lease_expires_at = None
                        job.finished_at = utcnow()
                        record_audit_event(
                            db,
                            event_type="job.cancelled",
                            resource_type="processing_job",
                            workspace_id=workspace_id,
                            actor_type="system",
                            outcome="succeeded",
                            resource_id=job_id,
                            metadata={
                                "stage": "transcribe",
                                "cancel_mode": "worker_finalized",
                                "completed_chunks": total_chunks_processed,
                                "meeting_id": str(meeting_id),
                            },
                        )
                        db.commit()
                        return JobRunResult(
                            job_id=job_id,
                            stage="transcribe",
                            status="cancelled",
                            detail={"completed_chunks": total_chunks_processed},
                        )
                    if not heartbeat_job(
                        db,
                        job=job,
                        worker_id=worker_id,
                        lease_seconds=settings.job_default_lease_seconds,
                    ):
                        db.rollback()
                        return JobRunResult(
                            job_id=job_id,
                            stage="transcribe",
                            status="lease_lost",
                            detail={"error_code": "lease_lost"},
                        )
                    job.checkpoint = {
                        "channel": kind,
                        "completed_chunks": total_chunks_processed,
                        "total_chunks": total_chunks_all,
                    }
                    db.commit()

                chunk_result = provider.transcribe_chunk(
                    wav_path=wav_path,
                    chunk=chunk,
                    language=meeting_lang,
                    context_title=meeting_title,
                    context_description=context_description,
                )
                channel_words.extend(chunk_result.words)
                model_version = chunk_result.model_version
                resolved_language = chunk_result.language
                total_chunks_processed += 1
                total_elapsed_s += chunk_result.elapsed_seconds
                if chunk_result.peak_rss_mib is not None and (
                    max_peak_rss_mib is None or chunk_result.peak_rss_mib > max_peak_rss_mib
                ):
                    max_peak_rss_mib = chunk_result.peak_rss_mib
                chunk_summaries.append(
                    {
                        "channel": kind,
                        "chunk_index": chunk.chunk_index,
                        "offset_ms": chunk.offset_ms,
                        "duration_ms": chunk.duration_ms,
                        "word_count": len(chunk_result.words),
                        "elapsed_seconds": chunk_result.elapsed_seconds,
                        "peak_rss_mib": chunk_result.peak_rss_mib,
                    }
                )

            all_channel_segments.extend(group_words_into_segments(channel_words, channel=ch_idx))

        is_split_stereo = len(channels_to_run) > 1
        final_segments = (
            merge_channel_segments_with_overlap(all_channel_segments)
            if is_split_stereo
            else sorted(all_channel_segments, key=lambda s: (s.start_ms, s.end_ms))
        )
    except (AudioProcessingError, TranscriptionError) as exc:
        with session_factory() as db:
            job = _lock_job(db, job_id)
            if not _worker_owns_active_lease(job, worker_id):
                db.rollback()
                return JobRunResult(
                    job_id=job_id,
                    stage="transcribe",
                    status="lease_lost",
                    detail={"error_code": "lease_lost"},
                )
            assert job is not None
            meeting = db.execute(select(Meeting).where(Meeting.id == meeting_id)).scalar_one()
            fail_job(
                db,
                job=job,
                error_code=exc.code,
                error_detail=exc.message,
                retryable=exc.retryable,
            )
            if job.status == "failed":
                meeting.status = "failed"
            db.commit()
            return JobRunResult(
                job_id=job.id,
                stage="transcribe",
                status=job.status,
                detail={"error_code": exc.code},
            )

    # Phase C: short DB transaction for idempotent transcript & segment persistence.
    with session_factory() as db:
        job = _lock_job(db, job_id)
        if not _worker_owns_active_lease(job, worker_id):
            db.rollback()
            return JobRunResult(
                job_id=job_id,
                stage="transcribe",
                status="lease_lost",
                detail={"error_code": "lease_lost"},
            )
        assert job is not None
        meeting = db.execute(select(Meeting).where(Meeting.id == meeting_id)).scalar_one()

        existing_tx_query = select(Transcript).where(
            Transcript.meeting_id == meeting_id,
            Transcript.source == "tinyasr",
        )
        if source_asset_id is not None:
            existing_tx_query = existing_tx_query.where(
                Transcript.audio_asset_id == source_asset_id
            )
        transcript = db.execute(existing_tx_query).scalar_one_or_none()

        metadata_json: dict[str, Any] = {
            "stereo_mode": "split_channels" if is_split_stereo else "mono",
            "total_chunks": total_chunks_processed,
            "total_elapsed_seconds": round(total_elapsed_s, 4),
            "peak_rss_mib": max_peak_rss_mib,
            "chunks": chunk_summaries,
            "overlap_segment_count": sum(1 for seg in final_segments if seg.is_overlap),
        }

        if transcript is None:
            max_ver = int(
                db.execute(
                    select(func.coalesce(func.max(Transcript.version), 0)).where(
                        Transcript.meeting_id == meeting_id
                    )
                ).scalar_one()
            )
            # Mark prior active transcripts inactive before inserting the new active one.
            prev_active = (
                db.execute(
                    select(Transcript).where(
                        Transcript.meeting_id == meeting_id,
                        Transcript.is_active.is_(True),
                    )
                )
                .scalars()
                .all()
            )
            for row in prev_active:
                row.is_active = False
            db.flush()

            transcript = Transcript(
                workspace_id=workspace_id,
                meeting_id=meeting_id,
                audio_asset_id=source_asset_id,
                version=max_ver + 1,
                source="tinyasr",
                language=resolved_language,
                model_version=model_version,
                duration_seconds=duration_seconds,
                is_active=True,
                metadata_json=metadata_json,
                created_by=job.created_by,
            )
            db.add(transcript)
            db.flush()
        else:
            # Idempotent retry: replace segments on the same TinyASR transcript row.
            db.execute(
                delete(TranscriptSegment).where(TranscriptSegment.transcript_id == transcript.id)
            )
            transcript.language = resolved_language
            transcript.model_version = model_version
            transcript.duration_seconds = duration_seconds
            transcript.metadata_json = metadata_json
            db.flush()

        # Prepare default speakers for split stereo channels only (no fake diarization on mono).
        channel_speakers: dict[int, Speaker] = {}
        if is_split_stereo:
            for ch_idx, label, color in (
                (0, "Speaker Left", "amber"),
                (1, "Speaker Right", "sage"),
            ):
                sp = db.execute(
                    select(Speaker).where(
                        Speaker.meeting_id == meeting_id,
                        Speaker.label == label,
                    )
                ).scalar_one_or_none()
                if sp is None:
                    sp = Speaker(
                        workspace_id=workspace_id,
                        meeting_id=meeting_id,
                        label=label,
                        color_token=color,
                    )
                    db.add(sp)
                    db.flush()
                channel_speakers[ch_idx] = sp

        for seg_idx, seg in enumerate(final_segments):
            segment_row = TranscriptSegment(
                workspace_id=workspace_id,
                transcript_id=transcript.id,
                segment_index=seg_idx,
                start_ms=seg.start_ms,
                end_ms=seg.end_ms,
                raw_text=seg.text,
                display_text=seg.text,
                channel=seg.channel,
                is_overlap=seg.is_overlap,
                words_json=[w.to_dict() for w in seg.words],
            )
            db.add(segment_row)
            db.flush()
            if seg.channel is not None and seg.channel in channel_speakers:
                db.add(
                    SpeakerAssignment(
                        workspace_id=workspace_id,
                        segment_id=segment_row.id,
                        speaker_id=channel_speakers[seg.channel].id,
                        source="auto_channel",
                    )
                )

        checkpoint = {
            "transcript_id": str(transcript.id),
            "segment_count": len(final_segments),
            "total_chunks": total_chunks_processed,
            "total_elapsed_seconds": round(total_elapsed_s, 4),
            "peak_rss_mib": max_peak_rss_mib,
        }
        complete_job(db, job=job, worker_id=worker_id, checkpoint=checkpoint)
        meeting.status = "ready"
        record_audit_event(
            db,
            event_type="transcript.completed",
            resource_type="transcript",
            workspace_id=workspace_id,
            actor_type="system",
            outcome="succeeded",
            resource_id=transcript.id,
            metadata={
                "job_id": str(job_id),
                "meeting_id": str(meeting_id),
                "segment_count": len(final_segments),
                "total_chunks": total_chunks_processed,
                "stereo_mode": metadata_json["stereo_mode"],
            },
        )
        enqueue_transcript_embed_job(
            db,
            workspace_id=workspace_id,
            meeting_id=meeting_id,
            transcript_id=transcript.id,
            embedding_model=settings.ollama_embed_model,
            embedding_version=settings.embedding_version,
            max_attempts=settings.job_default_max_attempts,
            created_by=job.created_by,
            debounce_seconds=0,
            initial_state_status="pending",
            use_stable_idempotency_key=True,
        )
        db.commit()

    return JobRunResult(
        job_id=job_id,
        stage="transcribe",
        status="completed",
        detail=checkpoint,
    )


def run_next_job(
    session_factory: sessionmaker[Session],
    *,
    worker_id: str,
    settings: Settings,
    storage: LocalAudioStorage | None = None,
    transcription_provider: TranscriptionProvider | None = None,
    llm_provider: LLMProvider | None = None,
    embedding_provider: EmbeddingProvider | None = None,
) -> JobRunResult | None:
    """Acquire and execute at most one sequential job (normalize/transcribe/extract/embed)."""
    active_storage = storage or LocalAudioStorage(settings.storage_dir)
    active_provider = transcription_provider or _default_provider(settings)

    with session_factory() as db:
        recover_stale_leases(db)
        job = acquire_next_job(
            db,
            worker_id=worker_id,
            lease_seconds=settings.job_default_lease_seconds,
        )
        if job is None:
            db.commit()
            return None
        job_id = job.id
        stage = job.stage
        db.commit()

    if stage == "normalize":
        return _execute_normalize_stage(
            session_factory,
            job_id=job_id,
            worker_id=worker_id,
            settings=settings,
            storage=active_storage,
        )
    if stage == "transcribe":
        return _execute_transcribe_stage(
            session_factory,
            job_id=job_id,
            worker_id=worker_id,
            settings=settings,
            storage=active_storage,
            provider=active_provider,
        )
    if stage == "extract":
        final_status, detail = execute_extract_stage(
            session_factory,
            job_id=job_id,
            worker_id=worker_id,
            settings=settings,
            llm_provider=llm_provider,
        )
        return JobRunResult(job_id=job_id, stage="extract", status=final_status, detail=detail)
    if stage == "embed":
        final_status, detail = execute_embed_stage(
            session_factory,
            job_id=job_id,
            worker_id=worker_id,
            settings=settings,
            embedding_provider=embedding_provider,
        )
        return JobRunResult(job_id=job_id, stage="embed", status=final_status, detail=detail)

    # Remaining unimplemented stages fail explicitly.
    with session_factory() as db:
        job = _lock_job(db, job_id)
        if not _worker_owns_active_lease(job, worker_id):
            db.rollback()
            return JobRunResult(
                job_id=job_id,
                stage=stage,
                status="lease_lost",
                detail={"error_code": "lease_lost"},
            )
        assert job is not None
        fail_job(
            db,
            job=job,
            error_code="stage_not_implemented",
            error_detail=f"Worker stage '{stage}' is not implemented.",
            retryable=False,
        )
        db.commit()
        return JobRunResult(
            job_id=job_id,
            stage=stage,
            status=job.status,
            detail={"error_code": "stage_not_implemented"},
        )
