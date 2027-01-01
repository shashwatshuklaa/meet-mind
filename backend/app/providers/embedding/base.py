from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol

DOCUMENT_PREFIX = "search_document: "
QUERY_PREFIX = "search_query: "


class EmbeddingError(Exception):
    """Structured error raised by an embedding provider."""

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
class EmbeddingHealth:
    reachable: bool
    model_available: bool
    model_name: str
    embedding_dim: int
    available_models: list[str]
    detail: str | None = None


@dataclass(frozen=True)
class EmbeddingBatchResult:
    vectors: list[list[float]]
    model_name: str
    embedding_dim: int
    prompt_tokens: int
    elapsed_seconds: float
    load_duration_ms: float | None = None
    total_duration_ms: float | None = None


@dataclass(frozen=True)
class EmbeddingQueryResult:
    vector: list[float]
    model_name: str
    embedding_dim: int
    prompt_tokens: int
    elapsed_seconds: float
    load_duration_ms: float | None = None
    total_duration_ms: float | None = None


class EmbeddingProvider(Protocol):
    """Replaceable local-first embedding provider abstraction.

    Implementations must remain independent of database sessions so callers
    never hold open transactions across embedding inference.
    """

    @property
    def model_name(self) -> str: ...

    @property
    def embedding_dim(self) -> int: ...

    def check_health(self) -> EmbeddingHealth: ...

    def embed_documents(
        self,
        texts: Sequence[str],
        *,
        keep_alive: str | int | None = None,
    ) -> EmbeddingBatchResult: ...

    def embed_query(
        self,
        query: str,
        *,
        keep_alive: str | int | None = None,
    ) -> EmbeddingQueryResult: ...

    def unload_model(self) -> None: ...
