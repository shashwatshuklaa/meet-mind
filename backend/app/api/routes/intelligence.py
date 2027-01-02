from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, Query, Request, Response, status
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, selectinload

from app.api.deps import (
    AuthContext,
    enforce_rate_limit,
    get_auth_context,
    get_client_ip,
    get_extract_rate_limiter,
    require_csrf,
    require_meeting_access,
)
from app.core.config import Settings, get_settings
from app.core.errors import AppError
from app.core.rate_limit import SlidingWindowRateLimiter
from app.core.security import utcnow
from app.db.session import get_db_session
from app.models.intelligence import (
    ActionItem,
    Decision,
    EvidenceReference,
    ExtractionRun,
    MeetingSummary,
    ReviewRecord,
)
from app.models.meeting import Participant
from app.models.transcript import Transcript
from app.schemas.intelligence import (
    ActionItemResponse,
    ActionItemUpdateRequest,
    DecisionResponse,
    DecisionUpdateRequest,
    ExtractionRunSummaryResponse,
    IntelligencePayloadResponse,
    LLMHealthResponse,
    MeetingSummaryResponse,
    ReviewActionRequest,
    ReviewRecordResponse,
    SummaryUpdateRequest,
)
from app.schemas.job import JobResponse
from app.services.audit import record_audit_event
from app.services.intelligence_pipeline import default_llm_provider
from app.services.jobs import enqueue_job
from app.services.verifier import (
    ResolvedEvidence,
    VerificationStatus,
    reverify_action_item,
    reverify_decision,
    reverify_summary,
)

router = APIRouter(tags=["intelligence"])


@router.get("/intelligence/health", response_model=LLMHealthResponse)
def get_llm_health(
    _auth: AuthContext = Depends(get_auth_context),
    settings: Settings = Depends(get_settings),
) -> LLMHealthResponse:
    health = default_llm_provider(settings).check_health()
    return LLMHealthResponse(
        reachable=health.reachable,
        model_available=health.model_available,
        model_name=health.model_name,
        available_models=health.available_models,
        detail=health.detail,
    )


@router.post(
    "/meetings/{meeting_id}/extract",
    response_model=JobResponse,
    status_code=status.HTTP_201_CREATED,
)
def trigger_extraction(
    meeting_id: uuid.UUID,
    request: Request,
    response: Response,
    auth: AuthContext = Depends(require_csrf),
    db: Session = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
    limiter: SlidingWindowRateLimiter = Depends(get_extract_rate_limiter),
) -> JobResponse:
    meeting, workspace, _ = require_meeting_access(
        db, meeting_id=meeting_id, user_id=auth.user.id, min_role="editor"
    )
    enforce_rate_limit(
        limiter,
        f"extract:ws:{workspace.id}:u:{auth.user.id}",
        message="Too many AI extraction requests. Please try again shortly.",
    )
    transcript = db.execute(
        select(Transcript.id).where(
            Transcript.meeting_id == meeting.id,
            Transcript.workspace_id == workspace.id,
            Transcript.is_active.is_(True),
        )
    ).scalar_one_or_none()
    if transcript is None:
        raise AppError(
            status_code=400,
            code="missing_transcript",
            message="Transcribe the meeting audio before generating AI insights.",
        )

    # Deduplicate only against an already-active/queued extract job so reruns work after completion.
    from app.models.job import ProcessingJob

    active_job = db.execute(
        select(ProcessingJob).where(
            ProcessingJob.meeting_id == meeting.id,
            ProcessingJob.workspace_id == workspace.id,
            ProcessingJob.stage == "extract",
            ProcessingJob.status.in_(("queued", "leased", "running")),
        )
    ).scalar_one_or_none()
    if active_job is not None:
        response.status_code = status.HTTP_200_OK
        return JobResponse.model_validate(active_job)

    job, _ = enqueue_job(
        db,
        workspace_id=workspace.id,
        meeting_id=meeting.id,
        stage="extract",
        idempotency_key=f"extract:{meeting.id}:{uuid.uuid4().hex[:12]}",
        max_attempts=settings.job_default_max_attempts,
        created_by=auth.user.id,
    )
    record_audit_event(
        db,
        event_type="intelligence.extract_requested",
        resource_type="processing_job",
        workspace_id=workspace.id,
        actor_id=auth.user.id,
        resource_id=job.id,
        ip_address=get_client_ip(request),
    )
    db.commit()
    db.refresh(job)
    return JobResponse.model_validate(job)


