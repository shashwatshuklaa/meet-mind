from __future__ import annotations

import logging
import uuid
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Request, UploadFile, status
from fastapi.responses import StreamingResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.api.deps import (
    AuthContext,
    enforce_rate_limit,
    get_audio_storage,
    get_auth_context,
    get_client_ip,
    get_upload_rate_limiter,
    require_csrf,
    require_meeting_access,
)
from app.core.config import Settings, get_settings
from app.core.errors import AppError
from app.core.rate_limit import SlidingWindowRateLimiter
from app.db.session import get_db_session
from app.models.meeting import AudioAsset, Meeting
from app.models.workspace import Workspace
from app.schemas.audio import AudioAssetResponse
from app.services.audio_processing import AudioProcessingError, inspect_audio_file
from app.services.audit import record_audit_event
from app.services.jobs import enqueue_job
from app.services.storage import (
    LocalAudioStorage,
    PathTraversalError,
    RangeNotSatisfiableError,
    parse_byte_range,
)

logger = logging.getLogger(__name__)
router = APIRouter(tags=["audio"])


@router.get("/meetings/{meeting_id}/audio", response_model=list[AudioAssetResponse])
def list_audio_assets(
    meeting_id: uuid.UUID,
    auth: AuthContext = Depends(get_auth_context),
    db: Session = Depends(get_db_session),
) -> list[AudioAssetResponse]:
    meeting, _, _ = require_meeting_access(
        db, meeting_id=meeting_id, user_id=auth.user.id, min_role="viewer"
    )
    rows = (
        db.execute(
            select(AudioAsset)
            .where(AudioAsset.meeting_id == meeting.id)
            .order_by(AudioAsset.created_at.desc())
        )
        .scalars()
        .all()
    )
    return [AudioAssetResponse.model_validate(row) for row in rows]


