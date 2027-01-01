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
    get_audio_storage,
    get_auth_context,
    get_client_ip,
    require_csrf,
    require_meeting_access,
)
from app.core.config import Settings, get_settings
from app.core.errors import AppError
from app.db.session import get_db_session
from app.models.meeting import AudioAsset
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
) -> AudioAssetResponse:
    meeting, workspace, _ = require_meeting_access(
        db, meeting_id=meeting_id, user_id=auth.user.id, min_role="editor"
    )

    used_bytes = int(
        db.execute(
            select(func.coalesce(func.sum(AudioAsset.size_bytes), 0)).where(
                AudioAsset.workspace_id == workspace.id
            )
        ).scalar_one()
    )
    remaining_quota = workspace.storage_quota_bytes - used_bytes
    if remaining_quota <= 0:
        raise AppError(
            status_code=413,
            code="workspace_quota_exceeded",
            message="Workspace audio storage quota has been reached.",
        )

    effective_max = min(settings.audio_max_upload_bytes, remaining_quota)
    asset_id = uuid.uuid4()
    stored = storage.save_stream(
        workspace_id=workspace.id,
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
        except Exception:
            logger.warning("Failed to remove rejected audio upload after probe error.")
        raise exc.to_app_error() from exc

    asset = AudioAsset(
        id=asset_id,
        workspace_id=workspace.id,
        meeting_id=meeting.id,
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
    try:
        db.add(asset)
        db.flush()
        if meeting.status == "draft":
            meeting.status = "uploaded"
        # Enqueue durable normalize job record only (pipeline execution is deferred to Phase 2).
        enqueue_job(
            db,
            workspace_id=workspace.id,
            meeting_id=meeting.id,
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
            workspace_id=workspace.id,
            actor_id=auth.user.id,
            resource_id=asset.id,
            ip_address=get_client_ip(request),
            metadata={"size_bytes": stored.size_bytes, "mime_type": stored.mime_type},
        )
        db.commit()
        db.refresh(asset)
    except Exception:
        db.rollback()
        try:
            storage.delete(stored.storage_key)
        except Exception:
            logger.warning("Failed to clean up uploaded file after database error.")
        raise

    return AudioAssetResponse.model_validate(asset)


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
    )
    db.delete(asset)
    db.commit()

    try:
        storage.delete(storage_key)
    except Exception as exc:
        logger.warning("Failed to remove stored audio asset (%s).", exc)
