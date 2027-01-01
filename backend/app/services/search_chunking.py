from __future__ import annotations

import hashlib
import uuid
from collections.abc import Sequence
from dataclasses import dataclass

DEFAULT_TARGET_CHARS = 800
DEFAULT_MAX_CHARS = 1200
DEFAULT_PAUSE_THRESHOLD_MS = 3000


@dataclass(frozen=True)
class ChunkableSegment:
    """Minimal segment snapshot used for deterministic search chunking."""

    segment_id: uuid.UUID
    transcript_id: uuid.UUID
    workspace_id: uuid.UUID
    segment_index: int
    start_ms: int
    end_ms: int
    display_text: str
    channel: int | None = None
    speaker_id: uuid.UUID | None = None


@dataclass(frozen=True)
class SearchChunkDraft:
    """Deterministic search chunk derived from ordered transcript segments."""

    chunk_index: int
    primary_segment_id: uuid.UUID
    segment_ids: tuple[uuid.UUID, ...]
    start_ms: int
    end_ms: int
    content: str
    content_hash: str


def normalize_segment_text(text: str) -> str:
    """Collapse internal whitespace while preserving literal token content."""
    return " ".join(text.split())


def compute_chunk_content_hash(*, content: str, embedding_version: str) -> str:
    """Return deterministic SHA-256 hash tying chunk content to embedding version."""
    payload = f"{embedding_version}\0{content}".encode()
    return hashlib.sha256(payload).hexdigest()


def compute_transcript_source_digest(segments: Sequence[ChunkableSegment]) -> str:
    """Compute canonical digest of ordered transcript content & speaker/channel boundaries."""
    ordered = sorted(segments, key=lambda seg: (seg.segment_index, str(seg.segment_id)))
    hasher = hashlib.sha256()
    for seg in ordered:
        text = normalize_segment_text(seg.display_text)
        line = (
            f"{seg.segment_id}\0{seg.segment_index}\0{seg.start_ms}\0{seg.end_ms}\0"
            f"{seg.channel if seg.channel is not None else ''}\0"
            f"{seg.speaker_id if seg.speaker_id is not None else ''}\0"
            f"{text}\n"
        )
        hasher.update(line.encode("utf-8"))
    return hasher.hexdigest()


def _split_oversized_text(text: str, max_chars: int) -> list[str]:
    """Split a single segment longer than ``max_chars`` on sentence/word boundaries."""
    cleaned = normalize_segment_text(text)
    if not cleaned:
        return []
    if len(cleaned) <= max_chars:
        return [cleaned]

    parts: list[str] = []
    remaining = cleaned
    while len(remaining) > max_chars:
        window = remaining[: max_chars + 1]
        split_at = -1

        # Prefer splitting at a sentence terminator followed by whitespace.
        for marker in (". ", "! ", "? ", "; "):
            idx = window.rfind(marker)
            if idx >= max_chars // 3:
                candidate = idx + 1
                if candidate > split_at:
                    split_at = candidate

        # Fall back to last word boundary.
        if split_at == -1:
            space_idx = window.rfind(" ")
            if space_idx > 0:
                split_at = space_idx

        # Final fallback: hard character split (e.g., unbroken token longer than max_chars).
        if split_at <= 0:
            split_at = max_chars

        piece = remaining[:split_at].strip()
        if piece:
            parts.append(piece)
        remaining = remaining[split_at:].strip()

    if remaining:
        parts.append(remaining)
    return parts


def _finalize_chunk(
    *,
    chunk_index: int,
    segments: list[ChunkableSegment],
    texts: list[str],
    embedding_version: str,
) -> SearchChunkDraft:
    content = " ".join(texts).strip()
    seen: set[uuid.UUID] = set()
    ordered_ids: list[uuid.UUID] = []
    for seg in segments:
        if seg.segment_id not in seen:
            seen.add(seg.segment_id)
            ordered_ids.append(seg.segment_id)

    primary_segment_id = ordered_ids[0]
    start_ms = min(seg.start_ms for seg in segments)
    end_ms = max(seg.end_ms for seg in segments)
    return SearchChunkDraft(
        chunk_index=chunk_index,
        primary_segment_id=primary_segment_id,
        segment_ids=tuple(ordered_ids),
        start_ms=start_ms,
        end_ms=end_ms,
        content=content,
        content_hash=compute_chunk_content_hash(
            content=content,
            embedding_version=embedding_version,
        ),
    )


def build_search_chunks(
    segments: Sequence[ChunkableSegment],
    *,
    embedding_version: str,
    target_chars: int = DEFAULT_TARGET_CHARS,
    max_chars: int = DEFAULT_MAX_CHARS,
    pause_threshold_ms: int = DEFAULT_PAUSE_THRESHOLD_MS,
) -> list[SearchChunkDraft]:
    """Build deterministic grouped-turn search chunks from editable ``display_text``.

    Splits on:
    - Hard character cap (``max_chars``)
    - Target character threshold (``target_chars``) before appending next segment
    - Stereo/audio channel change
    - Speaker assignment change
    - Pause gap strictly greater than ``pause_threshold_ms``
    """
    if target_chars < 1:
        raise ValueError("target_chars must be at least 1.")
    if max_chars < target_chars:
        raise ValueError("max_chars must be greater than or equal to target_chars.")
    if pause_threshold_ms < 0:
        raise ValueError("pause_threshold_ms must not be negative.")

    ordered = sorted(segments, key=lambda seg: (seg.segment_index, str(seg.segment_id)))
    drafts: list[SearchChunkDraft] = []

    current_segs: list[ChunkableSegment] = []
    current_texts: list[str] = []
    current_len = 0
    prev_seg: ChunkableSegment | None = None

    def flush() -> None:
        nonlocal current_segs, current_texts, current_len
        if current_segs and current_texts:
            drafts.append(
                _finalize_chunk(
                    chunk_index=len(drafts),
                    segments=current_segs,
                    texts=current_texts,
                    embedding_version=embedding_version,
                )
            )
        current_segs = []
        current_texts = []
        current_len = 0

    for seg in ordered:
        text = normalize_segment_text(seg.display_text)
        if not text:
            continue

        # Oversized single segment always flushes current chunk and splits cleanly.
        if len(text) > max_chars:
            flush()
            for piece in _split_oversized_text(text, max_chars):
                drafts.append(
                    _finalize_chunk(
                        chunk_index=len(drafts),
                        segments=[seg],
                        texts=[piece],
                        embedding_version=embedding_version,
                    )
                )
            prev_seg = seg
            continue

        if current_segs and prev_seg is not None:
            pause_ms = max(0, seg.start_ms - prev_seg.end_ms)
            channel_changed = seg.channel != prev_seg.channel
            speaker_changed = seg.speaker_id != prev_seg.speaker_id
            pause_break = pause_ms > pause_threshold_ms
            over_target = current_len >= target_chars
            would_exceed_max = current_len + 1 + len(text) > max_chars

            if channel_changed or speaker_changed or pause_break or over_target or would_exceed_max:
                flush()

        current_segs.append(seg)
        current_texts.append(text)
        current_len = len(text) if current_len == 0 else current_len + 1 + len(text)
        prev_seg = seg

    flush()
    return drafts
