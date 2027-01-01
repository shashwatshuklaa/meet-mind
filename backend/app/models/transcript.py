from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Literal

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base

TranscriptSource = Literal["tinyasr", "user_edited"]
SpeakerAssignmentSource = Literal["auto_channel", "manual"]


class Speaker(Base):
    __tablename__ = "speakers"
    __table_args__ = (
        ForeignKeyConstraint(
            ["meeting_id", "workspace_id"],
            ["meetings.id", "meetings.workspace_id"],
            name="fk_speakers_meeting_workspace",
            ondelete="CASCADE",
        ),
        UniqueConstraint("meeting_id", "label", name="uq_speakers_meeting_label"),
        UniqueConstraint("id", "workspace_id", name="uq_speakers_id_workspace"),
        CheckConstraint("length(btrim(label)) > 0", name="ck_speakers_label_nonempty"),
        Index("ix_speakers_meeting_id", "meeting_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )
    meeting_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    participant_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("participants.id", ondelete="SET NULL"), nullable=True
    )
    label: Mapped[str] = mapped_column(String(120), nullable=False)
    color_token: Mapped[str | None] = mapped_column(String(32), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class Transcript(Base):
    __tablename__ = "transcripts"
    __table_args__ = (
        ForeignKeyConstraint(
            ["meeting_id", "workspace_id"],
            ["meetings.id", "meetings.workspace_id"],
            name="fk_transcripts_meeting_workspace",
            ondelete="CASCADE",
        ),
        UniqueConstraint("meeting_id", "version", name="uq_transcripts_meeting_version"),
        UniqueConstraint("id", "workspace_id", name="uq_transcripts_id_workspace"),
        UniqueConstraint(
            "id",
            "meeting_id",
            "workspace_id",
            name="uq_transcripts_id_meeting_workspace",
        ),
        CheckConstraint("version >= 1", name="ck_transcripts_version_positive"),
        CheckConstraint(
            "source IN ('tinyasr', 'user_edited')",
            name="ck_transcripts_source_valid",
        ),
        CheckConstraint(
            "duration_seconds IS NULL OR duration_seconds >= 0",
            name="ck_transcripts_duration_nonneg",
        ),
        Index(
            "uq_transcripts_meeting_active",
            "meeting_id",
            unique=True,
            postgresql_where=text("is_active = true"),
        ),
        Index("ix_transcripts_meeting_audio", "meeting_id", "audio_asset_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )
    meeting_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    audio_asset_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("audio_assets.id", ondelete="SET NULL"), nullable=True
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    source: Mapped[str] = mapped_column(String(32), nullable=False, default="tinyasr")
    language: Mapped[str] = mapped_column(String(16), nullable=False, default="en")
    model_version: Mapped[str | None] = mapped_column(String(120), nullable=True)
    duration_seconds: Mapped[float | None] = mapped_column(Float, nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    metadata_json: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    segments: Mapped[list[TranscriptSegment]] = relationship(
        back_populates="transcript",
        cascade="all, delete-orphan",
        order_by="TranscriptSegment.segment_index",
    )


class TranscriptSegment(Base):
    __tablename__ = "transcript_segments"
    __table_args__ = (
        ForeignKeyConstraint(
            ["transcript_id", "workspace_id"],
            ["transcripts.id", "transcripts.workspace_id"],
            name="fk_transcript_segments_transcript_workspace",
            ondelete="CASCADE",
        ),
        UniqueConstraint("transcript_id", "segment_index", name="uq_segments_transcript_index"),
        UniqueConstraint("id", "workspace_id", name="uq_segments_id_workspace"),
        UniqueConstraint(
            "id",
            "transcript_id",
            "workspace_id",
            name="uq_segments_id_transcript_workspace",
        ),
        CheckConstraint("segment_index >= 0", name="ck_segments_index_nonneg"),
        CheckConstraint("start_ms >= 0", name="ck_segments_start_nonneg"),
        CheckConstraint("end_ms >= start_ms", name="ck_segments_end_ge_start"),
        CheckConstraint("channel IS NULL OR channel >= 0", name="ck_segments_channel_nonneg"),
        Index("ix_transcript_segments_transcript_start", "transcript_id", "start_ms"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )
    transcript_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    segment_index: Mapped[int] = mapped_column(Integer, nullable=False)
    start_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    end_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    raw_text: Mapped[str] = mapped_column(Text, nullable=False)
    display_text: Mapped[str] = mapped_column(Text, nullable=False)
    channel: Mapped[int | None] = mapped_column(Integer, nullable=True)
    is_overlap: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    words_json: Mapped[list[dict[str, Any]] | None] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )

    transcript: Mapped[Transcript] = relationship(back_populates="segments")
    speaker_assignment: Mapped[SpeakerAssignment | None] = relationship(
        back_populates="segment",
        uselist=False,
        cascade="all, delete-orphan",
    )


class SpeakerAssignment(Base):
    __tablename__ = "speaker_assignments"
    __table_args__ = (
        ForeignKeyConstraint(
            ["segment_id", "workspace_id"],
            ["transcript_segments.id", "transcript_segments.workspace_id"],
            name="fk_speaker_assignments_segment_workspace",
            ondelete="CASCADE",
        ),
        UniqueConstraint("segment_id", name="uq_speaker_assignments_segment"),
        CheckConstraint(
            "source IN ('auto_channel', 'manual')",
            name="ck_speaker_assignments_source_valid",
        ),
        Index("ix_speaker_assignments_speaker_id", "speaker_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )
    segment_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    speaker_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("speakers.id", ondelete="SET NULL"), nullable=True
    )
    source: Mapped[str] = mapped_column(String(32), nullable=False, default="manual")
    assigned_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    assigned_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    segment: Mapped[TranscriptSegment] = relationship(back_populates="speaker_assignment")
    speaker: Mapped[Speaker | None] = relationship()
