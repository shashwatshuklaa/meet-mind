from __future__ import annotations

import json
import logging
import time
import urllib.error
import urllib.request
from typing import Any

from app.providers.llm.base import LLMError, LLMGenerationResult, LLMHealth

logger = logging.getLogger(__name__)


def _model_matches(requested: str, installed_names: list[str]) -> bool:
    if requested in installed_names:
        return True
    if ":" not in requested:
        return f"{requested}:latest" in installed_names
    return False


class OllamaProvider:
    """Local-first Ollama HTTP client using Python stdlib only.

    Always sends ``keep_alive: 0`` to avoid holding multiple models resident on
    conservative 8 GB CPU-only hosts.
    """

    def __init__(
        self,
        *,
        base_url: str = "http://127.0.0.1:11434",
        model: str = "qwen2.5:1.5b",
        timeout_seconds: int = 120,
        num_ctx: int = 3072,
    ) -> None:
        self._base_url = base_url.strip().rstrip("/")
        self._model = model.strip()
        self._timeout_seconds = timeout_seconds
        self._num_ctx = num_ctx

    @property
    def model_name(self) -> str:
        return self._model

    def _request_json(
        self,
        path: str,
        *,
        method: str = "GET",
        payload: dict[str, Any] | None = None,
        timeout: int | None = None,
    ) -> dict[str, Any]:
        url = f"{self._base_url}{path}"
        data: bytes | None = None
        headers = {"Accept": "application/json"}
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"

        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout or self._timeout_seconds) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            err_body = ""
            try:
                err_body = exc.read().decode("utf-8", errors="replace")[:300]
            except Exception:
                err_body = ""
            retryable = exc.code in {429, 502, 503, 504}
            raise LLMError(
                code="ollama_http_error",
                message=f"Ollama returned HTTP {exc.code}: {err_body or exc.reason}",
                retryable=retryable,
            ) from exc
        except (TimeoutError, urllib.error.URLError) as exc:
            reason = getattr(exc, "reason", exc)
            is_timeout = isinstance(exc, TimeoutError) or isinstance(reason, TimeoutError)
            raise LLMError(
                code="ollama_timeout" if is_timeout else "ollama_unreachable",
                message=(
                    f"Ollama request timed out after {timeout or self._timeout_seconds}s."
                    if is_timeout
                    else "Unable to connect to local Ollama server."
                ),
                retryable=True,
            ) from exc

        if not raw.strip():
            return {}
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise LLMError(
                code="ollama_invalid_response",
                message="Ollama returned malformed JSON envelope.",
                retryable=True,
            ) from exc
        if not isinstance(parsed, dict):
            raise LLMError(
                code="ollama_invalid_response",
                message="Ollama response envelope must be a JSON object.",
                retryable=True,
            )
        return parsed

    def check_health(self) -> LLMHealth:
        try:
            data = self._request_json("/api/tags", method="GET", timeout=5)
        except LLMError as exc:
            return LLMHealth(
                reachable=False,
                model_available=False,
                model_name=self._model,
                available_models=[],
                detail=exc.message,
            )

        models_raw = data.get("models") or []
        names: list[str] = []
        for entry in models_raw:
            if isinstance(entry, dict) and entry.get("name"):
                names.append(str(entry["name"]))
        available = _model_matches(self._model, names)
        return LLMHealth(
            reachable=True,
            model_available=available,
            model_name=self._model,
            available_models=names,
            detail=None if available else f"Model '{self._model}' is not pulled locally.",
        )

    def _chat(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        json_schema: dict[str, Any] | None,
        num_predict: int,
        temperature: float,
        repeat_penalty: float,
    ) -> LLMGenerationResult:
        payload: dict[str, Any] = {
            "model": self._model,
            "stream": False,
            "keep_alive": 0,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "options": {
                "temperature": temperature,
                "num_ctx": self._num_ctx,
                "repeat_penalty": repeat_penalty,
                "num_predict": num_predict,
            },
        }
        if json_schema is not None:
            payload["format"] = json_schema

        started = time.monotonic()
        data = self._request_json("/api/chat", method="POST", payload=payload)
        elapsed = round(time.monotonic() - started, 4)

        message_obj = data.get("message")
        content = message_obj.get("content") if isinstance(message_obj, dict) else None
        if not isinstance(content, str) or not content.strip():
            raise LLMError(
                code="ollama_empty_response",
                message="Ollama returned an empty response body.",
                retryable=True,
            )

        done_reason = str(data["done_reason"]) if data.get("done_reason") is not None else None
        truncated = done_reason == "length"
        return LLMGenerationResult(
            content=content,
            model_name=str(data.get("model") or self._model),
            prompt_tokens=int(data.get("prompt_eval_count") or 0),
            eval_tokens=int(data.get("eval_count") or 0),
            done_reason=done_reason,
            elapsed_seconds=elapsed,
            truncated=truncated,
        )

    def generate_chat(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        num_predict: int = 1024,
        temperature: float = 0.0,
        repeat_penalty: float = 1.15,
    ) -> LLMGenerationResult:
        return self._chat(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            json_schema=None,
            num_predict=num_predict,
            temperature=temperature,
            repeat_penalty=repeat_penalty,
        )

    def generate_structured_json(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        json_schema: dict[str, Any],
        num_predict: int = 1024,
        temperature: float = 0.0,
        repeat_penalty: float = 1.15,
    ) -> LLMGenerationResult:
        return self._chat(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            json_schema=json_schema,
            num_predict=num_predict,
            temperature=temperature,
            repeat_penalty=repeat_penalty,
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
        except LLMError as exc:
            logger.debug("Ollama unload skipped/failed (%s).", exc.code)