@router.get(
    "/meetings/{meeting_id}/intelligence/runs",
    response_model=list[ExtractionRunSummaryResponse],
)
def list_extraction_runs(
    meeting_id: uuid.UUID,
    auth: AuthContext = Depends(get_auth_context),
    db: Session = Depends(get_db_session),
) -> list[ExtractionRunSummaryResponse]:
    meeting, workspace, _ = require_meeting_access(
        db, meeting_id=meeting_id, user_id=auth.user.id, min_role="viewer"
    )
    runs = (
        db.execute(
            select(ExtractionRun)
            .where(
                ExtractionRun.meeting_id == meeting.id,
                ExtractionRun.workspace_id == workspace.id,
            )
            .order_by(ExtractionRun.run_number.desc())
        )
        .scalars()
        .all()
    )
    return [ExtractionRunSummaryResponse.model_validate(r) for r in runs]


@router.get(
    "/meetings/{meeting_id}/intelligence",
    response_model=IntelligencePayloadResponse | None,
)
def get_meeting_intelligence(
    meeting_id: uuid.UUID,
    run_id: uuid.UUID | None = Query(default=None),
    auth: AuthContext = Depends(get_auth_context),
    db: Session = Depends(get_db_session),
) -> IntelligencePayloadResponse | None:
    meeting, workspace, _ = require_meeting_access(
        db, meeting_id=meeting_id, user_id=auth.user.id, min_role="viewer"
    )
    runs = (
        db.execute(
            select(ExtractionRun)
            .where(
                ExtractionRun.meeting_id == meeting.id,
                ExtractionRun.workspace_id == workspace.id,
            )
            .order_by(ExtractionRun.run_number.desc())
        )
        .scalars()
        .all()
    )
    if not runs:
        return None

    target_run = next((r for r in runs if r.id == run_id), None) if run_id else runs[0]
    if target_run is None:
        raise AppError(
            status_code=404,
            code="extraction_run_not_found",
            message="Requested extraction run was not found.",
        )

    summary = db.execute(
        select(MeetingSummary).where(
            MeetingSummary.extraction_run_id == target_run.id,
            MeetingSummary.workspace_id == workspace.id,
        )
    ).scalar_one_or_none()
    decisions = (
        db.execute(
            select(Decision)
            .options(selectinload(Decision.evidence_references))
            .where(
                Decision.extraction_run_id == target_run.id,
                Decision.workspace_id == workspace.id,
            )
            .order_by(Decision.created_at.asc())
        )
        .scalars()
        .all()
    )
    actions = (
        db.execute(
            select(ActionItem)
            .options(selectinload(ActionItem.evidence_references))
            .where(
                ActionItem.extraction_run_id == target_run.id,
                ActionItem.workspace_id == workspace.id,
            )
            .order_by(ActionItem.created_at.asc())
        )
        .scalars()
        .all()
    )

    preserved_decisions = (
        db.execute(
            select(Decision)
            .options(selectinload(Decision.evidence_references))
            .where(
                Decision.meeting_id == meeting.id,
                Decision.workspace_id == workspace.id,
                Decision.extraction_run_id != target_run.id,
                or_(Decision.review_status != "draft", Decision.human_edited.is_(True)),
            )
            .order_by(Decision.updated_at.desc())
        )
        .scalars()
        .all()
    )
    preserved_actions = (
        db.execute(
            select(ActionItem)
            .options(selectinload(ActionItem.evidence_references))
            .where(
                ActionItem.meeting_id == meeting.id,
                ActionItem.workspace_id == workspace.id,
                ActionItem.extraction_run_id != target_run.id,
                or_(ActionItem.review_status != "draft", ActionItem.human_edited.is_(True)),
            )
            .order_by(ActionItem.updated_at.desc())
        )
        .scalars()
        .all()
    )

    return IntelligencePayloadResponse(
        run=ExtractionRunSummaryResponse.model_validate(target_run),
        summary=MeetingSummaryResponse.model_validate(summary) if summary else None,
        decisions=[DecisionResponse.model_validate(d) for d in decisions],
        action_items=[ActionItemResponse.model_validate(a) for a in actions],
        preserved_reviewed_decisions=[
            DecisionResponse.model_validate(d) for d in preserved_decisions
        ],
        preserved_reviewed_actions=[
            ActionItemResponse.model_validate(a) for a in preserved_actions
        ],
        available_runs=[ExtractionRunSummaryResponse.model_validate(r) for r in runs],
    )


