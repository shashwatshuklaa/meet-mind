from __future__ import annotations

import logging
import uuid
from collections.abc import Sequence
from datetime import timedelta
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.orm import Session, selectinload, sessionmaker

from app.core.config import Settings
from app.core.security import utcnow
from app.models.job import ProcessingJob
from app.models.meeting import Meeting
from app.models.search import (
    SearchChunkSegment,
    TranscriptIndexState,
    TranscriptSearchChunk,
)
from app.models.transcript import Transcript, TranscriptSegment
from app.providers.embedding import EmbeddingError, EmbeddingProvider, OllamaEmbeddingProvider
from app.services.audit import record_audit_event
from app.services.jobs import (
    complete_job,
    enqueue_job,
    fail_job,
    heartbeat_job,
    start_job,
    worker_owns_active_lease,
)
from app.services.search_chunking import (
    ChunkableSegment,
    SearchChunkDraft,
    build_search_chunks,
    compute_chunk_content_hash,
    compute_transcript_source_digest,
    normalize_segment_text,
)

logger = logging.getLogger(__name__)

DEFAULT_EMBED_DEBOUNCE_SECONDS = 10


def default_embedding_provider(settings: Settings) -> OllamaEmbeddingProvider:
    return OllamaEmbeddingProvider(
        base_url=settings.ollama_base_url,
        model=settings.ollama_embed_model,
        embedding_dim=settings.ollama_embed_dim,
        batch_size=settings.ollama_embed_batch_size,
        num_ctx=settings.ollama_embed_num_ctx,
        timeout_seconds=settings.ollama_embed_timeout_seconds,
        query_timeout_seconds=settings.ollama_embed_query_timeout_seconds,
        query_keep_alive=settings.ollama_embed_query_keep_alive,
    )


def _segments_to_chunkable(segments: Sequence[TranscriptSegment]) -> list[ChunkableSegment]:
    return [
        ChunkableSegment(
            segment_id=seg.id,
            transcript_id=seg.transcript_id,
            workspace_id=seg.workspace_id,
            segment_index=seg.segment_index,
            start_ms=seg.start_ms,
            end_ms=seg.end_ms,
            display_text=seg.display_text,
            channel=seg.channel,
            speaker_id=(
                seg.speaker_assignment.speaker_id if seg.speaker_assignment is not None else None
            ),
        )
        for seg in segments
    ]


def _upsert_index_state(
    db: Session,
    *,
    workspace_id: uuid.UUID,
    meeting_id: uuid.UUID,
    transcript_id: uuid.UUID,
    embedding_model: str,
    embedding_version: str,
    status: str,
    content_digest: str | None = None,
    chunk_count: int | None = None,
    last_indexed_at: Any = None,
    clear_error: bool = False,
    error_code: str | None = None,
    error_detail: str | None = None,
) -> TranscriptIndexState:
    state = db.execute(
        select(TranscriptIndexState).where(
            TranscriptIndexState.transcript_id == transcript_id,
            TranscriptIndexState.workspace_id == workspace_id,
            TranscriptIndexState.embedding_version == embedding_version,
        )
    ).scalar_one_or_none()
    if state is None:
        state = TranscriptIndexState(
            workspace_id=workspace_id,
            meeting_id=meeting_id,
            transcript_id=transcript_id,
            embedding_model=embedding_model,
            embedding_version=embedding_version,
            status=status,
            content_digest=content_digest,
            chunk_count=chunk_count if chunk_count is not None else 0,
            last_indexed_at=last_indexed_at,
            last_error_code=None if clear_error else error_code,
            last_error_detail=None
            if clear_error
            else (error_detail[:500] if error_detail else None),
        )
        db.add(state)
        db.flush()
        return state

    state.embedding_model = embedding_model
    state.status = status
    if content_digest is not None:
        state.content_digest = content_digest
    if chunk_count is not None:
        state.chunk_count = chunk_count
    if last_indexed_at is not None:
        state.last_indexed_at = last_indexed_at
    if clear_error:
        state.last_error_code = None
        state.last_error_detail = None
    elif error_code is not None or error_detail is not None:
        state.last_error_code = error_code[:64] if error_code else None
        state.last_error_detail = error_detail[:500] if error_detail else None
    state.updated_at = utcnow()
    db.flush()
    return state