@router.post(
    "/meetings/{meeting_id}/audio",
    response_model=AudioAssetResponse,
    status_code=status.HTTP_201_CREATED,
)
def upload_audio(
    meeting_id: uuid.UUID,
    request: Request,
    file: UploadFile = File(...),
    auth: AuthContext = Depends(require_csrf),
    db: Session = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
    storage: LocalAudioStorage = Depends(get_audio_storage),
    limiter: SlidingWindowRateLimiter = Depends(get_upload_rate_limiter),
) -> AudioAssetResponse:
    meeting, workspace, _ = require_meeting_access(
        db, meeting_id=meeting_id, user_id=auth.user.id, min_role="editor"
    )
    enforce_rate_limit(
        limiter,
        f"upload:ws:{workspace.id}:u:{auth.user.id}",
        message="Too many audio uploads. Please try again shortly.",
    )

    workspace_id = workspace.id
    meeting_id_val = meeting.id
    quota_bytes = workspace.storage_quota_bytes

    used_bytes = int(
        db.execute(
            select(func.coalesce(func.sum(AudioAsset.size_bytes), 0)).where(
                AudioAsset.workspace_id == workspace_id
            )
        ).scalar_one()
    )
    remaining_quota = quota_bytes - used_bytes
    if remaining_quota <= 0:
        raise AppError(
            status_code=413,
            code="workspace_quota_exceeded",
            message="Workspace audio storage quota has been reached.",
        )
    # Close read transaction so slow uploads and ffprobe never hold DB connections/locks.
    db.rollback()

    effective_max = min(settings.audio_max_upload_bytes, remaining_quota)
    asset_id = uuid.uuid4()
    stored = storage.save_stream(
        workspace_id=workspace_id,
        asset_id=asset_id,
        stream=file.file,
        original_filename=file.filename,
        max_bytes=effective_max,
        allowed_extensions=settings.audio_allowed_extensions_set,
    )

    try:
        inspection = inspect_audio_file(
            storage.resolve_safe_path(stored.storage_key),
            ffprobe_bin=settings.ffprobe_bin,
            timeout_seconds=settings.audio_probe_timeout_seconds,
            max_duration_seconds=settings.audio_max_duration_seconds,
        )
    except AudioProcessingError as exc:
        try:
            storage.delete(stored.storage_key)
        except Exception as cleanup_exc:
            logger.warning(
                "Failed to remove rejected audio upload after probe error (%s).",
                type(cleanup_exc).__name__,
            )
        raise exc.to_app_error() from exc
    except Exception as exc:
        try:
            storage.delete(stored.storage_key)
        except Exception as cleanup_exc:
            logger.warning(
                "Failed to remove audio upload after unexpected probe error (%s).",
                type(cleanup_exc).__name__,
            )
        logger.warning(
            "Unexpected error inspecting uploaded audio (%s).",
            type(exc).__name__,
        )
        raise AppError(
            status_code=500,
            code="audio_probe_error",
            message="Unable to inspect the uploaded audio file.",
        ) from exc

    committed = False
    try:
        # Serialize quota accounting across concurrent uploads using a workspace row lock.
        locked_ws = db.execute(
            select(Workspace).where(Workspace.id == workspace_id).with_for_update()
        ).scalar_one_or_none()
        locked_meeting = db.execute(
            select(Meeting).where(
                Meeting.id == meeting_id_val,
                Meeting.workspace_id == workspace_id,
                Meeting.deleted_at.is_(None),
            )
        ).scalar_one_or_none()
        if locked_ws is None or locked_meeting is None:
            raise AppError(
                status_code=404,
                code="meeting_not_found",
                message="Meeting not found.",
            )

        current_used = int(
            db.execute(
                select(func.coalesce(func.sum(AudioAsset.size_bytes), 0)).where(
                    AudioAsset.workspace_id == workspace_id
                )
            ).scalar_one()
        )
        if current_used + stored.size_bytes > locked_ws.storage_quota_bytes:
            raise AppError(
                status_code=413,
                code="workspace_quota_exceeded",
                message="Workspace audio storage quota has been reached.",
            )

        asset = AudioAsset(
            id=asset_id,
            workspace_id=workspace_id,
            meeting_id=meeting_id_val,
            kind="original",
            storage_key=stored.storage_key,
            original_filename=stored.original_filename,
            sha256=stored.sha256,
            mime_type=stored.mime_type,
            size_bytes=stored.size_bytes,
            sample_rate=inspection.sample_rate,
            channels=inspection.channels,
            duration_seconds=inspection.duration_seconds,
            metadata_json=inspection.to_metadata(),
            uploaded_by=auth.user.id,
        )
        db.add(asset)
        db.flush()
        if locked_meeting.status == "draft":
            locked_meeting.status = "uploaded"
        enqueue_job(
            db,
            workspace_id=workspace_id,
            meeting_id=meeting_id_val,
            audio_asset_id=asset.id,
            stage="normalize",
            idempotency_key=f"normalize:{asset.id}",
            max_attempts=settings.job_default_max_attempts,
            created_by=auth.user.id,
        )
        record_audit_event(
            db,
            event_type="audio.uploaded",
            resource_type="audio_asset",
            workspace_id=workspace_id,
            actor_id=auth.user.id,
            resource_id=asset.id,
            ip_address=get_client_ip(request),
            metadata={"size_bytes": stored.size_bytes, "mime_type": stored.mime_type},
        )
        # Snapshot validated response before commit expires ORM attributes so a
        # post-commit refresh failure can return cleanly without touching disk.
        fallback_response = AudioAssetResponse.model_validate(asset)
        db.commit()
        committed = True
    except Exception:
        if not committed:
            db.rollback()
            try:
                storage.delete(stored.storage_key)
            except Exception as cleanup_exc:
                logger.warning(
                    "Failed to clean up uploaded file after database error (%s).",
                    type(cleanup_exc).__name__,
                )
        raise

    # Post-commit response handling: NEVER delete the file referenced by a committed row.
    try:
        db.refresh(asset)
        return AudioAssetResponse.model_validate(asset)
    except Exception as exc:
        logger.warning(
            "Audio upload committed but refreshing response failed (%s).",
            type(exc).__name__,
        )
        return fallback_response