def _apply_review_status(current: str, action: str, verification_status: str) -> str:
    if action == "approve":
        if verification_status == "rejected":
            raise AppError(
                status_code=409,
                code="cannot_approve_rejected_item",
                message=(
                    "Items rejected by deterministic security or evidence checks cannot be "
                    "approved directly. Edit the item or reject/reopen it for review."
                ),
            )
        return "approved"
    if action == "reject":
        return "rejected"
    return "draft"


def _to_resolved_evidence(refs: list[EvidenceReference]) -> list[ResolvedEvidence]:
    return [
        ResolvedEvidence(
            segment_id=ref.segment_id,
            turn_index=ref.turn_index,
            quote_snapshot=ref.quote_snapshot,
            speaker_label_snapshot=ref.speaker_label_snapshot,
            start_ms=ref.start_ms,
            end_ms=ref.end_ms,
        )
        for ref in refs
    ]


@router.patch(
    "/meetings/{meeting_id}/intelligence/summary/{summary_id}",
    response_model=MeetingSummaryResponse,
)
def update_summary(
    meeting_id: uuid.UUID,
    summary_id: uuid.UUID,
    payload: SummaryUpdateRequest,
    request: Request,
    auth: AuthContext = Depends(require_csrf),
    db: Session = Depends(get_db_session),
) -> MeetingSummaryResponse:
    meeting, workspace, _ = require_meeting_access(
        db, meeting_id=meeting_id, user_id=auth.user.id, min_role="editor"
    )
    summary = db.execute(
        select(MeetingSummary).where(
            MeetingSummary.id == summary_id,
            MeetingSummary.meeting_id == meeting.id,
            MeetingSummary.workspace_id == workspace.id,
        )
    ).scalar_one_or_none()
    if summary is None:
        raise AppError(status_code=404, code="summary_not_found", message="Summary not found.")

    prev = {
        "overview": summary.overview,
        "discussion_topics": summary.discussion_topics,
        "key_takeaways": summary.key_takeaways,
        "unresolved_questions": summary.unresolved_questions,
        "key_outcomes": summary.key_outcomes,
        "verification_status": summary.verification_status,
        "verification_flags": list(summary.verification_flags),
        "review_status": summary.review_status,
    }
    changed_fields: list[str] = []
    fields = payload.model_fields_set
    if "overview" in fields and payload.overview is not None:
        cleaned = payload.overview.strip()
        if cleaned != summary.overview:
            summary.overview = cleaned
            changed_fields.append("overview")
    if (
        "discussion_topics" in fields
        and payload.discussion_topics is not None
        and payload.discussion_topics != summary.discussion_topics
    ):
        summary.discussion_topics = payload.discussion_topics
        changed_fields.append("discussion_topics")
    if (
        "key_takeaways" in fields
        and payload.key_takeaways is not None
        and payload.key_takeaways != summary.key_takeaways
    ):
        summary.key_takeaways = payload.key_takeaways
        changed_fields.append("key_takeaways")
    if (
        "unresolved_questions" in fields
        and payload.unresolved_questions is not None
        and payload.unresolved_questions != summary.unresolved_questions
    ):
        summary.unresolved_questions = payload.unresolved_questions
        changed_fields.append("unresolved_questions")
    if (
        "key_outcomes" in fields
        and payload.key_outcomes is not None
        and payload.key_outcomes != summary.key_outcomes
    ):
        summary.key_outcomes = payload.key_outcomes
        changed_fields.append("key_outcomes")

    if changed_fields:
        run_flags = (
            db.execute(
                select(ExtractionRun.transcript_flags).where(
                    ExtractionRun.id == summary.extraction_run_id,
                    ExtractionRun.meeting_id == meeting.id,
                    ExtractionRun.workspace_id == workspace.id,
                )
            ).scalar_one_or_none()
            or []
        )
        reverified = reverify_summary(
            overview=summary.overview,
            discussion_topics=summary.discussion_topics,
            key_takeaways=summary.key_takeaways,
            unresolved_questions=summary.unresolved_questions,
            key_outcomes=summary.key_outcomes,
            transcript_flags=list(run_flags),
            previous_verification_status=summary.verification_status,  # type: ignore[arg-type]
        )
        summary.verification_status = reverified.verification_status
        summary.verification_flags = reverified.flags
        summary.verification_reasons = reverified.reasons
        summary.review_status = "draft"
        summary.reviewed_by = None
        summary.reviewed_at = None
        summary.human_edited = True
        summary.edited_by = auth.user.id

        db.add(
            ReviewRecord(
                workspace_id=workspace.id,
                meeting_id=meeting.id,
                summary_id=summary.id,
                action="edit",
                actor_id=auth.user.id,
                previous_state=prev,
                new_state={
                    "overview": summary.overview,
                    "discussion_topics": summary.discussion_topics,
                    "key_takeaways": summary.key_takeaways,
                    "unresolved_questions": summary.unresolved_questions,
                    "key_outcomes": summary.key_outcomes,
                    "verification_status": summary.verification_status,
                    "verification_flags": list(summary.verification_flags),
                    "review_status": summary.review_status,
                },
                note=payload.note,
            )
        )
        record_audit_event(
            db,
            event_type="intelligence.summary_edited",
            resource_type="meeting_summary",
            workspace_id=workspace.id,
            actor_id=auth.user.id,
            actor_type="user",
            outcome="succeeded",
            resource_id=summary.id,
            ip_address=get_client_ip(request),
            metadata={
                "meeting_id": str(meeting.id),
                "changed_fields": changed_fields,
                "previous_verification_status": prev["verification_status"],
                "verification_status": summary.verification_status,
                "previous_review_status": prev["review_status"],
                "review_status": summary.review_status,
                "has_note": bool(payload.note),
            },
        )
        db.commit()
        db.refresh(summary)
    return MeetingSummaryResponse.model_validate(summary)


