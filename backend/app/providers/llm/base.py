from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol


class LLMError(Exception):
    """Structured error raised by an LLM provider."""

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
class LLMHealth:
    reachable: bool
    model_available: bool
    model_name: str
    available_models: list[str]
    detail: str | None = None


@dataclass(frozen=True)
class LLMGenerationResult:
    content: str
    model_name: str
    prompt_tokens: int
    eval_tokens: int
    done_reason: str | None
    elapsed_seconds: float
    truncated: bool


class LLMProvider(Protocol):
    """Replaceable local-first LLM provider abstraction."""

    @property
    def model_name(self) -> str: ...

    def check_health(self) -> LLMHealth: ...

    def generate_chat(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        num_predict: int = 1024,
        temperature: float = 0.0,
        repeat_penalty: float = 1.15,
    ) -> LLMGenerationResult: ...

    def generate_structured_json(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        json_schema: dict[str, Any],
        num_predict: int = 1024,
        temperature: float = 0.0,
        repeat_penalty: float = 1.15,
    ) -> LLMGenerationResult: ...

    def unload_model(self) -> None: ...
