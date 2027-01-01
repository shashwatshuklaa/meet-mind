from __future__ import annotations

import json
import logging
import math
import re
import time
import urllib.error
import urllib.request
from collections.abc import Sequence
from typing import Any

from app.providers.embedding.base import (
    DOCUMENT_PREFIX,
    QUERY_PREFIX,
    EmbeddingBatchResult,
    EmbeddingError,
    EmbeddingHealth,
    EmbeddingQueryResult,
)

logger = logging.getLogger(__name__)

_KEEP_ALIVE_RE = re.compile(r"^(?:0|[1-9]\d*(?:ms|s|m|h)?)$")


def _model_matches(requested: str, installed_names: list[str]) -> bool:
    if requested in installed_names:
        return True
    if ":" not in requested:
        return f"{requested}:latest" in installed_names
    return False


def _normalize_keep_alive(value: str | int) -> str | int:
    if isinstance(value, bool):
        raise ValueError("keep_alive must be a non-negative integer or Ollama duration string.")
    if isinstance(value, int):
        if value < 0:
            raise ValueError("keep_alive must not be negative.")
        return value
    cleaned = value.strip()
    if not _KEEP_ALIVE_RE.fullmatch(cleaned):
        raise ValueError(
            "keep_alive must be '0', a positive integer, or a duration like '30s' or '2m'."
        )
    if cleaned.isdigit():
        return int(cleaned)
    return cleaned


def _ns_to_ms(raw: Any) -> float | None:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    if not math.isfinite(raw) or raw < 0:
        return None
    return round(float(raw) / 1_000_000.0, 4)


def _validate_vector(raw: Any, *, expected_dim: int, index: int) -> list[float]:
    if not isinstance(raw, list):
        raise EmbeddingError(
            code="embedding_invalid_vector",
            message=f"Embedding entry {index} must be a list of numbers.",
            retryable=False,
        )
    if len(raw) != expected_dim:
        raise EmbeddingError(
            code="embedding_dim_mismatch",
            message=(f"Embedding entry {index} has dimension {len(raw)}, expected {expected_dim}."),
            retryable=False,
        )

    vector: list[float] = []
    norm_sq = 0.0
    for pos, value in enumerate(raw):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise EmbeddingError(
                code="embedding_invalid_vector",
                message=(f"Embedding entry {index} element {pos} must be a numeric value."),
                retryable=False,
            )
        fval = float(value)
        if not math.isfinite(fval):
            raise EmbeddingError(
                code="embedding_nonfinite_vector",
                message=(f"Embedding entry {index} contains non-finite value at position {pos}."),
                retryable=False,
            )
        vector.append(fval)
        norm_sq += fval * fval

    if not math.isfinite(norm_sq) or norm_sq <= 0.0:
        raise EmbeddingError(
            code="embedding_zero_norm_vector",
            message=f"Embedding entry {index} has zero or invalid L2 norm.",
            retryable=False,
        )
    return vector