@router.post(
    "/meetings/{meeting_id}/intelligence/summary/{summary_id}/review",
    response_model=MeetingSummaryResponse,
)
def review_summary(
    meeting_id: uuid.UUID,
    summary_id: uuid.UUID,
    payload: ReviewActionRequest,
    request: Request,
    auth: AuthContext = Depends(require_csrf),
    db: Session = Depends(get_db_session),
) -> MeetingSummaryResponse:
    meeting, workspace, _ = require_meeting_access(
        db, meeting_id=meeting_id, user_id=auth.user.id, min_role="editor"
    )
    summary = db.execute(
        select(MeetingSummary).where(
            MeetingSummary.id == summary_id,
            MeetingSummary.meeting_id == meeting.id,
            MeetingSummary.workspace_id == workspace.id,
        )
    ).scalar_one_or_none()
    if summary is None:
        raise AppError(status_code=404, code="summary_not_found", message="Summary not found.")

    prev = {"review_status": summary.review_status}
    summary.review_status = _apply_review_status(
        summary.review_status, payload.action, summary.verification_status
    )
    summary.reviewed_by = auth.user.id
    summary.reviewed_at = utcnow()
    db.add(
        ReviewRecord(
            workspace_id=workspace.id,
            meeting_id=meeting.id,
            summary_id=summary.id,
            action=payload.action,
            actor_id=auth.user.id,
            previous_state=prev,
            new_state={"review_status": summary.review_status},
            note=payload.note,
        )
    )
    record_audit_event(
        db,
        event_type="intelligence.summary_reviewed",
        resource_type="meeting_summary",
        workspace_id=workspace.id,
        actor_id=auth.user.id,
        actor_type="user",
        outcome="succeeded",
        resource_id=summary.id,
        ip_address=get_client_ip(request),
        metadata={
            "meeting_id": str(meeting.id),
            "action": payload.action,
            "previous_review_status": prev["review_status"],
            "new_review_status": summary.review_status,
            "verification_status": summary.verification_status,
            "has_note": bool(payload.note),
        },
    )
    db.commit()
    db.refresh(summary)
    return MeetingSummaryResponse.model_validate(summary)


