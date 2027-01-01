from __future__ import annotations

import array
import ctypes
import json
from dataclasses import dataclass
from pathlib import Path

from app.providers.transcription.base import TranscriptionError

EXPECTED_TINYASR_ABI_VERSION = 10
TINYASR_PINNED_COMMIT = "caecfc07cc1ebc5cc13337642ae7641c56455a6d"


@dataclass(frozen=True)
class NativeRawWord:
    text: str
    start_s: float
    end_s: float
    join: bool


class TinyASRNativeLibrary:
    """Thin stdlib ctypes binding for the official Apache-2.0 TinyASR C API v10."""

    def __init__(self, lib_path: str | Path) -> None:
        resolved = Path(lib_path)
        if not resolved.is_file():
            raise TranscriptionError(
                code="tinyasr_library_missing",
                message=f"TinyASR shared library not found: '{resolved.name}'.",
                retryable=False,
            )

        try:
            self._lib = ctypes.CDLL(str(resolved))
        except OSError as exc:
            raise TranscriptionError(
                code="tinyasr_library_load_failed",
                message="Failed to load TinyASR native library.",
                retryable=False,
            ) from exc

        vp = ctypes.c_void_p
        cp = ctypes.c_char_p
        fp = ctypes.POINTER(ctypes.c_float)

        try:
            self._lib.tinyasr_version.argtypes = []
            self._lib.tinyasr_version.restype = ctypes.c_uint32

            self._lib.tinyasr_load_file.argtypes = [cp, cp, cp, ctypes.c_size_t]
            self._lib.tinyasr_load_file.restype = vp

            self._lib.tinyasr_free.argtypes = [vp]
            self._lib.tinyasr_free.restype = None

            self._lib.tinyasr_set_threads.argtypes = [vp, ctypes.c_uint32]
            self._lib.tinyasr_set_threads.restype = None

            self._lib.tinyasr_lang_count.argtypes = [vp]
            self._lib.tinyasr_lang_count.restype = ctypes.c_uint32

            self._lib.tinyasr_lang.argtypes = [vp, ctypes.c_uint32]
            self._lib.tinyasr_lang.restype = cp

            self._lib.tinyasr_file_new.argtypes = [vp, cp, ctypes.c_uint32, cp, ctypes.c_size_t]
            self._lib.tinyasr_file_new.restype = vp

            self._lib.tinyasr_file_set_context.argtypes = [vp, cp, cp, cp, ctypes.c_float]
            self._lib.tinyasr_file_set_context.restype = None

            self._lib.tinyasr_file_push.argtypes = [vp, fp, ctypes.c_size_t]
            self._lib.tinyasr_file_push.restype = None

            self._lib.tinyasr_file_finish.argtypes = [vp]
            self._lib.tinyasr_file_finish.restype = None

            self._lib.tinyasr_file_next.argtypes = [vp]
            self._lib.tinyasr_file_next.restype = cp

            self._lib.tinyasr_file_lang.argtypes = [vp]
            self._lib.tinyasr_file_lang.restype = cp

            self._lib.tinyasr_file_free.argtypes = [vp]
            self._lib.tinyasr_file_free.restype = None
        except AttributeError as exc:
            raise TranscriptionError(
                code="tinyasr_symbol_missing",
                message="TinyASR library is missing required C API v10 symbols.",
                retryable=False,
            ) from exc

        version = int(self._lib.tinyasr_version())
        if version != EXPECTED_TINYASR_ABI_VERSION:
            raise TranscriptionError(
                code="tinyasr_abi_mismatch",
                message=(
                    f"Incompatible TinyASR C API version {version}; "
                    f"expected {EXPECTED_TINYASR_ABI_VERSION}."
                ),
                retryable=False,
            )
        self.abi_version = version

    def load_models(
        self,
        *,
        asr_model_path: str | Path,
        vad_model_path: str | Path,
        threads: int = 2,
    ) -> ctypes.c_void_p:
        asr_path = Path(asr_model_path)
        vad_path = Path(vad_model_path)
        if not asr_path.is_file():
            raise TranscriptionError(
                code="tinyasr_model_missing",
                message=f"TinyASR model file not found: '{asr_path.name}'.",
                retryable=False,
            )
        if not vad_path.is_file():
            raise TranscriptionError(
                code="tinyasr_vad_missing",
                message=f"Silero VAD model file not found: '{vad_path.name}'.",
                retryable=False,
            )

        err = ctypes.create_string_buffer(512)
        handle = self._lib.tinyasr_load_file(
            str(asr_path).encode("utf-8"),
            str(vad_path).encode("utf-8"),
            err,
            len(err),
        )
        if not handle:
            reason = err.value.decode("utf-8", errors="replace").strip() or "unknown load error"
            raise TranscriptionError(
                code="tinyasr_model_load_failed",
                message=f"TinyASR failed to load models: {reason}",
                retryable=False,
            )

        self._lib.tinyasr_set_threads(handle, max(1, int(threads)))
        return ctypes.c_void_p(handle)

    def free_models(self, handle: ctypes.c_void_p | None) -> None:
        if handle and handle.value:
            self._lib.tinyasr_free(handle)

    def list_languages(self, handle: ctypes.c_void_p) -> list[str]:
        if not handle or not handle.value:
            return []
        count = int(self._lib.tinyasr_lang_count(handle))
        langs: list[str] = []
        for idx in range(count):
            raw = self._lib.tinyasr_lang(handle, idx)
            if raw:
                langs.append(raw.decode("utf-8", errors="replace"))
        return langs

    def transcribe_pcm_float32(
        self,
        *,
        models_handle: ctypes.c_void_p,
        samples: array.array[float],
        language: str,
        beam: int = 0,
        push_chunk_samples: int = 16000,
        context_title: str | None = None,
        context_description: str | None = None,
    ) -> tuple[str, list[NativeRawWord]]:
        if not models_handle or not models_handle.value:
            raise TranscriptionError(
                code="tinyasr_invalid_handle",
                message="TinyASR model handle is NULL.",
                retryable=False,
            )

        lang_clean = (language or "").strip()
        if not lang_clean or "," in lang_clean:
            raise TranscriptionError(
                code="tinyasr_invalid_language",
                message="TinyASR C API v10 requires exactly one language code per call.",
                retryable=False,
            )

        err = ctypes.create_string_buffer(512)
        file_handle = self._lib.tinyasr_file_new(
            models_handle,
            lang_clean.encode("utf-8"),
            max(0, int(beam)),
            err,
            len(err),
        )
        if not file_handle:
            reason = err.value.decode("utf-8", errors="replace").strip() or "unknown init error"
            raise TranscriptionError(
                code="tinyasr_session_failed",
                message=f"TinyASR could not start recognition: {reason}",
                retryable=False,
            )

        try:
            if context_title or context_description:
                self._lib.tinyasr_file_set_context(
                    file_handle,
                    context_title.encode("utf-8") if context_title else None,
                    context_description.encode("utf-8") if context_description else None,
                    None,
                    0.0,
                )

            raw_lang = self._lib.tinyasr_file_lang(file_handle)
            resolved_lang = raw_lang.decode("utf-8", errors="replace") if raw_lang else lang_clean

            words: list[NativeRawWord] = []

            def drain() -> None:
                while True:
                    raw = self._lib.tinyasr_file_next(file_handle)
                    if not raw:
                        break
                    decoded = raw.decode("utf-8", errors="replace")
                    piece = json.loads(decoded)
                    if not isinstance(piece, list):
                        continue
                    for item in piece:
                        if not isinstance(item, dict):
                            continue
                        text = str(item.get("text") or "")
                        if not text:
                            continue
                        start_s = float(item.get("start") or 0.0)
                        end_s = float(item.get("end") or start_s)
                        if end_s < start_s:
                            end_s = start_s
                        words.append(
                            NativeRawWord(
                                text=text,
                                start_s=start_s,
                                end_s=end_s,
                                join=bool(item.get("join", False)),
                            )
                        )

            total = len(samples)
            pos = 0
            while pos < total:
                end = min(pos + push_chunk_samples, total)
                chunk = samples[pos:end]
                buf = (ctypes.c_float * len(chunk)).from_buffer(chunk)
                self._lib.tinyasr_file_push(file_handle, buf, len(chunk))
                drain()
                pos = end

            self._lib.tinyasr_file_finish(file_handle)
            drain()
            return resolved_lang, words
        finally:
            self._lib.tinyasr_file_free(file_handle)