def enqueue_transcript_embed_job(
    db: Session,
    *,
    workspace_id: uuid.UUID,
    meeting_id: uuid.UUID,
    transcript_id: uuid.UUID,
    embedding_model: str,
    embedding_version: str,
    max_attempts: int = 3,
    created_by: uuid.UUID | None = None,
    debounce_seconds: int = 0,
    initial_state_status: str = "pending",
    use_stable_idempotency_key: bool = False,
) -> tuple[ProcessingJob, bool]:
    """Queue an ``embed`` job, deduplicating against an already-queued job for the meeting."""
    queued_existing = db.execute(
        select(ProcessingJob).where(
            ProcessingJob.workspace_id == workspace_id,
            ProcessingJob.meeting_id == meeting_id,
            ProcessingJob.stage == "embed",
            ProcessingJob.status == "queued",
            ProcessingJob.cancel_requested_at.is_(None),
        )
    ).scalar_one_or_none()
    if queued_existing is not None:
        _upsert_index_state(
            db,
            workspace_id=workspace_id,
            meeting_id=meeting_id,
            transcript_id=transcript_id,
            embedding_model=embedding_model,
            embedding_version=embedding_version,
            status=initial_state_status,
        )
        return queued_existing, False

    key = (
        f"embed:{transcript_id}:{embedding_version}"
        if use_stable_idempotency_key
        else f"embed:{transcript_id}:{embedding_version}:{uuid.uuid4().hex[:12]}"
    )
    available_at = (
        utcnow() + timedelta(seconds=debounce_seconds) if debounce_seconds > 0 else utcnow()
    )
    job, created = enqueue_job(
        db,
        workspace_id=workspace_id,
        meeting_id=meeting_id,
        stage="embed",
        idempotency_key=key,
        max_attempts=max_attempts,
        created_by=created_by,
        available_at=available_at,
    )
    _upsert_index_state(
        db,
        workspace_id=workspace_id,
        meeting_id=meeting_id,
        transcript_id=transcript_id,
        embedding_model=embedding_model,
        embedding_version=embedding_version,
        status=initial_state_status,
    )
    return job, created


def _rebuild_chunk_from_remaining_segments(
    db: Session,
    *,
    chunk: TranscriptSearchChunk,
    embedding_version: str,
    exclude_segment_id: uuid.UUID | None = None,
) -> bool:
    """Rebuild chunk text/timestamps/hash from live segment ``display_text``.

    Returns True if the chunk remains non-empty and updated, or False if it was
    deleted because no non-empty text remains.
    """
    rows = db.execute(
        select(SearchChunkSegment, TranscriptSegment)
        .join(
            TranscriptSegment,
            (TranscriptSegment.id == SearchChunkSegment.segment_id)
            & (TranscriptSegment.transcript_id == SearchChunkSegment.transcript_id)
            & (TranscriptSegment.workspace_id == SearchChunkSegment.workspace_id),
        )
        .where(
            SearchChunkSegment.chunk_id == chunk.id,
            SearchChunkSegment.transcript_id == chunk.transcript_id,
            SearchChunkSegment.workspace_id == chunk.workspace_id,
        )
        .order_by(SearchChunkSegment.segment_order.asc())
    ).all()

    kept: list[TranscriptSegment] = []
    texts: list[str] = []
    for _link, seg in rows:
        if exclude_segment_id is not None and seg.id == exclude_segment_id:
            continue
        cleaned = normalize_segment_text(seg.display_text)
        if cleaned:
            kept.append(seg)
            texts.append(cleaned)

    if not kept:
        db.delete(chunk)
        db.flush()
        return False

    rebuilt = " ".join(texts).strip()
    chunk.content = rebuilt
    chunk.content_hash = compute_chunk_content_hash(
        content=rebuilt,
        embedding_version=embedding_version,
    )
    chunk.start_ms = min(seg.start_ms for seg in kept)
    chunk.end_ms = max(seg.end_ms for seg in kept)
    # Clear obsolete vector while keeping generated search_vector live for FTS.
    chunk.embedding_stale = True
    chunk.embedding = None
    chunk.updated_at = utcnow()
    db.flush()
    return True