@router.patch(
    "/meetings/{meeting_id}/decisions/{decision_id}",
    response_model=DecisionResponse,
)
def update_decision(
    meeting_id: uuid.UUID,
    decision_id: uuid.UUID,
    payload: DecisionUpdateRequest,
    request: Request,
    auth: AuthContext = Depends(require_csrf),
    db: Session = Depends(get_db_session),
) -> DecisionResponse:
    meeting, workspace, _ = require_meeting_access(
        db, meeting_id=meeting_id, user_id=auth.user.id, min_role="editor"
    )
    decision = db.execute(
        select(Decision)
        .options(selectinload(Decision.evidence_references))
        .where(
            Decision.id == decision_id,
            Decision.meeting_id == meeting.id,
            Decision.workspace_id == workspace.id,
        )
    ).scalar_one_or_none()
    if decision is None:
        raise AppError(status_code=404, code="decision_not_found", message="Decision not found.")

    prev = {
        "statement": decision.statement,
        "context": decision.context,
        "kind": decision.kind,
        "verification_status": decision.verification_status,
        "verification_flags": list(decision.verification_flags),
        "review_status": decision.review_status,
    }
    changed_fields: list[str] = []
    fields = payload.model_fields_set
    if "statement" in fields and payload.statement is not None:
        cleaned = payload.statement.strip()
        if cleaned != decision.statement:
            decision.statement = cleaned
            changed_fields.append("statement")
    if "context" in fields:
        new_ctx = payload.context.strip() if payload.context else None
        if new_ctx != decision.context:
            decision.context = new_ctx
            changed_fields.append("context")
    if "kind" in fields and payload.kind is not None and payload.kind != decision.kind:
        decision.kind = payload.kind
        changed_fields.append("kind")

    if changed_fields:
        prev_ver: VerificationStatus = decision.verification_status  # type: ignore[assignment]
        reverified = reverify_decision(
            kind=decision.kind,  # type: ignore[arg-type]
            statement=decision.statement,
            context=decision.context,
            evidence=_to_resolved_evidence(list(decision.evidence_references)),
            model_confidence=decision.model_confidence,  # type: ignore[arg-type]
            previous_verification_status=prev_ver,
        )
        decision.verification_status = reverified.verification_status
        decision.verification_flags = reverified.flags
        decision.verification_reasons = reverified.reasons
        decision.review_status = "draft"
        decision.reviewed_by = None
        decision.reviewed_at = None
        decision.human_edited = True
        decision.edited_by = auth.user.id

        db.add(
            ReviewRecord(
                workspace_id=workspace.id,
                meeting_id=meeting.id,
                decision_id=decision.id,
                action="edit",
                actor_id=auth.user.id,
                previous_state=prev,
                new_state={
                    "statement": decision.statement,
                    "context": decision.context,
                    "kind": decision.kind,
                    "verification_status": decision.verification_status,
                    "verification_flags": list(decision.verification_flags),
                    "review_status": decision.review_status,
                },
                note=payload.note,
            )
        )
        record_audit_event(
            db,
            event_type="intelligence.decision_edited",
            resource_type="decision",
            workspace_id=workspace.id,
            actor_id=auth.user.id,
            actor_type="user",
            outcome="succeeded",
            resource_id=decision.id,
            ip_address=get_client_ip(request),
            metadata={
                "meeting_id": str(meeting.id),
                "changed_fields": changed_fields,
                "previous_verification_status": prev["verification_status"],
                "verification_status": decision.verification_status,
                "previous_review_status": prev["review_status"],
                "review_status": decision.review_status,
                "has_note": bool(payload.note),
            },
        )
        db.commit()
        db.refresh(decision)
    return DecisionResponse.model_validate(decision)