@router.get("/meetings/{meeting_id}/audio/{asset_id}")
def stream_audio(
    meeting_id: uuid.UUID,
    asset_id: uuid.UUID,
    request: Request,
    auth: AuthContext = Depends(get_auth_context),
    db: Session = Depends(get_db_session),
    storage: LocalAudioStorage = Depends(get_audio_storage),
) -> StreamingResponse:
    meeting, workspace, _ = require_meeting_access(
        db, meeting_id=meeting_id, user_id=auth.user.id, min_role="viewer"
    )
    asset = db.execute(
        select(AudioAsset).where(
            AudioAsset.id == asset_id,
            AudioAsset.meeting_id == meeting.id,
            AudioAsset.workspace_id == workspace.id,
        )
    ).scalar_one_or_none()
    if asset is None:
        raise AppError(
            status_code=404,
            code="audio_asset_not_found",
            message="Audio asset not found.",
        )

    try:
        file_path = storage.resolve_safe_path(asset.storage_key)
    except PathTraversalError as exc:
        logger.error("Rejected unsafe storage key for asset %s.", asset.id)
        raise AppError(
            status_code=500,
            code="storage_integrity_error",
            message="Unable to access requested audio asset.",
        ) from exc

    if not file_path.is_file():
        raise AppError(
            status_code=404,
            code="audio_file_missing",
            message="Audio file is unavailable.",
        )

    actual_size = file_path.stat().st_size
    range_header = request.headers.get("range")
    try:
        byte_range = parse_byte_range(range_header, actual_size)
    except RangeNotSatisfiableError as exc:
        raise AppError(
            status_code=416,
            code="range_not_satisfiable",
            message="Requested byte range cannot be satisfied.",
            headers={"Content-Range": f"bytes */{actual_size}"},
        ) from exc

    content_length = byte_range.end - byte_range.start + 1
    safe_disposition_name = quote(asset.original_filename, safe=".-_")
    headers = {
        "Accept-Ranges": "bytes",
        "Content-Length": str(content_length),
        "Cache-Control": "private, no-store",
        "X-Content-Type-Options": "nosniff",
        "Content-Disposition": f"inline; filename*=UTF-8''{safe_disposition_name}",
    }
    status_code = status.HTTP_200_OK
    if byte_range.is_partial:
        status_code = status.HTTP_206_PARTIAL_CONTENT
        headers["Content-Range"] = f"bytes {byte_range.start}-{byte_range.end}/{actual_size}"

    return StreamingResponse(
        storage.iter_file_range(asset.storage_key, byte_range),
        status_code=status_code,
        media_type=asset.mime_type,
        headers=headers,
    )


@router.delete(
    "/meetings/{meeting_id}/audio/{asset_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
def delete_audio_asset(
    meeting_id: uuid.UUID,
    asset_id: uuid.UUID,
    request: Request,
    auth: AuthContext = Depends(require_csrf),
    db: Session = Depends(get_db_session),
    storage: LocalAudioStorage = Depends(get_audio_storage),
) -> None:
    meeting, workspace, _ = require_meeting_access(
        db, meeting_id=meeting_id, user_id=auth.user.id, min_role="owner"
    )
    asset = db.execute(
        select(AudioAsset).where(
            AudioAsset.id == asset_id,
            AudioAsset.meeting_id == meeting.id,
            AudioAsset.workspace_id == workspace.id,
        )
    ).scalar_one_or_none()
    if asset is None:
        raise AppError(
            status_code=404,
            code="audio_asset_not_found",
            message="Audio asset not found.",
        )

    storage_key = asset.storage_key
    record_audit_event(
        db,
        event_type="audio.deleted",
        resource_type="audio_asset",
        workspace_id=workspace.id,
        actor_id=auth.user.id,
        resource_id=asset.id,
        ip_address=get_client_ip(request),
        metadata={
            "meeting_id": str(meeting.id),
            "kind": asset.kind,
            "size_bytes": asset.size_bytes,
        },
    )
    db.delete(asset)
    db.commit()

    try:
        storage.delete(storage_key)
    except Exception as exc:
        logger.warning("Failed to remove stored audio asset (%s).", type(exc).__name__)