def invalidate_on_segment_edit(
    db: Session,
    *,
    workspace_id: uuid.UUID,
    meeting_id: uuid.UUID,
    transcript_id: uuid.UUID,
    segment_id: uuid.UUID,
    embedding_model: str,
    embedding_version: str,
    max_attempts: int = 3,
    actor_id: uuid.UUID | None = None,
    debounce_seconds: int = DEFAULT_EMBED_DEBOUNCE_SECONDS,
) -> tuple[int, ProcessingJob]:
    """Synchronously update FTS text, mark affected vectors stale, and queue debounced reindex."""
    affected_chunks = (
        db.execute(
            select(TranscriptSearchChunk)
            .join(
                SearchChunkSegment,
                (SearchChunkSegment.chunk_id == TranscriptSearchChunk.id)
                & (SearchChunkSegment.transcript_id == TranscriptSearchChunk.transcript_id)
                & (SearchChunkSegment.workspace_id == TranscriptSearchChunk.workspace_id),
            )
            .where(
                SearchChunkSegment.segment_id == segment_id,
                SearchChunkSegment.transcript_id == transcript_id,
                SearchChunkSegment.workspace_id == workspace_id,
                TranscriptSearchChunk.embedding_version == embedding_version,
            )
        )
        .scalars()
        .all()
    )
    for chunk in affected_chunks:
        _rebuild_chunk_from_remaining_segments(
            db,
            chunk=chunk,
            embedding_version=embedding_version,
        )

    job, _ = enqueue_transcript_embed_job(
        db,
        workspace_id=workspace_id,
        meeting_id=meeting_id,
        transcript_id=transcript_id,
        embedding_model=embedding_model,
        embedding_version=embedding_version,
        max_attempts=max_attempts,
        created_by=actor_id,
        debounce_seconds=debounce_seconds,
        initial_state_status="stale",
    )
    return len(affected_chunks), job


def invalidate_on_speaker_change(
    db: Session,
    *,
    workspace_id: uuid.UUID,
    meeting_id: uuid.UUID,
    segment_ids: Sequence[uuid.UUID],
    embedding_model: str,
    embedding_version: str,
    max_attempts: int = 3,
    actor_id: uuid.UUID | None = None,
    debounce_seconds: int = DEFAULT_EMBED_DEBOUNCE_SECONDS,
) -> int:
    """Mark active transcripts containing changed segments stale and queue debounced reindex."""
    if not segment_ids:
        return 0

    transcript_ids = (
        db.execute(
            select(Transcript.id)
            .join(
                TranscriptSegment,
                (TranscriptSegment.transcript_id == Transcript.id)
                & (TranscriptSegment.workspace_id == Transcript.workspace_id),
            )
            .where(
                TranscriptSegment.id.in_(list(segment_ids)),
                Transcript.meeting_id == meeting_id,
                Transcript.workspace_id == workspace_id,
                Transcript.is_active.is_(True),
            )
            .distinct()
        )
        .scalars()
        .all()
    )
    for tx_id in transcript_ids:
        enqueue_transcript_embed_job(
            db,
            workspace_id=workspace_id,
            meeting_id=meeting_id,
            transcript_id=tx_id,
            embedding_model=embedding_model,
            embedding_version=embedding_version,
            max_attempts=max_attempts,
            created_by=actor_id,
            debounce_seconds=debounce_seconds,
            initial_state_status="stale",
        )
    return len(transcript_ids)


def handle_segment_deletion(
    db: Session,
    *,
    workspace_id: uuid.UUID,
    meeting_id: uuid.UUID,
    transcript_id: uuid.UUID,
    segment_id: uuid.UUID,
    embedding_model: str,
    embedding_version: str,
    max_attempts: int = 3,
    actor_id: uuid.UUID | None = None,
    debounce_seconds: int = DEFAULT_EMBED_DEBOUNCE_SECONDS,
) -> ProcessingJob:
    """Safely update chunks referencing a deleted segment before deleting the segment row."""
    segment = db.execute(
        select(TranscriptSegment).where(
            TranscriptSegment.id == segment_id,
            TranscriptSegment.transcript_id == transcript_id,
            TranscriptSegment.workspace_id == workspace_id,
        )
    ).scalar_one()

    affected_chunks = (
        db.execute(
            select(TranscriptSearchChunk)
            .join(
                SearchChunkSegment,
                (SearchChunkSegment.chunk_id == TranscriptSearchChunk.id)
                & (SearchChunkSegment.transcript_id == TranscriptSearchChunk.transcript_id)
                & (SearchChunkSegment.workspace_id == TranscriptSearchChunk.workspace_id),
            )
            .where(
                SearchChunkSegment.segment_id == segment_id,
                SearchChunkSegment.transcript_id == transcript_id,
                SearchChunkSegment.workspace_id == workspace_id,
            )
        )
        .scalars()
        .all()
    )
    for chunk in affected_chunks:
        if chunk.primary_segment_id == segment_id:
            db.delete(chunk)
        else:
            _rebuild_chunk_from_remaining_segments(
                db,
                chunk=chunk,
                embedding_version=embedding_version,
                exclude_segment_id=segment_id,
            )
    db.flush()
    db.delete(segment)
    db.flush()

    job, _ = enqueue_transcript_embed_job(
        db,
        workspace_id=workspace_id,
        meeting_id=meeting_id,
        transcript_id=transcript_id,
        embedding_model=embedding_model,
        embedding_version=embedding_version,
        max_attempts=max_attempts,
        created_by=actor_id,
        debounce_seconds=debounce_seconds,
        initial_state_status="stale",
    )
    return job


