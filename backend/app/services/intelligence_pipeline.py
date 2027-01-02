from __future__ import annotations

import logging
import uuid
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload, sessionmaker

from app.core.config import Settings
from app.core.security import utcnow
from app.models.intelligence import (
    ActionItem,
    Decision,
    EvidenceReference,
    ExtractionRun,
    MeetingSummary,
)
from app.models.job import ProcessingJob
from app.models.meeting import Meeting, Participant
from app.models.transcript import SpeakerAssignment, Transcript, TranscriptSegment
from app.providers.llm import LLMProvider, OllamaProvider
from app.services.audit import record_audit_event
from app.services.extraction import run_two_pass_extraction
from app.services.jobs import (
    complete_job,
    fail_job,
    heartbeat_job,
    start_job,
    worker_owns_active_lease,
)
from app.services.verifier import TranscriptTurnInput

logger = logging.getLogger(__name__)


def default_llm_provider(settings: Settings) -> OllamaProvider:
    return OllamaProvider(
        base_url=settings.ollama_base_url,
        model=settings.ollama_model,
        timeout_seconds=settings.ollama_timeout_seconds,
        num_ctx=settings.ollama_num_ctx,
    )


def execute_extract_stage(
    session_factory: sessionmaker[Session],
    *,
    job_id: uuid.UUID,
    worker_id: str,
    settings: Settings,
    llm_provider: LLMProvider | None = None,
) -> tuple[str, dict[str, Any]]:
    """Run two-pass extraction + deterministic verification without holding DB tx open."""
    provider = llm_provider or default_llm_provider(settings)

    # Phase A: short DB tx to gather transcript turns & create ExtractionRun record.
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
        meeting = db.execute(select(Meeting).where(Meeting.id == job.meeting_id)).scalar_one()
        transcript = db.execute(
            select(Transcript)
            .options(
                selectinload(Transcript.segments)
                .selectinload(TranscriptSegment.speaker_assignment)
                .selectinload(SpeakerAssignment.speaker)
            )
            .where(
                Transcript.meeting_id == meeting.id,
                Transcript.workspace_id == job.workspace_id,
                Transcript.is_active.is_(True),
            )
        ).scalar_one_or_none()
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

        start_job(db, job=job, worker_id=worker_id)
        max_run = int(
            db.execute(
                select(func.coalesce(func.max(ExtractionRun.run_number), 0)).where(
                    ExtractionRun.meeting_id == meeting.id
                )
            ).scalar_one()
        )
        run = ExtractionRun(
            workspace_id=job.workspace_id,
            meeting_id=meeting.id,
            transcript_id=transcript.id,
            run_number=max_run + 1,
            status="running",
            model_name=provider.model_name,
            prompt_version=settings.extraction_prompt_version,
            created_by=job.created_by,
        )
        db.add(run)
        db.flush()

        turns = [
            TranscriptTurnInput(
                turn_index=seg.segment_index,
                segment_id=seg.id,
                workspace_id=seg.workspace_id,
                meeting_id=meeting.id,
                transcript_id=transcript.id,
                speaker_label=(
                    seg.speaker_assignment.speaker.label
                    if seg.speaker_assignment and seg.speaker_assignment.speaker
                    else None
                ),
                start_ms=seg.start_ms,
                end_ms=seg.end_ms,
                raw_text=seg.raw_text,
            )
            for seg in transcript.segments
        ]
        participants = db.execute(
            select(Participant.id, Participant.display_name).where(
                Participant.meeting_id == meeting.id
            )
        ).all()
        participant_lookup = {name.strip().lower(): pid for pid, name in participants}

        workspace_id = job.workspace_id
        meeting_id = meeting.id
        transcript_id = transcript.id
        run_id = run.id
        db.commit()

    # Phase B: outside DB transaction — call Ollama sequentially & verify deterministically.
    result = run_two_pass_extraction(
        provider=provider,
        turns=turns,
        workspace_id=workspace_id,
        meeting_id=meeting_id,
        transcript_id=transcript_id,
        max_chunk_chars=settings.extraction_chunk_max_chars,
        num_predict_p1=settings.ollama_num_predict_p1,
        num_predict_p2=settings.ollama_num_predict_p2,
        repeat_penalty=settings.ollama_repeat_penalty,
        max_retries_per_chunk=settings.extraction_max_retries_per_chunk,
    )

    # Phase C: short DB transaction to persist immutable run, summary, decisions, actions & FKs.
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
        run = db.execute(select(ExtractionRun).where(ExtractionRun.id == run_id)).scalar_one()
        if not heartbeat_job(
            db,
            job=job,
            worker_id=worker_id,
            lease_seconds=settings.job_default_lease_seconds,
        ):
            db.rollback()
            return "lease_lost", {"error_code": "lease_lost"}

        run.chunk_count = result.chunk_count
        run.completed_chunks = result.completed_chunks
        run.failed_chunks = result.failed_chunks
        run.latency_ms = result.latency_ms
        run.metadata_json = result.metadata
        run.error_detail = result.error_detail
        run.completed_at = utcnow()

        if result.status == "failed" or result.verified is None:
            run.status = "failed"
            fail_job(
                db,
                job=job,
                error_code="extraction_failed",
                error_detail=result.error_detail or "AI extraction failed.",
                retryable=True,
            )
            db.commit()
            return job.status, {"run_id": str(run_id), "error_detail": result.error_detail}

        verified = result.verified
        run.status = result.status
        run.transcript_flags = verified.transcript_flags
        run.metadata_json = {
            **result.metadata,
            "collapsed_duplicates": verified.collapsed_duplicates,
        }

        summary = MeetingSummary(
            workspace_id=workspace_id,
            meeting_id=meeting_id,
            extraction_run_id=run_id,
            overview=verified.summary.overview,
            original_overview=verified.summary.overview,
            discussion_topics=verified.summary.discussion_topics,
            key_takeaways=verified.summary.key_takeaways,
            unresolved_questions=verified.summary.unresolved_questions,
            key_outcomes=verified.summary.key_outcomes,
            verification_status=verified.summary.verification_status,
            verification_flags=verified.summary.flags,
            verification_reasons=verified.summary.reasons,
            review_status="draft",
            human_edited=False,
        )
        db.add(summary)
        db.flush()

        for dec in verified.decisions:
            dec_row = Decision(
                workspace_id=workspace_id,
                meeting_id=meeting_id,
                extraction_run_id=run_id,
                kind=dec.kind,
                statement=dec.statement,
                original_statement=dec.statement,
                context=dec.context,
                speaker_label=dec.speaker_label,
                model_confidence=dec.model_confidence,
                verification_status=dec.verification_status,
                verification_flags=dec.flags,
                verification_reasons=dec.reasons,
                review_status="draft",
                human_edited=False,
            )
            db.add(dec_row)
            db.flush()
            for ev in dec.evidence:
                db.add(
                    EvidenceReference(
                        workspace_id=workspace_id,
                        decision_id=dec_row.id,
                        segment_id=ev.segment_id,
                        turn_index=ev.turn_index,
                        quote_snapshot=ev.quote_snapshot,
                        speaker_label_snapshot=ev.speaker_label_snapshot,
                        start_ms=ev.start_ms,
                        end_ms=ev.end_ms,
                    )
                )

        for ai in verified.action_items:
            owner_pid = (
                participant_lookup.get(ai.owner_raw.strip().lower()) if ai.owner_raw else None
            )
            ai_row = ActionItem(
                workspace_id=workspace_id,
                meeting_id=meeting_id,
                extraction_run_id=run_id,
                task=ai.task,
                original_task=ai.task,
                owner_raw=ai.owner_raw,
                owner_participant_id=owner_pid,
                deadline_raw=ai.deadline_raw,
                assignment_status=ai.assignment_status,
                speaker_label=ai.speaker_label,
                model_confidence=ai.model_confidence,
                verification_status=ai.verification_status,
                verification_flags=ai.flags,
                verification_reasons=ai.reasons,
                review_status="draft",
                human_edited=False,
                executable=False,
            )
            db.add(ai_row)
            db.flush()
            for ev in ai.evidence:
                db.add(
                    EvidenceReference(
                        workspace_id=workspace_id,
                        action_item_id=ai_row.id,
                        segment_id=ev.segment_id,
                        turn_index=ev.turn_index,
                        quote_snapshot=ev.quote_snapshot,
                        speaker_label_snapshot=ev.speaker_label_snapshot,
                        start_ms=ev.start_ms,
                        end_ms=ev.end_ms,
                    )
                )

        checkpoint: dict[str, Any] = {
            "run_id": str(run_id),
            "run_status": result.status,
            "decision_count": len(verified.decisions),
            "action_item_count": len(verified.action_items),
            "summary_verification": verified.summary.verification_status,
            "latency_ms": result.latency_ms,
        }
        complete_job(db, job=job, worker_id=worker_id, checkpoint=checkpoint)
        record_audit_event(
            db,
            event_type="intelligence.extracted",
            resource_type="extraction_run",
            workspace_id=workspace_id,
            actor_type="system",
            outcome="succeeded",
            ai_generated=True,
            resource_id=run_id,
            metadata={
                "job_id": str(job_id),
                "meeting_id": str(meeting_id),
                "status": result.status,
                "decision_count": len(verified.decisions),
                "action_item_count": len(verified.action_items),
                "summary_verification": verified.summary.verification_status,
            },
        )
        db.commit()

    return "completed", checkpoint