class OllamaEmbeddingProvider:
    """Local-first Ollama embedding client using Python stdlib HTTP only.

    Calls ``/api/embed`` with task prefixes required by ``nomic-embed-text``:
    ``search_document: `` for indexed text and ``search_query: `` for queries.
    Defaults to ``keep_alive: 0`` so model memory is released after inference
    on conservative 8 GB CPU-only hosts.
    """

    def __init__(
        self,
        *,
        base_url: str = "http://127.0.0.1:11434",
        model: str = "nomic-embed-text:latest",
        embedding_dim: int = 768,
        batch_size: int = 16,
        num_ctx: int = 2048,
        timeout_seconds: int = 60,
        query_timeout_seconds: int = 5,
        query_keep_alive: str | int = 0,
    ) -> None:
        cleaned_url = base_url.strip().rstrip("/")
        if not cleaned_url.startswith(("http://", "https://")):
            raise ValueError("base_url must start with 'http://' or 'https://'.")
        cleaned_model = model.strip()
        if not cleaned_model:
            raise ValueError("model must not be empty.")
        if embedding_dim < 1:
            raise ValueError("embedding_dim must be at least 1.")
        if batch_size < 1:
            raise ValueError("batch_size must be at least 1.")
        if num_ctx < 1:
            raise ValueError("num_ctx must be at least 1.")
        if timeout_seconds < 1:
            raise ValueError("timeout_seconds must be at least 1.")
        if query_timeout_seconds < 1:
            raise ValueError("query_timeout_seconds must be at least 1.")

        self._base_url = cleaned_url
        self._model = cleaned_model
        self._embedding_dim = embedding_dim
        self._batch_size = batch_size
        self._num_ctx = num_ctx
        self._timeout_seconds = timeout_seconds
        self._query_timeout_seconds = query_timeout_seconds
        self._query_keep_alive = _normalize_keep_alive(query_keep_alive)

    @property
    def model_name(self) -> str:
        return self._model

    @property
    def embedding_dim(self) -> int:
        return self._embedding_dim

    def _request_json(
        self,
        path: str,
        *,
        method: str = "GET",
        payload: dict[str, Any] | None = None,
        timeout: int,
    ) -> dict[str, Any]:
        url = f"{self._base_url}{path}"
        data: bytes | None = None
        headers = {"Accept": "application/json"}
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"

        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            err_body = ""
            try:
                err_body = exc.read().decode("utf-8", errors="replace")[:300]
            except Exception:
                err_body = ""
            retryable = exc.code in {429, 502, 503, 504}
            raise EmbeddingError(
                code="ollama_http_error",
                message=f"Ollama returned HTTP {exc.code}: {err_body or exc.reason}",
                retryable=retryable,
            ) from exc
        except (TimeoutError, urllib.error.URLError) as exc:
            reason = getattr(exc, "reason", exc)
            is_timeout = isinstance(exc, TimeoutError) or isinstance(reason, TimeoutError)
            raise EmbeddingError(
                code="ollama_timeout" if is_timeout else "ollama_unreachable",
                message=(
                    f"Ollama embedding request timed out after {timeout}s."
                    if is_timeout
                    else "Unable to connect to local Ollama server."
                ),
                retryable=True,
            ) from exc

        if not raw.strip():
            raise EmbeddingError(
                code="ollama_empty_response",
                message="Ollama returned an empty response body.",
                retryable=True,
            )
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise EmbeddingError(
                code="ollama_invalid_response",
                message="Ollama returned malformed JSON envelope.",
                retryable=True,
            ) from exc
        if not isinstance(parsed, dict):
            raise EmbeddingError(
                code="ollama_invalid_response",
                message="Ollama response envelope must be a JSON object.",
                retryable=True,
            )
        return parsed

    def _call_embed(
        self,
        *,
        inputs: list[str],
        keep_alive: str | int | None,
        timeout: int,
    ) -> EmbeddingBatchResult:
        payload: dict[str, Any] = {
            "model": self._model,
            "input": inputs,
            "options": {"num_ctx": self._num_ctx},
        }
        if keep_alive is not None:
            payload["keep_alive"] = keep_alive

        started = time.monotonic()
        data = self._request_json("/api/embed", method="POST", payload=payload, timeout=timeout)
        elapsed = round(time.monotonic() - started, 4)

        raw_embeddings = data.get("embeddings")
        if not isinstance(raw_embeddings, list):
            raise EmbeddingError(
                code="ollama_missing_embeddings",
                message="Ollama /api/embed response is missing the 'embeddings' list.",
                retryable=True,
            )
        if len(raw_embeddings) != len(inputs):
            raise EmbeddingError(
                code="embedding_count_mismatch",
                message=(
                    f"Ollama returned {len(raw_embeddings)} embeddings for "
                    f"{len(inputs)} input texts."
                ),
                retryable=True,
            )

        vectors = [
            _validate_vector(entry, expected_dim=self._embedding_dim, index=idx)
            for idx, entry in enumerate(raw_embeddings)
        ]

        raw_tokens = data.get("prompt_eval_count")
        prompt_tokens = (
            int(raw_tokens)
            if not isinstance(raw_tokens, bool) and isinstance(raw_tokens, (int, float))
            else 0
        )

        return EmbeddingBatchResult(
            vectors=vectors,
            model_name=str(data.get("model") or self._model),
            embedding_dim=self._embedding_dim,
            prompt_tokens=prompt_tokens,
            elapsed_seconds=elapsed,
            load_duration_ms=_ns_to_ms(data.get("load_duration")),
            total_duration_ms=_ns_to_ms(data.get("total_duration")),
        )

    def check_health(self) -> EmbeddingHealth:
        try:
            data = self._request_json("/api/tags", method="GET", timeout=5)
        except EmbeddingError as exc:
            return EmbeddingHealth(
                reachable=False,
                model_available=False,
                model_name=self._model,
                embedding_dim=self._embedding_dim,
                available_models=[],
                detail=exc.message,
            )

        models_raw = data.get("models") or []
        names: list[str] = []
        for entry in models_raw:
            if isinstance(entry, dict) and entry.get("name"):
                names.append(str(entry["name"]))
        available = _model_matches(self._model, names)
        return EmbeddingHealth(
            reachable=True,
            model_available=available,
            model_name=self._model,
            embedding_dim=self._embedding_dim,
            available_models=names,
            detail=None if available else f"Model '{self._model}' is not pulled locally.",
        )

    def embed_documents(
        self,
        texts: Sequence[str],
        *,
        keep_alive: str | int | None = None,
    ) -> EmbeddingBatchResult:
        if not texts:
            return EmbeddingBatchResult(
                vectors=[],
                model_name=self._model,
                embedding_dim=self._embedding_dim,
                prompt_tokens=0,
                elapsed_seconds=0.0,
            )

        prefixed_inputs: list[str] = []
        for idx, text in enumerate(texts):
            if not isinstance(text, str) or not text.strip():
                raise EmbeddingError(
                    code="embedding_empty_input",
                    message=f"Document text at index {idx} must not be empty.",
                    retryable=False,
                )
            prefixed_inputs.append(f"{DOCUMENT_PREFIX}{text}")

        effective_keep_alive = 0 if keep_alive is None else _normalize_keep_alive(keep_alive)
        batches = [
            prefixed_inputs[i : i + self._batch_size]
            for i in range(0, len(prefixed_inputs), self._batch_size)
        ]

        all_vectors: list[list[float]] = []
        total_tokens = 0
        total_elapsed = 0.0
        load_ms_total = 0.0
        total_ms_total = 0.0
        has_load_ms = False
        has_total_ms = False
        model_name = self._model

        try:
            for batch_idx, batch in enumerate(batches):
                is_last = batch_idx == len(batches) - 1
                # Avoid unload/reload churn between internal sub-batches of one call;
                # apply effective keep_alive (default 0) on the final sub-batch.
                batch_keep_alive = effective_keep_alive if is_last else None
                res = self._call_embed(
                    inputs=batch,
                    keep_alive=batch_keep_alive,
                    timeout=self._timeout_seconds,
                )
                all_vectors.extend(res.vectors)
                total_tokens += res.prompt_tokens
                total_elapsed += res.elapsed_seconds
                model_name = res.model_name
                if res.load_duration_ms is not None:
                    load_ms_total += res.load_duration_ms
                    has_load_ms = True
                if res.total_duration_ms is not None:
                    total_ms_total += res.total_duration_ms
                    has_total_ms = True
        except Exception:
            if len(batches) > 1 and effective_keep_alive == 0:
                self.unload_model()
            raise

        return EmbeddingBatchResult(
            vectors=all_vectors,
            model_name=model_name,
            embedding_dim=self._embedding_dim,
            prompt_tokens=total_tokens,
            elapsed_seconds=round(total_elapsed, 4),
            load_duration_ms=round(load_ms_total, 4) if has_load_ms else None,
            total_duration_ms=round(total_ms_total, 4) if has_total_ms else None,
        )

    def embed_query(
        self,
        query: str,
        *,
        keep_alive: str | int | None = None,
    ) -> EmbeddingQueryResult:
        if not isinstance(query, str) or not query.strip():
            raise EmbeddingError(
                code="embedding_empty_input",
                message="Query text must not be empty.",
                retryable=False,
            )

        effective_keep_alive = (
            self._query_keep_alive if keep_alive is None else _normalize_keep_alive(keep_alive)
        )
        res = self._call_embed(
            inputs=[f"{QUERY_PREFIX}{query}"],
            keep_alive=effective_keep_alive,
            timeout=self._query_timeout_seconds,
        )
        return EmbeddingQueryResult(
            vector=res.vectors[0],
            model_name=res.model_name,
            embedding_dim=res.embedding_dim,
            prompt_tokens=res.prompt_tokens,
            elapsed_seconds=res.elapsed_seconds,
            load_duration_ms=res.load_duration_ms,
            total_duration_ms=res.total_duration_ms,
        )

    def unload_model(self) -> None:
        """Best-effort explicit unload (keep_alive: 0) to free host RAM immediately."""
        try:
            self._request_json(
                "/api/generate",
                method="POST",
                payload={"model": self._model, "keep_alive": 0},
                timeout=10,
            )
        except EmbeddingError as exc:
            logger.debug("Ollama embedding model unload skipped/failed (%s).", exc.code)
