"""Isolated subprocess entrypoint for TinyASR C API v10 transcription.

Reads a JSON job specification on stdin, decodes the requested PCM slice from a
normalized 16 kHz mono 16-bit WAV file, runs TinyASR via ctypes, frees native
resources, and emits structured JSON on stdout.

Running in a dedicated subprocess ensures native crashes or memory pressure
cannot take down the FastAPI API process or parent worker.
"""

from __future__ import annotations

import array
import json
import sys
import time
import wave
from pathlib import Path
from typing import Any

from app.providers.transcription.base import TranscriptionError
from app.providers.transcription.tinyasr_native import (
    EXPECTED_TINYASR_ABI_VERSION,
    TINYASR_PINNED_COMMIT,
    TinyASRNativeLibrary,
)


def _peak_rss_mib() -> float | None:
    try:
        with open("/proc/self/status", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("VmHWM:"):
                    return round(int(line.split()[1]) / 1024.0, 2)
    except OSError:
        return None
    return None


def _read_wav_slice_float32(
    wav_path: Path, start_sample: int, end_sample: int
) -> array.array[float]:
    with wave.open(str(wav_path), "rb") as wf:
        if wf.getnchannels() != 1 or wf.getsampwidth() != 2:
            raise TranscriptionError(
                code="invalid_normalized_wav",
                message="TinyASR worker requires a 16-bit mono WAV file.",
                retryable=False,
            )
        total = wf.getnframes()
        clamped_start = max(0, min(start_sample, total))
        clamped_end = max(clamped_start, min(end_sample, total))
        count = clamped_end - clamped_start
        if count == 0:
            return array.array("f")
        wf.setpos(clamped_start)
        raw = wf.readframes(count)

    pcm_i16 = array.array("h")
    pcm_i16.frombytes(raw)
    inv_scale = 1.0 / 32768.0
    return array.array("f", (sample * inv_scale for sample in pcm_i16))


def _execute(payload: dict[str, Any]) -> dict[str, Any]:
    started = time.monotonic()
    lib = TinyASRNativeLibrary(payload["lib_path"])
    models = lib.load_models(
        asr_model_path=payload["model_path"],
        vad_model_path=payload["vad_path"],
        threads=int(payload.get("threads", 2)),
    )
    try:
        samples = _read_wav_slice_float32(
            Path(payload["wav_path"]),
            int(payload["start_sample"]),
            int(payload["end_sample"]),
        )
        resolved_lang, words = lib.transcribe_pcm_float32(
            models_handle=models,
            samples=samples,
            language=str(payload["language"]),
            context_title=payload.get("context_title"),
            context_description=payload.get("context_description"),
        )
    finally:
        lib.free_models(models)

    elapsed = round(time.monotonic() - started, 4)
    return {
        "ok": True,
        "language": resolved_lang,
        "model_version": (
            f"tinyasr-capi-v{EXPECTED_TINYASR_ABI_VERSION}:{TINYASR_PINNED_COMMIT[:12]}"
        ),
        "words": [
            {
                "text": w.text,
                "start_ms": max(0, round(w.start_s * 1000)),
                "end_ms": max(0, round(w.end_s * 1000)),
                "join": w.join,
            }
            for w in words
        ],
        "elapsed_seconds": elapsed,
        "peak_rss_mib": _peak_rss_mib(),
    }


def main() -> int:
    try:
        raw_input = sys.stdin.read()
        payload = json.loads(raw_input)
        result = _execute(payload)
    except TranscriptionError as exc:
        err_payload = {
            "ok": False,
            "code": exc.code,
            "message": exc.message,
            "retryable": exc.retryable,
        }
        sys.stdout.write(json.dumps(err_payload))
        return 2
    except Exception as exc:
        err_payload = {
            "ok": False,
            "code": "tinyasr_worker_error",
            "message": f"TinyASR worker error ({type(exc).__name__}).",
            "retryable": False,
        }
        sys.stdout.write(json.dumps(err_payload))
        return 1

    sys.stdout.write(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
