from __future__ import annotations

import io
import os
import stat
import uuid
from pathlib import Path

import pytest

from app.core.errors import AppError
from app.services.storage import (
    LocalAudioStorage,
    PathTraversalError,
    RangeNotSatisfiableError,
    parse_byte_range,
    sanitize_display_filename,
)


def make_wav_bytes(payload_size: int = 64) -> bytes:
    data = b"\x00\x00" * (payload_size // 2)
    riff_size = 36 + len(data)
    return (
        b"RIFF"
        + riff_size.to_bytes(4, "little")
        + b"WAVEfmt "
        + (16).to_bytes(4, "little")
        + (1).to_bytes(2, "little")  # PCM
        + (1).to_bytes(2, "little")  # mono
        + (16000).to_bytes(4, "little")  # sample rate
        + (32000).to_bytes(4, "little")  # byte rate
        + (2).to_bytes(2, "little")  # block align
        + (16).to_bytes(2, "little")  # bits per sample
        + b"data"
        + len(data).to_bytes(4, "little")
        + data
    )


def test_sanitize_display_filename_strips_paths_and_control_chars() -> None:
    assert sanitize_display_filename("../../etc/passwd.wav") == "passwd.wav"
    assert sanitize_display_filename("C:\\secret\\notes\x00.mp3") == "notes.mp3"
    assert sanitize_display_filename("..") == "recording"
    assert sanitize_display_filename(None) == "recording"


@pytest.mark.parametrize(
    "bad_key",
    [
        "",
        "../outside",
        "ws/../../etc/passwd",
        "/etc/passwd",
        "ws\\file",
        "ws/file\x00.wav",
        "ws/./file",
    ],
)
def test_storage_blocks_path_traversal_keys(tmp_path: Path, bad_key: str) -> None:
    storage = LocalAudioStorage(tmp_path / "store")
    with pytest.raises(PathTraversalError):
        storage.resolve_safe_path(bad_key)


def test_storage_blocks_symlink_escape(tmp_path: Path) -> None:
    root = tmp_path / "store"
    root.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    ws_dir = root / "ws1"
    ws_dir.mkdir()
    escape_link = ws_dir / "link"
    os.symlink(outside, escape_link)

    storage = LocalAudioStorage(root)
    with pytest.raises(PathTraversalError):
        storage.resolve_safe_path("ws1/link")


def test_storage_saves_valid_wav_with_private_permissions(tmp_path: Path) -> None:
    storage = LocalAudioStorage(tmp_path / "store")
    ws_id = uuid.uuid4()
    asset_id = uuid.uuid4()
    wav_bytes = make_wav_bytes(128)

    stored = storage.save_stream(
        workspace_id=ws_id,
        asset_id=asset_id,
        stream=io.BytesIO(wav_bytes),
        original_filename="../../team-sync.wav",
        max_bytes=1024 * 1024,
        allowed_extensions=frozenset({".wav", ".mp3"}),
    )

    assert stored.storage_key == f"{ws_id}/{asset_id}"
    assert stored.original_filename == "team-sync.wav"
    assert stored.mime_type == "audio/wav"
    assert stored.size_bytes == len(wav_bytes)

    saved_path = storage.resolve_safe_path(stored.storage_key)
    assert saved_path.read_bytes() == wav_bytes
    assert stat.S_IMODE(saved_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(saved_path.parent.stat().st_mode) == 0o700


def test_storage_rejects_disguised_non_audio_and_cleans_up(tmp_path: Path) -> None:
    storage = LocalAudioStorage(tmp_path / "store")
    ws_id = uuid.uuid4()
    asset_id = uuid.uuid4()

    with pytest.raises(AppError) as exc_info:
        storage.save_stream(
            workspace_id=ws_id,
            asset_id=asset_id,
            stream=io.BytesIO(b"<html><script>alert(1)</script></html>"),
            original_filename="fake.wav",
            max_bytes=1024 * 1024,
            allowed_extensions=frozenset({".wav"}),
        )
    assert exc_info.value.status_code == 415
    ws_dir = tmp_path / "store" / str(ws_id)
    assert not ws_dir.exists() or list(ws_dir.iterdir()) == []


def test_storage_rejects_oversized_upload_and_cleans_up(tmp_path: Path) -> None:
    storage = LocalAudioStorage(tmp_path / "store")
    ws_id = uuid.uuid4()
    asset_id = uuid.uuid4()

    with pytest.raises(AppError) as exc_info:
        storage.save_stream(
            workspace_id=ws_id,
            asset_id=asset_id,
            stream=io.BytesIO(make_wav_bytes(2048)),
            original_filename="large.wav",
            max_bytes=256,
            allowed_extensions=frozenset({".wav"}),
        )
    assert exc_info.value.status_code == 413
    ws_dir = tmp_path / "store" / str(ws_id)
    assert not ws_dir.exists() or list(ws_dir.iterdir()) == []


def test_storage_rejects_empty_upload(tmp_path: Path) -> None:
    storage = LocalAudioStorage(tmp_path / "store")
    with pytest.raises(AppError) as exc_info:
        storage.save_stream(
            workspace_id=uuid.uuid4(),
            asset_id=uuid.uuid4(),
            stream=io.BytesIO(b""),
            original_filename="empty.wav",
            max_bytes=1024,
            allowed_extensions=frozenset({".wav"}),
        )
    assert exc_info.value.status_code == 400


def test_parse_byte_range_valid_and_invalid() -> None:
    full = parse_byte_range(None, 100)
    assert (full.start, full.end, full.is_partial) == (0, 99, False)

    mid = parse_byte_range("bytes=10-19", 100)
    assert (mid.start, mid.end, mid.is_partial) == (10, 19, True)

    open_end = parse_byte_range("bytes=90-", 100)
    assert (open_end.start, open_end.end, open_end.is_partial) == (90, 99, True)

    suffix = parse_byte_range("bytes=-10", 100)
    assert (suffix.start, suffix.end, suffix.is_partial) == (90, 99, True)

    for bad in (
        "bytes=100-120",
        "bytes=20-10",
        "bytes=-",
        "items=0-5",
        "bytes=0-1,2-3",
        "bytes=-0",
    ):
        with pytest.raises(RangeNotSatisfiableError):
            parse_byte_range(bad, 100)


class _CountingFailLateStream:
    """Stream that records bytes read and fails if more than one header read occurs."""

    def __init__(self, first_chunk: bytes, *, max_reads: int = 1) -> None:
        self._first = first_chunk
        self._max_reads = max_reads
        self.reads = 0

    def read(self, size: int = -1) -> bytes:
        self.reads += 1
        if self.reads > self._max_reads:
            raise AssertionError("Stream should have been rejected before reading further.")
        return self._first[:size] if size > 0 else self._first


class _TinyChunkStream:
    def __init__(self, data: bytes, chunk_size: int = 2, fail_after: int | None = None) -> None:
        self._data = data
        self._chunk_size = chunk_size
        self._fail_after = fail_after
        self._pos = 0

    def read(self, size: int = -1) -> bytes:
        if self._fail_after is not None and self._pos >= self._fail_after:
            raise OSError("Simulated mid-stream disconnect")
        if self._pos >= len(self._data):
            return b""
        take = self._chunk_size if size <= 0 else min(self._chunk_size, size)
        out = self._data[self._pos : self._pos + take]
        self._pos += len(out)
        return out


def test_storage_rejects_bad_extension_and_magic_before_reading_full_stream(
    tmp_path: Path,
) -> None:
    storage = LocalAudioStorage(tmp_path / "store")
    ws_id = uuid.uuid4()

    # Disallowed extension: zero reads, zero disk writes.
    ext_stream = _CountingFailLateStream(make_wav_bytes(128), max_reads=0)
    with pytest.raises(AppError) as ext_exc:
        storage.save_stream(
            workspace_id=ws_id,
            asset_id=uuid.uuid4(),
            stream=ext_stream,  # type: ignore[arg-type]
            original_filename="payload.html",
            max_bytes=1024 * 1024,
            allowed_extensions=frozenset({".wav"}),
        )
    assert ext_exc.value.status_code == 415
    assert ext_stream.reads == 0
    assert not (tmp_path / "store" / str(ws_id)).exists()

    # Disguised large non-audio: rejected on first read, zero disk writes.
    magic_stream = _CountingFailLateStream(b"NOT_A_WAV" * 100, max_reads=1)
    with pytest.raises(AppError) as magic_exc:
        storage.save_stream(
            workspace_id=ws_id,
            asset_id=uuid.uuid4(),
            stream=magic_stream,  # type: ignore[arg-type]
            original_filename="disguised.wav",
            max_bytes=1024 * 1024,
            allowed_extensions=frozenset({".wav"}),
        )
    assert magic_exc.value.status_code == 415
    assert magic_stream.reads == 1
    assert not (tmp_path / "store" / str(ws_id)).exists()


def test_storage_handles_truncated_headers_and_midstream_cleanup(tmp_path: Path) -> None:
    storage = LocalAudioStorage(tmp_path / "store")
    ws_id = uuid.uuid4()

    # Truncated 10-byte WAV header delivered in 2-byte chunks -> 415, no directory created.
    trunc_stream = _TinyChunkStream(b"RIFF\x24\x00\x00\x00WA", chunk_size=2)
    with pytest.raises(AppError) as trunc_exc:
        storage.save_stream(
            workspace_id=ws_id,
            asset_id=uuid.uuid4(),
            stream=trunc_stream,  # type: ignore[arg-type]
            original_filename="truncated.wav",
            max_bytes=1024 * 1024,
            allowed_extensions=frozenset({".wav"}),
        )
    assert trunc_exc.value.status_code == 415
    assert not (tmp_path / "store" / str(ws_id)).exists()

    # Valid header + mid-stream I/O error -> temp .uploading file removed cleanly.
    wav_bytes = make_wav_bytes(1024)
    failing_stream = _TinyChunkStream(wav_bytes, chunk_size=32, fail_after=128)
    with pytest.raises(OSError, match="Simulated mid-stream disconnect"):
        storage.save_stream(
            workspace_id=ws_id,
            asset_id=uuid.uuid4(),
            stream=failing_stream,  # type: ignore[arg-type]
            original_filename="cut.wav",
            max_bytes=1024 * 1024,
            allowed_extensions=frozenset({".wav"}),
        )
    ws_dir = tmp_path / "store" / str(ws_id)
    assert not ws_dir.exists() or list(ws_dir.iterdir()) == []
