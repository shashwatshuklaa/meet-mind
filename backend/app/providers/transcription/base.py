from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from app.services.audio_processing import AudioChunkPlan


class TranscriptionError(Exception):
    """Structured error raised by a transcription provider."""

    def __init__(
        self,
        *,
        code: str,
        message: str,
        retryable: bool = False,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable


@dataclass(frozen=True)
class WordTimestamp:
    text: str
    start_ms: int
    end_ms: int
    join: bool = False

    def to_dict(self) -> dict[str, object]:
        return {
            "text": self.text,
            "start_ms": self.start_ms,
            "end_ms": self.end_ms,
            "join": self.join,
        }


@dataclass(frozen=True)
class ChunkTranscriptionOutput:
    chunk_index: int
    offset_ms: int
    duration_ms: int
    language: str
    model_version: str
    words: list[WordTimestamp]
    elapsed_seconds: float
    peak_rss_mib: float | None = None
    metadata: dict[str, object] = field(default_factory=dict)


@dataclass(frozen=True)
class SegmentDraft:
    start_ms: int
    end_ms: int
    text: str
    words: list[WordTimestamp]
    channel: int | None = None
    is_overlap: bool = False


class TranscriptionProvider(Protocol):
    """Replaceable speech-to-text provider interface (ADR 0001)."""

    def transcribe_chunk(
        self,
        *,
        wav_path: Path,
        chunk: AudioChunkPlan,
        language: str,
        context_title: str | None = None,
        context_description: str | None = None,
    ) -> ChunkTranscriptionOutput: ...


def join_words_text(words: list[WordTimestamp]) -> str:
    parts: list[str] = []
    for word in words:
        if not parts or word.join:
            parts.append(word.text)
        else:
            parts.append(f" {word.text}")
    return "".join(parts).strip()


def group_words_into_segments(
    words: list[WordTimestamp],
    *,
    channel: int | None = None,
    pause_threshold_ms: int = 1200,
    max_segment_duration_ms: int = 25000,
) -> list[SegmentDraft]:
    """Group ordered word timestamps into readable transcript segments."""
    if not words:
        return []

    ordered = sorted(words, key=lambda w: (w.start_ms, w.end_ms))
    segments: list[SegmentDraft] = []
    current: list[WordTimestamp] = []

    def flush() -> None:
        if not current:
            return
        text = join_words_text(current)
        if text:
            start_ms = max(0, current[0].start_ms)
            end_ms = max(start_ms, current[-1].end_ms)
            segments.append(
                SegmentDraft(
                    start_ms=start_ms,
                    end_ms=end_ms,
                    text=text,
                    words=list(current),
                    channel=channel,
                    is_overlap=False,
                )
            )
        current.clear()

    for word in ordered:
        if not word.text:
            continue
        if current:
            prev = current[-1]
            gap_ms = word.start_ms - prev.end_ms
            cur_duration_ms = word.end_ms - current[0].start_ms
            sentence_end = prev.text.endswith((".", "?", "!"))
            if (
                gap_ms >= pause_threshold_ms
                or cur_duration_ms >= max_segment_duration_ms
                or (sentence_end and cur_duration_ms >= 8000)
            ):
                flush()
        current.append(word)

    flush()
    return segments


def merge_channel_segments_with_overlap(segments: list[SegmentDraft]) -> list[SegmentDraft]:
    """Merge multi-channel segments chronologically and flag simultaneous speech.

    Marks ``is_overlap=True`` only when two segments from distinct channels have
    overlapping timestamp intervals (evidence-backed overlap indicator).
    """
    ordered = sorted(
        segments,
        key=lambda seg: (seg.start_ms, seg.end_ms, seg.channel if seg.channel is not None else -1),
    )
    overlap_flags = [False] * len(ordered)

    for i in range(len(ordered)):
        a = ordered[i]
        if a.channel is None:
            continue
        for j in range(i + 1, len(ordered)):
            b = ordered[j]
            if b.start_ms >= a.end_ms:
                break
            if b.channel is not None and b.channel != a.channel and b.end_ms > a.start_ms:
                overlap_flags[i] = True
                overlap_flags[j] = True

    return [
        SegmentDraft(
            start_ms=seg.start_ms,
            end_ms=seg.end_ms,
            text=seg.text,
            words=seg.words,
            channel=seg.channel,
            is_overlap=overlap_flags[idx],
        )
        for idx, seg in enumerate(ordered)
    ]
