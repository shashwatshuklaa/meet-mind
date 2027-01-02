from __future__ import annotations

import hashlib
import os
import re
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from app.core.errors import AppError

_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]+")
_RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")

_EXTENSION_TO_MIME: dict[str, str] = {
    ".wav": "audio/wav",
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".ogg": "audio/ogg",
    ".flac": "audio/flac",
    ".webm": "audio/webm",
}

_CHUNK_SIZE = 64 * 1024  # 64 KiB streaming buffer


@dataclass(frozen=True)
class StoredAudioFile:
    storage_key: str
    original_filename: str
    mime_type: str
    sha256: str
    size_bytes: int


@dataclass(frozen=True)
class ByteRange:
    start: int
    end: int  # inclusive
    is_partial: bool


class PathTraversalError(ValueError):
    """Raised when a storage key attempts to escape the configured root."""


class RangeNotSatisfiableError(ValueError):
    """Raised when an HTTP Range header cannot be satisfied."""


def sanitize_display_filename(filename: str | None) -> str:
    """Return a safe display basename without directory parts or control chars."""
    if not filename:
        return "recording"
    cleaned = filename.replace("\\", "/")
    base = cleaned.rsplit("/", 1)[-1]
    base = _CONTROL_CHARS_RE.sub("", base).strip()
    if not base or base in {".", ".."}:
        return "recording"
    if len(base) > 180:
        stem, dot, ext = base.rpartition(".")
        if dot and len(ext) <= 10:
            return f"{stem[: 180 - len(ext) - 1]}.{ext}"
        return base[:180]
    return base


def _detect_magic_format(header: bytes) -> str | None:
    """Inspect initial bytes to detect supported audio container signatures."""
    if len(header) >= 12 and header[0:4] == b"RIFF" and header[8:12] == b"WAVE":
        return ".wav"
    if len(header) >= 4 and header[0:4] == b"fLaC":
        return ".flac"
    if len(header) >= 4 and header[0:4] == b"OggS":
        return ".ogg"
    if len(header) >= 4 and header[0:4] == b"\x1a\x45\xdf\xa3":
        return ".webm"
    if len(header) >= 12 and header[4:8] == b"ftyp":
        brand = header[8:12]
        if brand in {
            b"M4A ",
            b"M4B ",
            b"isom",
            b"iso2",
            b"mp41",
            b"mp42",
            b"qt  ",
            b"MSNV",
            b"dash",
        }:
            return ".m4a"
    if len(header) >= 3 and header[0:3] == b"ID3":
        return ".mp3"
    # Raw MPEG ADTS/Layer III frame sync (11 set bits: 0xFFE0 mask).
    if len(header) >= 2 and header[0] == 0xFF and (header[1] & 0xE0) == 0xE0:
        # Exclude invalid layer bits (00) and invalid version (01).
        version = (header[1] >> 3) & 0x03
        layer = (header[1] >> 1) & 0x03
        if version != 1 and layer != 0:
            return ".mp3"
    return None


def validate_audio_extension(
    *,
    filename: str,
    allowed_extensions: frozenset[str],
) -> str:
    """Validate upload filename extension against allowlist before reading stream."""
    ext = Path(filename).suffix.lower()
    if ext not in allowed_extensions or ext not in _EXTENSION_TO_MIME:
        allowed_sorted = ", ".join(sorted(allowed_extensions))
        raise AppError(
            status_code=415,
            code="unsupported_audio_type",
            message=f"Unsupported audio file extension. Allowed: {allowed_sorted}.",
        )
    return ext


def validate_audio_extension_and_magic(
    *,
    filename: str,
    header: bytes,
    allowed_extensions: frozenset[str],
) -> tuple[str, str]:
    """Validate extension allowlist and matching audio magic signature."""
    ext = validate_audio_extension(filename=filename, allowed_extensions=allowed_extensions)

    detected = _detect_magic_format(header)
    if detected is None or detected != ext:
        raise AppError(
            status_code=415,
            code="invalid_audio_signature",
            message="Uploaded file content does not match a supported audio format.",
        )

    return ext, _EXTENSION_TO_MIME[ext]


def parse_byte_range(range_header: str | None, total_size: int) -> ByteRange:
    """Parse a single HTTP byte Range header for audio playback."""
    if total_size <= 0:
        raise RangeNotSatisfiableError("Asset has no readable content.")
    if not range_header:
        return ByteRange(start=0, end=total_size - 1, is_partial=False)

    match = _RANGE_RE.match(range_header.strip())
    if not match:
        raise RangeNotSatisfiableError("Invalid Range header.")

    start_raw, end_raw = match.groups()
    if not start_raw and not end_raw:
        raise RangeNotSatisfiableError("Empty Range header.")

    if not start_raw:
        # Suffix range: bytes=-N
        suffix = int(end_raw)
        if suffix <= 0:
            raise RangeNotSatisfiableError("Suffix length must be positive.")
        start = max(0, total_size - suffix)
        return ByteRange(start=start, end=total_size - 1, is_partial=True)

    start = int(start_raw)
    if start >= total_size:
        raise RangeNotSatisfiableError("Range start exceeds file length.")

    if not end_raw:
        end = total_size - 1
    else:
        end = min(int(end_raw), total_size - 1)
        if end < start:
            raise RangeNotSatisfiableError("Range end precedes range start.")

    return ByteRange(start=start, end=end, is_partial=True)