@router.post(
    "/meetings/{meeting_id}/decisions/{decision_id}/review",
    response_model=DecisionResponse,
)
def review_decision(
    meeting_id: uuid.UUID,
    decision_id: uuid.UUID,
    payload: ReviewActionRequest,
    request: Request,
    auth: AuthContext = Depends(require_csrf),
    db: Session = Depends(get_db_session),
) -> DecisionResponse:
    meeting, workspace, _ = require_meeting_access(
        db, meeting_id=meeting_id, user_id=auth.user.id, min_role="editor"
    )
    decision = db.execute(
        select(Decision)
        .options(selectinload(Decision.evidence_references))
        .where(
            Decision.id == decision_id,
            Decision.meeting_id == meeting.id,
            Decision.workspace_id == workspace.id,
        )
    ).scalar_one_or_none()
    if decision is None:
        raise AppError(status_code=404, code="decision_not_found", message="Decision not found.")

    prev = {"review_status": decision.review_status}
    decision.review_status = _apply_review_status(
        decision.review_status, payload.action, decision.verification_status
    )
    decision.reviewed_by = auth.user.id
    decision.reviewed_at = utcnow()
    db.add(
        ReviewRecord(
            workspace_id=workspace.id,
            meeting_id=meeting.id,
            decision_id=decision.id,
            action=payload.action,
            actor_id=auth.user.id,
            previous_state=prev,
            new_state={"review_status": decision.review_status},
            note=payload.note,
        )
    )
    record_audit_event(
        db,
        event_type="intelligence.decision_reviewed",
        resource_type="decision",
        workspace_id=workspace.id,
        actor_id=auth.user.id,
        actor_type="user",
        outcome="succeeded",
        resource_id=decision.id,
        ip_address=get_client_ip(request),
        metadata={
            "meeting_id": str(meeting.id),
            "action": payload.action,
            "previous_review_status": prev["review_status"],
            "new_review_status": decision.review_status,
            "verification_status": decision.verification_status,
            "has_note": bool(payload.note),
        },
    )
    db.commit()
    db.refresh(decision)
    return DecisionResponse.model_validate(decision)


