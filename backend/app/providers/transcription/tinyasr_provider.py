from __future__ import annotations

import json
import signal
import subprocess
import sys
from pathlib import Path

from app.providers.transcription.base import (
    ChunkTranscriptionOutput,
    TranscriptionError,
    WordTimestamp,
)
from app.services.audio_processing import AudioChunkPlan


class TinyASRSubprocessProvider:
    """Runs official TinyASR C API v10 inside an isolated subprocess per chunk."""

    def __init__(
        self,
        *,
        lib_path: str | None,
        model_path: str | None,
        vad_path: str | None,
        threads: int = 2,
        timeout_seconds: int = 600,
        python_executable: str | None = None,
    ) -> None:
        self._lib_path = lib_path
        self._model_path = model_path
        self._vad_path = vad_path
        self._threads = threads
        self._timeout_seconds = timeout_seconds
        self._python_executable = python_executable or sys.executable

    def _validate_configured(self) -> tuple[str, str, str]:
        if not self._lib_path or not self._model_path or not self._vad_path:
            raise TranscriptionError(
                code="tinyasr_not_configured",
                message=(
                    "TinyASR paths are not configured. Set TINYASR_LIB_PATH, "
                    "TINYASR_MODEL_PATH, and TINYASR_VAD_PATH."
                ),
                retryable=False,
            )
        return self._lib_path, self._model_path, self._vad_path

    def transcribe_chunk(
        self,
        *,
        wav_path: Path,
        chunk: AudioChunkPlan,
        language: str,
        context_title: str | None = None,
        context_description: str | None = None,
    ) -> ChunkTranscriptionOutput:
        lib_path, model_path, vad_path = self._validate_configured()
        request_payload = {
            "lib_path": lib_path,
            "model_path": model_path,
            "vad_path": vad_path,
            "wav_path": str(wav_path),
            "start_sample": chunk.start_sample,
            "end_sample": chunk.end_sample,
            "language": language,
            "threads": self._threads,
            "context_title": context_title,
            "context_description": context_description,
        }

        try:
            completed = subprocess.run(
                [self._python_executable, "-m", "app.providers.transcription.tinyasr_worker"],
                input=json.dumps(request_payload),
                text=True,
                capture_output=True,
                shell=False,
                timeout=self._timeout_seconds,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise TranscriptionError(
                code="tinyasr_timeout",
                message=(
                    f"TinyASR subprocess timed out after {self._timeout_seconds}s "
                    f"on chunk {chunk.chunk_index}."
                ),
                retryable=True,
            ) from exc

        if completed.returncode < 0:
            sig_num = -completed.returncode
            try:
                sig_name = signal.Signals(sig_num).name
            except ValueError:
                sig_name = f"SIG{sig_num}"
            raise TranscriptionError(
                code="tinyasr_subprocess_crashed",
                message=f"TinyASR subprocess terminated by signal {sig_name}.",
                retryable=False,
            )

        try:
            data = json.loads(completed.stdout)
        except json.JSONDecodeError as exc:
            raise TranscriptionError(
                code="tinyasr_invalid_output",
                message=(
                    f"TinyASR subprocess returned invalid JSON (exit code {completed.returncode})."
                ),
                retryable=False,
            ) from exc

        if completed.returncode != 0 or not data.get("ok"):
            raise TranscriptionError(
                code=str(data.get("code") or "tinyasr_failed"),
                message=str(data.get("message") or "TinyASR transcription failed."),
                retryable=bool(data.get("retryable", False)),
            )

        offset_ms = chunk.offset_ms
        words: list[WordTimestamp] = []
        for item in data.get("words") or []:
            rel_start = max(0, int(item.get("start_ms", 0)))
            rel_end = max(rel_start, int(item.get("end_ms", rel_start)))
            words.append(
                WordTimestamp(
                    text=str(item.get("text") or ""),
                    start_ms=offset_ms + rel_start,
                    end_ms=offset_ms + rel_end,
                    join=bool(item.get("join", False)),
                )
            )

        return ChunkTranscriptionOutput(
            chunk_index=chunk.chunk_index,
            offset_ms=offset_ms,
            duration_ms=chunk.duration_ms,
            language=str(data.get("language") or language),
            model_version=str(data.get("model_version") or "tinyasr-capi-v10"),
            words=words,
            elapsed_seconds=float(data.get("elapsed_seconds") or 0.0),
            peak_rss_mib=data.get("peak_rss_mib"),
        )