class LocalAudioStorage:
    """Local filesystem audio store kept outside the public web root."""

    def __init__(self, root_dir: str | Path) -> None:
        self._root = Path(root_dir).resolve()

    @property
    def root_dir(self) -> Path:
        return self._root

    def _ensure_dir(self, path: Path) -> None:
        path.mkdir(parents=True, exist_ok=True)
        os.chmod(path, 0o700)

    def resolve_safe_path(self, storage_key: str) -> Path:
        """Resolve a relative storage key and guarantee containment under root_dir."""
        if (
            not storage_key
            or "\x00" in storage_key
            or "\\" in storage_key
            or storage_key.startswith("/")
        ):
            raise PathTraversalError("Invalid storage key.")
        parts = storage_key.split("/")
        if any(part in {"", ".", ".."} for part in parts):
            raise PathTraversalError("Path traversal sequence detected in storage key.")

        candidate = (self._root / storage_key).resolve()
        if not candidate.is_relative_to(self._root) or candidate == self._root:
            raise PathTraversalError("Resolved path escapes storage root.")
        return candidate

    def save_stream(
        self,
        *,
        workspace_id: uuid.UUID,
        asset_id: uuid.UUID,
        stream: BinaryIO,
        original_filename: str | None,
        max_bytes: int,
        allowed_extensions: frozenset[str],
    ) -> StoredAudioFile:
        """Validate and persist an audio upload stream using a safe UUID key.

        Validates filename extension and initial magic bytes in memory *before*
        creating workspace directories or writing any temporary file to disk.
        """
        display_name = sanitize_display_filename(original_filename)
        # Reject disallowed extensions before reading stream or touching disk.
        validate_audio_extension(filename=display_name, allowed_extensions=allowed_extensions)

        storage_key = f"{workspace_id}/{asset_id}"
        target_path = self.resolve_safe_path(storage_key)
        temp_path = self.resolve_safe_path(f"{workspace_id}/{asset_id}.uploading")

        initial_buffer = bytearray()
        reached_eof = False
        while len(initial_buffer) < 64:
            read_size = min(_CHUNK_SIZE, 64 - len(initial_buffer))
            chunk = stream.read(read_size)
            if not chunk:
                reached_eof = True
                break
            initial_buffer.extend(chunk)
            if len(initial_buffer) > max_bytes:
                raise AppError(
                    status_code=413,
                    code="audio_too_large",
                    message=f"Audio upload exceeds maximum allowed size ({max_bytes} bytes).",
                )

        if not initial_buffer:
            raise AppError(
                status_code=400,
                code="empty_audio_upload",
                message="Uploaded audio file is empty.",
            )

        _ext, mime_type = validate_audio_extension_and_magic(
            filename=display_name,
            header=bytes(initial_buffer[:64]),
            allowed_extensions=allowed_extensions,
        )

        self._ensure_dir(self._root)
        self._ensure_dir(target_path.parent)

        hasher = hashlib.sha256()
        total_bytes = len(initial_buffer)

        try:
            fd = os.open(temp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as out:
                hasher.update(initial_buffer)
                out.write(initial_buffer)

                while not reached_eof:
                    chunk = stream.read(_CHUNK_SIZE)
                    if not chunk:
                        break
                    total_bytes += len(chunk)
                    if total_bytes > max_bytes:
                        raise AppError(
                            status_code=413,
                            code="audio_too_large",
                            message=(
                                f"Audio upload exceeds maximum allowed size ({max_bytes} bytes)."
                            ),
                        )
                    hasher.update(chunk)
                    out.write(chunk)

            os.replace(temp_path, target_path)
            os.chmod(target_path, 0o600)
        except Exception:
            temp_path.unlink(missing_ok=True)
            raise

        return StoredAudioFile(
            storage_key=storage_key,
            original_filename=display_name,
            mime_type=mime_type,
            sha256=hasher.hexdigest(),
            size_bytes=total_bytes,
        )

    def delete(self, storage_key: str) -> None:
        path = self.resolve_safe_path(storage_key)
        path.unlink(missing_ok=True)

    def iter_file_range(self, storage_key: str, byte_range: ByteRange) -> Iterator[bytes]:
        path = self.resolve_safe_path(storage_key)
        remaining = byte_range.end - byte_range.start + 1
        with open(path, "rb") as fh:
            fh.seek(byte_range.start)
            while remaining > 0:
                read_size = min(_CHUNK_SIZE, remaining)
                data = fh.read(read_size)
                if not data:
                    break
                remaining -= len(data)
                yield data