def _load_active_transcript_segments(
    db: Session,
    *,
    workspace_id: uuid.UUID,
    meeting_id: uuid.UUID,
) -> tuple[Transcript | None, list[TranscriptSegment]]:
    transcript = db.execute(
        select(Transcript)
        .options(
            selectinload(Transcript.segments).selectinload(TranscriptSegment.speaker_assignment)
        )
        .where(
            Transcript.meeting_id == meeting_id,
            Transcript.workspace_id == workspace_id,
            Transcript.is_active.is_(True),
        )
    ).scalar_one_or_none()
    if transcript is None:
        return None, []
    return transcript, list(transcript.segments)


def _persist_chunks_atomically(
    db: Session,
    *,
    workspace_id: uuid.UUID,
    meeting_id: uuid.UUID,
    transcript_id: uuid.UUID,
    embedding_model: str,
    embedding_version: str,
    embedding_dim: int,
    drafts: Sequence[SearchChunkDraft],
    vectors_by_hash: dict[str, list[float]],
) -> None:
    """Replace transcript chunks & segment mappings for this embedding version atomically."""
    # Remove existing rows for this transcript + version (cascades search_chunk_segments).
    # Replace cleanly inside one transaction so shifted chunk_index/primary_segment_id
    # never collide on unique constraints and partial failures roll back completely.
    db.execute(
        delete(TranscriptSearchChunk).where(
            TranscriptSearchChunk.transcript_id == transcript_id,
            TranscriptSearchChunk.workspace_id == workspace_id,
            TranscriptSearchChunk.embedding_version == embedding_version,
        )
    )
    db.flush()

    for draft in drafts:
        if draft.primary_segment_id not in draft.segment_ids:
            raise RuntimeError(
                f"Invariant violated: primary segment missing from chunk {draft.chunk_index}."
            )
        vector = vectors_by_hash.get(draft.content_hash)
        if vector is None:
            raise RuntimeError(
                f"Invariant violated: missing embedding vector for chunk {draft.chunk_index}."
            )

        chunk = TranscriptSearchChunk(
            workspace_id=workspace_id,
            meeting_id=meeting_id,
            transcript_id=transcript_id,
            primary_segment_id=draft.primary_segment_id,
            chunk_index=draft.chunk_index,
            start_ms=draft.start_ms,
            end_ms=draft.end_ms,
            content=draft.content,
            content_hash=draft.content_hash,
            embedding_model=embedding_model,
            embedding_version=embedding_version,
            embedding_dim=embedding_dim,
            embedding=vector,
            embedding_stale=False,
        )
        db.add(chunk)
        db.flush()

        for order, seg_id in enumerate(draft.segment_ids):
            db.add(
                SearchChunkSegment(
                    chunk_id=chunk.id,
                    segment_id=seg_id,
                    transcript_id=transcript_id,
                    workspace_id=workspace_id,
                    segment_order=order,
                )
            )
    db.flush()