@router.patch(
    "/meetings/{meeting_id}/action-items/{action_id}",
    response_model=ActionItemResponse,
)
def update_action_item(
    meeting_id: uuid.UUID,
    action_id: uuid.UUID,
    payload: ActionItemUpdateRequest,
    request: Request,
    auth: AuthContext = Depends(require_csrf),
    db: Session = Depends(get_db_session),
) -> ActionItemResponse:
    meeting, workspace, _ = require_meeting_access(
        db, meeting_id=meeting_id, user_id=auth.user.id, min_role="editor"
    )
    action_item = db.execute(
        select(ActionItem)
        .options(selectinload(ActionItem.evidence_references))
        .where(
            ActionItem.id == action_id,
            ActionItem.meeting_id == meeting.id,
            ActionItem.workspace_id == workspace.id,
        )
    ).scalar_one_or_none()
    if action_item is None:
        raise AppError(
            status_code=404, code="action_item_not_found", message="Action item not found."
        )

    prev = {
        "task": action_item.task,
        "owner_raw": action_item.owner_raw,
        "deadline_raw": action_item.deadline_raw,
        "assignment_status": action_item.assignment_status,
        "verification_status": action_item.verification_status,
        "verification_flags": list(action_item.verification_flags),
        "review_status": action_item.review_status,
    }
    changed_fields: list[str] = []
    fields = payload.model_fields_set
    if "task" in fields and payload.task is not None:
        cleaned_task = payload.task.strip()
        if cleaned_task != action_item.task:
            action_item.task = cleaned_task
            changed_fields.append("task")
    if "owner_raw" in fields:
        new_owner = payload.owner_raw.strip() if payload.owner_raw else None
        if new_owner != action_item.owner_raw:
            action_item.owner_raw = new_owner
            if new_owner is None:
                action_item.owner_participant_id = None
            else:
                matched_pid = db.execute(
                    select(Participant.id)
                    .where(
                        Participant.meeting_id == meeting.id,
                        func.lower(func.btrim(Participant.display_name)) == new_owner.lower(),
                    )
                    .limit(1)
                ).scalar_one_or_none()
                action_item.owner_participant_id = matched_pid
            changed_fields.append("owner_raw")
    if "deadline_raw" in fields:
        new_deadline = payload.deadline_raw.strip() if payload.deadline_raw else None
        if new_deadline != action_item.deadline_raw:
            action_item.deadline_raw = new_deadline
            changed_fields.append("deadline_raw")
    if (
        "assignment_status" in fields
        and payload.assignment_status is not None
        and payload.assignment_status != action_item.assignment_status
    ):
        action_item.assignment_status = payload.assignment_status
        changed_fields.append("assignment_status")

    action_item.executable = False  # Server-locked non-executable safety invariant.
    if changed_fields:
        prev_ver: VerificationStatus = action_item.verification_status  # type: ignore[assignment]
        reverified = reverify_action_item(
            task=action_item.task,
            owner_raw=action_item.owner_raw,
            deadline_raw=action_item.deadline_raw,
            assignment_status=action_item.assignment_status,  # type: ignore[arg-type]
            evidence=_to_resolved_evidence(list(action_item.evidence_references)),
            model_confidence=action_item.model_confidence,  # type: ignore[arg-type]
            previous_verification_status=prev_ver,
        )
        action_item.verification_status = reverified.verification_status
        action_item.verification_flags = reverified.flags
        action_item.verification_reasons = reverified.reasons
        action_item.review_status = "draft"
        action_item.reviewed_by = None
        action_item.reviewed_at = None
        action_item.human_edited = True
        action_item.edited_by = auth.user.id

        db.add(
            ReviewRecord(
                workspace_id=workspace.id,
                meeting_id=meeting.id,
                action_item_id=action_item.id,
                action="edit",
                actor_id=auth.user.id,
                previous_state=prev,
                new_state={
                    "task": action_item.task,
                    "owner_raw": action_item.owner_raw,
                    "deadline_raw": action_item.deadline_raw,
                    "assignment_status": action_item.assignment_status,
                    "verification_status": action_item.verification_status,
                    "verification_flags": list(action_item.verification_flags),
                    "review_status": action_item.review_status,
                },
                note=payload.note,
            )
        )
        record_audit_event(
            db,
            event_type="intelligence.action_item_edited",
            resource_type="action_item",
            workspace_id=workspace.id,
            actor_id=auth.user.id,
            actor_type="user",
            outcome="succeeded",
            resource_id=action_item.id,
            ip_address=get_client_ip(request),
            metadata={
                "meeting_id": str(meeting.id),
                "changed_fields": changed_fields,
                "previous_verification_status": prev["verification_status"],
                "verification_status": action_item.verification_status,
                "previous_review_status": prev["review_status"],
                "review_status": action_item.review_status,
                "executable": False,
                "has_note": bool(payload.note),
            },
        )
        db.commit()
        db.refresh(action_item)
    return ActionItemResponse.model_validate(action_item)


