from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from app.models.meeting import AudioAssetKind
from app.schemas.common import ResponseModel


class AudioAssetResponse(ResponseModel):
    """Public metadata for an audio asset. Never exposes storage_key or disk paths."""

    id: uuid.UUID
    meeting_id: uuid.UUID
    kind: AudioAssetKind
    original_filename: str
    sha256: str
    mime_type: str
    size_bytes: int
    sample_rate: int | None
    channels: int | None
    duration_seconds: float | None
    source_asset_id: uuid.UUID | None = None
    metadata_json: dict[str, Any] | None = None
    uploaded_by: uuid.UUID | None
    created_at: datetime