def execute_embed_stage(
    session_factory: sessionmaker[Session],
    *,
    job_id: uuid.UUID,
    worker_id: str,
    settings: Settings,
    embedding_provider: EmbeddingProvider | None = None,
) -> tuple[str, dict[str, Any]]:
    """Run 3-stage transcript chunking & embedding indexing with zero open DB tx during inference.

    1. Read active transcript snapshot, mark index state ``indexing``, identify reusable vectors.
    2. Release DB transaction and call ``EmbeddingProvider.embed_documents`` in bounded batches.
    3. Re-enter DB transaction, verify lease/cancellation and source digest freshness, then
       atomically persist chunks, segment mappings, and ``indexed`` state.
    """
    provider = embedding_provider or default_embedding_provider(settings)
    embedding_version = settings.embedding_version
    embedding_model = provider.model_name
    embedding_dim = provider.embedding_dim

    # Phase A: short DB transaction — validate scoping, snapshot segments, reuse matching vectors.
    with session_factory() as db:
        job = db.execute(
            select(ProcessingJob)
            .where(ProcessingJob.id == job_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).scalar_one_or_none()
        if not worker_owns_active_lease(job, worker_id):
            db.rollback()
            return "lease_lost", {"error_code": "lease_lost"}
        assert job is not None
        meeting = db.execute(
            select(Meeting).where(
                Meeting.id == job.meeting_id,
                Meeting.workspace_id == job.workspace_id,
                Meeting.deleted_at.is_(None),
            )
        ).scalar_one_or_none()
        if meeting is None:
            fail_job(
                db,
                job=job,
                error_code="meeting_not_found",
                error_detail="Meeting does not exist in the job workspace.",
                retryable=False,
            )
            db.commit()
            return job.status, {"error_code": "meeting_not_found"}

        transcript, raw_segments = _load_active_transcript_segments(
            db,
            workspace_id=job.workspace_id,
            meeting_id=meeting.id,
        )
        if transcript is None:
            fail_job(
                db,
                job=job,
                error_code="missing_transcript",
                error_detail="No active transcript exists for this meeting.",
                retryable=False,
            )
            db.commit()
            return job.status, {"error_code": "missing_transcript"}

        if job.checkpoint and job.checkpoint.get("expected_transcript_id"):
            expected_tx = str(job.checkpoint["expected_transcript_id"])
            if expected_tx != str(transcript.id):
                fail_job(
                    db,
                    job=job,
                    error_code="invalid_transcript_scope",
                    error_detail=(
                        "Job transcript reference does not match active meeting transcript."
                    ),
                    retryable=False,
                )
                db.commit()
                return job.status, {"error_code": "invalid_transcript_scope"}

        start_job(db, job=job, worker_id=worker_id)

        workspace_id = job.workspace_id
        meeting_id = meeting.id
        transcript_id = transcript.id

        chunkable = _segments_to_chunkable(raw_segments)
        source_digest = compute_transcript_source_digest(chunkable)
        drafts = build_search_chunks(
            chunkable,
            embedding_version=embedding_version,
            target_chars=settings.search_chunk_target_chars,
            max_chars=settings.search_chunk_max_chars,
        )

        existing_rows = (
            db.execute(
                select(TranscriptSearchChunk).where(
                    TranscriptSearchChunk.transcript_id == transcript_id,
                    TranscriptSearchChunk.workspace_id == workspace_id,
                    TranscriptSearchChunk.embedding_version == embedding_version,
                )
            )
            .scalars()
            .all()
        )
        reusable_vectors: dict[str, list[float]] = {}
        for row in existing_rows:
            if (
                not row.embedding_stale
                and row.embedding is not None
                and row.embedding_model == embedding_model
                and row.embedding_dim == embedding_dim
            ):
                reusable_vectors[row.content_hash] = [float(v) for v in row.embedding]

        vectors_by_hash: dict[str, list[float]] = {}
        unique_to_embed: dict[str, str] = {}
        reused_count = 0
        for draft in drafts:
            if draft.content_hash in reusable_vectors:
                vectors_by_hash[draft.content_hash] = reusable_vectors[draft.content_hash]
                reused_count += 1
            elif draft.content_hash not in unique_to_embed:
                unique_to_embed[draft.content_hash] = draft.content

        _upsert_index_state(
            db,
            workspace_id=workspace_id,
            meeting_id=meeting_id,
            transcript_id=transcript_id,
            embedding_model=embedding_model,
            embedding_version=embedding_version,
            status="indexing",
            clear_error=True,
        )
        db.commit()

    # Phase B: outside DB transaction — sequential batched embedding inference.
    to_embed_items = list(unique_to_embed.items())
    batch_size = max(1, settings.ollama_embed_batch_size)
    batches = [
        to_embed_items[i : i + batch_size] for i in range(0, len(to_embed_items), batch_size)
    ]

    total_prompt_tokens = 0
    total_elapsed_s = 0.0
    embedded_count = 0
    try:
        for batch_idx, batch in enumerate(batches):
            with session_factory() as db:
                job = db.execute(
                    select(ProcessingJob)
                    .where(ProcessingJob.id == job_id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                ).scalar_one_or_none()
                if not worker_owns_active_lease(job, worker_id):
                    db.rollback()
                    return "lease_lost", {"error_code": "lease_lost"}
                assert job is not None
                if job.cancel_requested_at is not None:
                    job.status = "cancelled"
                    job.lease_owner = None
                    job.lease_expires_at = None
                    job.finished_at = utcnow()
                    job.updated_at = utcnow()
                    _upsert_index_state(
                        db,
                        workspace_id=workspace_id,
                        meeting_id=meeting_id,
                        transcript_id=transcript_id,
                        embedding_model=embedding_model,
                        embedding_version=embedding_version,
                        status="stale",
                    )
                    record_audit_event(
                        db,
                        event_type="job.cancelled",
                        resource_type="processing_job",
                        workspace_id=workspace_id,
                        actor_type="system",
                        outcome="succeeded",
                        resource_id=job_id,
                        metadata={
                            "stage": "embed",
                            "cancel_mode": "worker_finalized",
                            "completed_batches": batch_idx,
                            "meeting_id": str(meeting_id),
                        },
                    )
                    db.commit()
                    return "cancelled", {"cancelled": True, "completed_batches": batch_idx}

                if not heartbeat_job(
                    db,
                    job=job,
                    worker_id=worker_id,
                    lease_seconds=settings.job_default_lease_seconds,
                ):
                    db.rollback()
                    return "lease_lost", {"error_code": "lease_expired"}
                db.commit()

            is_last = batch_idx == len(batches) - 1
            batch_res = provider.embed_documents(
                [text for _h, text in batch],
                keep_alive=0 if is_last else None,
            )
            if len(batch_res.vectors) != len(batch):
                raise EmbeddingError(
                    code="embedding_count_mismatch",
                    message=(
                        f"Expected {len(batch)} embeddings, received {len(batch_res.vectors)}."
                    ),
                    retryable=True,
                )
            for (content_hash, _text), vec in zip(batch, batch_res.vectors, strict=True):
                vectors_by_hash[content_hash] = vec
            embedded_count += len(batch)
            total_prompt_tokens += batch_res.prompt_tokens
            total_elapsed_s += batch_res.elapsed_seconds
    except EmbeddingError as exc:
        with session_factory() as db:
            job = db.execute(
                select(ProcessingJob)
                .where(ProcessingJob.id == job_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            ).scalar_one_or_none()
            if worker_owns_active_lease(job, worker_id):
                assert job is not None
                fail_job(
                    db,
                    job=job,
                    error_code=exc.code,
                    error_detail=exc.message,
                    retryable=exc.retryable,
                )
                state_status = "failed" if job.status == "failed" else "stale"
                _upsert_index_state(
                    db,
                    workspace_id=workspace_id,
                    meeting_id=meeting_id,
                    transcript_id=transcript_id,
                    embedding_model=embedding_model,
                    embedding_version=embedding_version,
                    status=state_status,
                    error_code=exc.code,
                    error_detail=exc.message,
                )
                db.commit()
                return job.status, {"error_code": exc.code, "retryable": exc.retryable}
            db.rollback()
            return "lease_lost", {"error_code": "lease_expired"}
    finally:
        if batches:
            provider.unload_model()

    # Phase C: short DB transaction — verify lease, cancellation & source freshness before commit.
    with session_factory() as db:
        job = db.execute(
            select(ProcessingJob)
            .where(ProcessingJob.id == job_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).scalar_one_or_none()
        if not worker_owns_active_lease(job, worker_id):
            db.rollback()
            return "lease_lost", {"error_code": "lease_lost"}
        if job.cancel_requested_at is not None:
            job.status = "cancelled"
            job.lease_owner = None
            job.lease_expires_at = None
            job.finished_at = utcnow()
            job.updated_at = utcnow()
            _upsert_index_state(
                db,
                workspace_id=workspace_id,
                meeting_id=meeting_id,
                transcript_id=transcript_id,
                embedding_model=embedding_model,
                embedding_version=embedding_version,
                status="stale",
            )
            record_audit_event(
                db,
                event_type="job.cancelled",
                resource_type="processing_job",
                workspace_id=workspace_id,
                actor_type="system",
                outcome="succeeded",
                resource_id=job_id,
                metadata={
                    "stage": "embed",
                    "cancel_mode": "worker_finalized",
                    "meeting_id": str(meeting_id),
                },
            )
            db.commit()
            return "cancelled", {"cancelled": True}

        if not heartbeat_job(
            db,
            job=job,
            worker_id=worker_id,
            lease_seconds=settings.job_default_lease_seconds,
        ):
            db.rollback()
            return "lease_lost", {"error_code": "lease_expired"}

        meeting = db.execute(
            select(Meeting).where(
                Meeting.id == meeting_id,
                Meeting.workspace_id == workspace_id,
                Meeting.deleted_at.is_(None),
            )
        ).scalar_one_or_none()
        if meeting is None:
            complete_job(
                db,
                job=job,
                worker_id=worker_id,
                checkpoint={"status": "discarded_meeting_deleted"},
            )
            db.commit()
            return "completed", {"status": "discarded_meeting_deleted"}

        latest_tx, latest_raw_segments = _load_active_transcript_segments(
            db,
            workspace_id=workspace_id,
            meeting_id=meeting_id,
        )
        if latest_tx is None:
            complete_job(
                db,
                job=job,
                worker_id=worker_id,
                checkpoint={"status": "discarded_missing_transcript"},
            )
            db.commit()
            return "completed", {"status": "discarded_missing_transcript"}

        latest_digest = compute_transcript_source_digest(
            _segments_to_chunkable(latest_raw_segments)
        )
        if latest_tx.id != transcript_id or latest_digest != source_digest:
            # Concurrent mutation detected: discard stale vectors, never mark indexed, re-enqueue.
            _upsert_index_state(
                db,
                workspace_id=workspace_id,
                meeting_id=meeting_id,
                transcript_id=latest_tx.id,
                embedding_model=embedding_model,
                embedding_version=embedding_version,
                status="stale",
            )
            enqueue_transcript_embed_job(
                db,
                workspace_id=workspace_id,
                meeting_id=meeting_id,
                transcript_id=latest_tx.id,
                embedding_model=embedding_model,
                embedding_version=embedding_version,
                max_attempts=settings.job_default_max_attempts,
                created_by=job.created_by,
                debounce_seconds=0,
                initial_state_status="stale",
            )
            checkpoint = {
                "status": "discarded_stale_snapshot",
                "requeued": True,
                "embedding_version": embedding_version,
            }
            complete_job(db, job=job, worker_id=worker_id, checkpoint=checkpoint)
            db.commit()
            return "completed", checkpoint

        _persist_chunks_atomically(
            db,
            workspace_id=workspace_id,
            meeting_id=meeting_id,
            transcript_id=transcript_id,
            embedding_model=embedding_model,
            embedding_version=embedding_version,
            embedding_dim=embedding_dim,
            drafts=drafts,
            vectors_by_hash=vectors_by_hash,
        )

        checkpoint = {
            "transcript_id": str(transcript_id),
            "embedding_model": embedding_model,
            "embedding_version": embedding_version,
            "chunk_count": len(drafts),
            "embedded_count": embedded_count,
            "reused_count": reused_count,
            "prompt_tokens": total_prompt_tokens,
            "elapsed_seconds": round(total_elapsed_s, 4),
        }
        _upsert_index_state(
            db,
            workspace_id=workspace_id,
            meeting_id=meeting_id,
            transcript_id=transcript_id,
            embedding_model=embedding_model,
            embedding_version=embedding_version,
            status="indexed",
            content_digest=source_digest,
            chunk_count=len(drafts),
            last_indexed_at=utcnow(),
            clear_error=True,
        )
        complete_job(db, job=job, worker_id=worker_id, checkpoint=checkpoint)
        record_audit_event(
            db,
            event_type="search.index_completed",
            resource_type="transcript",
            workspace_id=workspace_id,
            actor_type="system",
            outcome="succeeded",
            resource_id=transcript_id,
            metadata={
                "job_id": str(job_id),
                "meeting_id": str(meeting_id),
                "embedding_version": embedding_version,
                "chunk_count": len(drafts),
                "embedded_count": embedded_count,
                "reused_count": reused_count,
                "elapsed_seconds": round(total_elapsed_s, 4),
            },
        )
        db.commit()

    return "completed", checkpoint