@router.post(
    "/meetings/{meeting_id}/action-items/{action_id}/review",
    response_model=ActionItemResponse,
)
def review_action_item(
    meeting_id: uuid.UUID,
    action_id: uuid.UUID,
    payload: ReviewActionRequest,
    request: Request,
    auth: AuthContext = Depends(require_csrf),
    db: Session = Depends(get_db_session),
) -> ActionItemResponse:
    meeting, workspace, _ = require_meeting_access(
        db, meeting_id=meeting_id, user_id=auth.user.id, min_role="editor"
    )
    action_item = db.execute(
        select(ActionItem)
        .options(selectinload(ActionItem.evidence_references))
        .where(
            ActionItem.id == action_id,
            ActionItem.meeting_id == meeting.id,
            ActionItem.workspace_id == workspace.id,
        )
    ).scalar_one_or_none()
    if action_item is None:
        raise AppError(
            status_code=404, code="action_item_not_found", message="Action item not found."
        )

    prev = {"review_status": action_item.review_status}
    action_item.review_status = _apply_review_status(
        action_item.review_status, payload.action, action_item.verification_status
    )
    action_item.reviewed_by = auth.user.id
    action_item.reviewed_at = utcnow()
    db.add(
        ReviewRecord(
            workspace_id=workspace.id,
            meeting_id=meeting.id,
            action_item_id=action_item.id,
            action=payload.action,
            actor_id=auth.user.id,
            previous_state=prev,
            new_state={"review_status": action_item.review_status},
            note=payload.note,
        )
    )
    record_audit_event(
        db,
        event_type="intelligence.action_item_reviewed",
        resource_type="action_item",
        workspace_id=workspace.id,
        actor_id=auth.user.id,
        actor_type="user",
        outcome="succeeded",
        resource_id=action_item.id,
        ip_address=get_client_ip(request),
        metadata={
            "meeting_id": str(meeting.id),
            "action": payload.action,
            "previous_review_status": prev["review_status"],
            "new_review_status": action_item.review_status,
            "verification_status": action_item.verification_status,
            "has_note": bool(payload.note),
        },
    )
    db.commit()
    db.refresh(action_item)
    return ActionItemResponse.model_validate(action_item)


@router.get(
    "/meetings/{meeting_id}/intelligence/review-history",
    response_model=list[ReviewRecordResponse],
)
def list_review_history(
    meeting_id: uuid.UUID,
    limit: int = Query(default=100, ge=1, le=200),
    auth: AuthContext = Depends(get_auth_context),
    db: Session = Depends(get_db_session),
) -> list[ReviewRecordResponse]:
    meeting, workspace, _ = require_meeting_access(
        db, meeting_id=meeting_id, user_id=auth.user.id, min_role="viewer"
    )
    rows = (
        db.execute(
            select(ReviewRecord)
            .where(
                ReviewRecord.meeting_id == meeting.id,
                ReviewRecord.workspace_id == workspace.id,
            )
            .order_by(ReviewRecord.created_at.desc())
            .limit(limit)
        )
        .scalars()
        .all()
    )
    return [ReviewRecordResponse.model_validate(r) for r in rows]
