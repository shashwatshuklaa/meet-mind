from __future__ import annotations

import io
import json
import math
import os
import urllib.error
from typing import Any
from unittest.mock import patch

import pytest

from app.providers.embedding import (
    DOCUMENT_PREFIX,
    QUERY_PREFIX,
    EmbeddingError,
    EmbeddingProvider,
    OllamaEmbeddingProvider,
)

_DIM = 768


class _FakeHTTPResponse:
    def __init__(self, body: dict[str, Any] | list[Any] | str) -> None:
        if isinstance(body, str):
            self._bytes = body.encode("utf-8")
        else:
            self._bytes = json.dumps(body).encode("utf-8")

    def read(self) -> bytes:
        return self._bytes

    def __enter__(self) -> _FakeHTTPResponse:
        return self

    def __exit__(self, *_args: object) -> None:
        return None


def _unit_vec(seed: float = 1.0, dim: int = _DIM) -> list[float]:
    val = 1.0 / math.sqrt(dim)
    return [val * seed] * dim


def test_ollama_embedding_provider_satisfies_protocol() -> None:
    provider: EmbeddingProvider = OllamaEmbeddingProvider()
    assert provider.model_name == "nomic-embed-text:latest"
    assert provider.embedding_dim == 768


def test_embed_documents_and_query_apply_required_prefixes_and_keep_alive() -> None:
    provider = OllamaEmbeddingProvider(
        base_url="http://127.0.0.1:11434/",
        model="nomic-embed-text:latest",
        embedding_dim=_DIM,
        batch_size=16,
        num_ctx=2048,
        timeout_seconds=60,
        query_timeout_seconds=5,
        query_keep_alive=0,
    )
    captured: list[tuple[str, int, dict[str, Any]]] = []

    def fake_urlopen(req: Any, timeout: int = 0) -> _FakeHTTPResponse:
        payload = json.loads(req.data.decode("utf-8"))
        captured.append((req.full_url, timeout, payload))
        return _FakeHTTPResponse(
            {
                "model": "nomic-embed-text:latest",
                "embeddings": [_unit_vec(float(i + 1)) for i in range(len(payload["input"]))],
                "prompt_eval_count": 18,
                "load_duration": 258_000_000,
                "total_duration": 296_800_000,
            }
        )

    with patch("urllib.request.urlopen", side_effect=fake_urlopen):
        doc_res = provider.embed_documents(["First note", "Second note"])
        query_res = provider.embed_query("cursor pagination")

    assert len(captured) == 2
    doc_url, doc_timeout, doc_payload = captured[0]
    assert doc_url == "http://127.0.0.1:11434/api/embed"
    assert doc_timeout == 60
    assert doc_payload["model"] == "nomic-embed-text:latest"
    assert doc_payload["input"] == [
        f"{DOCUMENT_PREFIX}First note",
        f"{DOCUMENT_PREFIX}Second note",
    ]
    assert doc_payload["keep_alive"] == 0
    assert doc_payload["options"] == {"num_ctx": 2048}

    assert len(doc_res.vectors) == 2
    assert len(doc_res.vectors[0]) == _DIM
    assert doc_res.prompt_tokens == 18
    assert doc_res.load_duration_ms == 258.0
    assert doc_res.total_duration_ms == 296.8

    q_url, q_timeout, q_payload = captured[1]
    assert q_url == "http://127.0.0.1:11434/api/embed"
    assert q_timeout == 5
    assert q_payload["input"] == [f"{QUERY_PREFIX}cursor pagination"]
    assert q_payload["keep_alive"] == 0
    assert len(query_res.vector) == _DIM


def test_embed_documents_batches_and_unloads_only_on_final_batch() -> None:
    provider = OllamaEmbeddingProvider(batch_size=2, embedding_dim=_DIM)
    captured_payloads: list[dict[str, Any]] = []

    def fake_urlopen(req: Any, timeout: int = 0) -> _FakeHTTPResponse:
        payload = json.loads(req.data.decode("utf-8"))
        captured_payloads.append(payload)
        return _FakeHTTPResponse(
            {
                "model": "nomic-embed-text:latest",
                "embeddings": [_unit_vec() for _ in payload["input"]],
                "prompt_eval_count": len(payload["input"]) * 5,
            }
        )

    with patch("urllib.request.urlopen", side_effect=fake_urlopen):
        res = provider.embed_documents(["a", "b", "c", "d", "e"])

    assert len(captured_payloads) == 3
    assert [len(p["input"]) for p in captured_payloads] == [2, 2, 1]
    assert "keep_alive" not in captured_payloads[0]
    assert "keep_alive" not in captured_payloads[1]
    assert captured_payloads[2]["keep_alive"] == 0
    assert len(res.vectors) == 5
    assert res.prompt_tokens == 25


def test_embed_documents_multi_batch_failure_triggers_unload() -> None:
    provider = OllamaEmbeddingProvider(batch_size=2, embedding_dim=_DIM)
    calls: list[str] = []

    def fake_urlopen(req: Any, timeout: int = 0) -> _FakeHTTPResponse:
        calls.append(req.full_url)
        if len(calls) == 1:
            return _FakeHTTPResponse({"embeddings": [_unit_vec(), _unit_vec()]})
        if req.full_url.endswith("/api/embed"):
            raise TimeoutError("timed out")
        return _FakeHTTPResponse({"done": True})

    with (
        patch("urllib.request.urlopen", side_effect=fake_urlopen),
        pytest.raises(EmbeddingError) as exc,
    ):
        provider.embed_documents(["a", "b", "c"])

    assert exc.value.code == "ollama_timeout"
    assert exc.value.retryable is True
    assert calls[-1].endswith("/api/generate")


def test_embed_empty_and_whitespace_inputs() -> None:
    provider = OllamaEmbeddingProvider(embedding_dim=_DIM)

    # Empty document sequence makes zero HTTP calls.
    with patch("urllib.request.urlopen") as mock_open:
        empty_res = provider.embed_documents([])
    assert empty_res.vectors == []
    mock_open.assert_not_called()

    with pytest.raises(EmbeddingError) as doc_exc:
        provider.embed_documents(["valid", "   "])
    assert doc_exc.value.code == "embedding_empty_input"
    assert doc_exc.value.retryable is False

    with pytest.raises(EmbeddingError) as q_exc:
        provider.embed_query("   ")
    assert q_exc.value.code == "embedding_empty_input"
    assert q_exc.value.retryable is False


@pytest.mark.parametrize("bad_dim", [_DIM - 1, _DIM + 1, 10])
def test_embed_rejects_incorrect_vector_dimensions(bad_dim: int) -> None:
    provider = OllamaEmbeddingProvider(embedding_dim=_DIM)
    with (
        patch(
            "urllib.request.urlopen",
            return_value=_FakeHTTPResponse({"embeddings": [_unit_vec(dim=bad_dim)]}),
        ),
        pytest.raises(EmbeddingError) as exc,
    ):
        provider.embed_query("dimension check")
    assert exc.value.code == "embedding_dim_mismatch"
    assert exc.value.retryable is False


def test_embed_rejects_wrong_vector_count() -> None:
    provider = OllamaEmbeddingProvider(embedding_dim=_DIM)
    with (
        patch(
            "urllib.request.urlopen",
            return_value=_FakeHTTPResponse({"embeddings": [_unit_vec()]}),
        ),
        pytest.raises(EmbeddingError) as exc,
    ):
        provider.embed_documents(["one", "two"])
    assert exc.value.code == "embedding_count_mismatch"
    assert exc.value.retryable is True


@pytest.mark.parametrize("bad_token", ["NaN", "Infinity", "-Infinity"])
def test_embed_rejects_nonfinite_vectors(bad_token: str) -> None:
    provider = OllamaEmbeddingProvider(embedding_dim=3)
    raw = f'{{"embeddings": [[0.5, {bad_token}, 0.2]]}}'
    with (
        patch("urllib.request.urlopen", return_value=_FakeHTTPResponse(raw)),
        pytest.raises(EmbeddingError) as exc,
    ):
        provider.embed_query("nonfinite")
    assert exc.value.code == "embedding_nonfinite_vector"
    assert exc.value.retryable is False


@pytest.mark.parametrize("bad_value", [True, False, "0.5", None])
def test_embed_rejects_non_numeric_vector_entries(bad_value: Any) -> None:
    provider = OllamaEmbeddingProvider(embedding_dim=3)
    with (
        patch(
            "urllib.request.urlopen",
            return_value=_FakeHTTPResponse({"embeddings": [[0.5, bad_value, 0.2]]}),
        ),
        pytest.raises(EmbeddingError) as exc,
    ):
        provider.embed_query("bad type")
    assert exc.value.code == "embedding_invalid_vector"
    assert exc.value.retryable is False


def test_embed_rejects_zero_norm_vector() -> None:
    provider = OllamaEmbeddingProvider(embedding_dim=_DIM)
    with (
        patch(
            "urllib.request.urlopen",
            return_value=_FakeHTTPResponse({"embeddings": [[0.0] * _DIM]}),
        ),
        pytest.raises(EmbeddingError) as exc,
    ):
        provider.embed_query("zero norm")
    assert exc.value.code == "embedding_zero_norm_vector"
    assert exc.value.retryable is False


@pytest.mark.parametrize(
    ("body", "expected_code"),
    [
        ("", "ollama_empty_response"),
        ("   ", "ollama_empty_response"),
        ("{not-json", "ollama_invalid_response"),
        ([1, 2, 3], "ollama_invalid_response"),
        ({}, "ollama_missing_embeddings"),
        ({"embeddings": "not-a-list"}, "ollama_missing_embeddings"),
    ],
)
def test_embed_handles_malformed_json_and_missing_fields(
    body: dict[str, Any] | list[Any] | str,
    expected_code: str,
) -> None:
    provider = OllamaEmbeddingProvider(embedding_dim=_DIM)
    with (
        patch("urllib.request.urlopen", return_value=_FakeHTTPResponse(body)),
        pytest.raises(EmbeddingError) as exc,
    ):
        provider.embed_query("malformed")
    assert exc.value.code == expected_code
    assert exc.value.retryable is True


def test_embed_handles_connection_and_timeout_errors() -> None:
    provider = OllamaEmbeddingProvider(embedding_dim=_DIM)

    with (
        patch("urllib.request.urlopen", side_effect=TimeoutError("deadline")),
        pytest.raises(EmbeddingError) as exc,
    ):
        provider.embed_query("timeout")
    assert exc.value.code == "ollama_timeout"
    assert exc.value.retryable is True

    with (
        patch(
            "urllib.request.urlopen",
            side_effect=urllib.error.URLError(TimeoutError("socket timeout")),
        ),
        pytest.raises(EmbeddingError) as exc2,
    ):
        provider.embed_query("nested timeout")
    assert exc2.value.code == "ollama_timeout"
    assert exc2.value.retryable is True

    with (
        patch(
            "urllib.request.urlopen",
            side_effect=urllib.error.URLError(ConnectionRefusedError("refused")),
        ),
        pytest.raises(EmbeddingError) as exc3,
    ):
        provider.embed_query("offline")
    assert exc3.value.code == "ollama_unreachable"
    assert exc3.value.retryable is True


@pytest.mark.parametrize(
    ("status_code", "expected_retryable"),
    [
        (429, True),
        (502, True),
        (503, True),
        (504, True),
        (400, False),
        (404, False),
        (500, False),
    ],
)
def test_embed_classifies_http_errors(status_code: int, expected_retryable: bool) -> None:
    provider = OllamaEmbeddingProvider(embedding_dim=_DIM)
    http_err = urllib.error.HTTPError(
        url="http://127.0.0.1:11434/api/embed",
        code=status_code,
        msg="error",
        hdrs={},  # type: ignore[arg-type]
        fp=io.BytesIO(b"upstream detail"),
    )
    with (
        patch("urllib.request.urlopen", side_effect=http_err),
        pytest.raises(EmbeddingError) as exc,
    ):
        provider.embed_query("http failure")
    assert exc.value.code == "ollama_http_error"
    assert exc.value.retryable is expected_retryable


def test_check_health_and_unload_and_custom_keep_alive() -> None:
    provider = OllamaEmbeddingProvider(
        model="nomic-embed-text:latest",
        embedding_dim=_DIM,
        query_keep_alive="2m",
    )
    captured: list[tuple[str, dict[str, Any] | None]] = []

    def fake_urlopen(req: Any, timeout: int = 0) -> _FakeHTTPResponse:
        payload = json.loads(req.data.decode("utf-8")) if req.data else None
        captured.append((req.full_url, payload))
        if req.full_url.endswith("/api/tags"):
            return _FakeHTTPResponse({"models": [{"name": "nomic-embed-text:latest"}]})
        if req.full_url.endswith("/api/embed"):
            return _FakeHTTPResponse({"embeddings": [_unit_vec()]})
        return _FakeHTTPResponse({"done": True})

    with patch("urllib.request.urlopen", side_effect=fake_urlopen):
        health = provider.check_health()
        assert health.reachable is True
        assert health.model_available is True
        assert health.embedding_dim == _DIM

        provider.embed_query("hello")
        provider.embed_documents(["doc"], keep_alive="30s")
        provider.unload_model()

    assert captured[1][1] is not None and captured[1][1]["keep_alive"] == "2m"
    assert captured[2][1] is not None and captured[2][1]["keep_alive"] == "30s"
    assert captured[3][0].endswith("/api/generate")
    assert captured[3][1] == {"model": "nomic-embed-text:latest", "keep_alive": 0}

    # Unreachable health check returns structured unhealthy status rather than raising.
    with patch(
        "urllib.request.urlopen",
        side_effect=urllib.error.URLError(ConnectionRefusedError("offline")),
    ):
        down_health = provider.check_health()
    assert down_health.reachable is False
    assert down_health.model_available is False

    # unload_model swallows provider errors cleanly as best-effort cleanup.
    with patch(
        "urllib.request.urlopen",
        side_effect=urllib.error.URLError(ConnectionRefusedError("offline")),
    ):
        provider.unload_model()


def test_check_health_detects_missing_model_and_matches_latest_alias() -> None:
    provider_short = OllamaEmbeddingProvider(model="nomic-embed-text", embedding_dim=_DIM)
    with patch(
        "urllib.request.urlopen",
        return_value=_FakeHTTPResponse({"models": [{"name": "nomic-embed-text:latest"}]}),
    ):
        assert provider_short.check_health().model_available is True

    with patch(
        "urllib.request.urlopen",
        return_value=_FakeHTTPResponse({"models": [{"name": "qwen2.5:1.5b"}]}),
    ):
        missing = provider_short.check_health()
        assert missing.reachable is True
        assert missing.model_available is False
        assert missing.detail is not None


@pytest.mark.parametrize(
    "kwargs",
    [
        {"base_url": "ftp://127.0.0.1:11434"},
        {"model": "   "},
        {"embedding_dim": 0},
        {"batch_size": 0},
        {"num_ctx": 0},
        {"timeout_seconds": 0},
        {"query_timeout_seconds": 0},
        {"query_keep_alive": "-1"},
        {"query_keep_alive": "forever"},
    ],
)
def test_provider_constructor_rejects_invalid_options(kwargs: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        OllamaEmbeddingProvider(**kwargs)


def _cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb)


@pytest.mark.ollama
def test_real_local_ollama_nomic_embed_smoke() -> None:
    base_url = os.environ.get("OLLAMA_BASE_URL", "http://127.0.0.1:11434")
    model = os.environ.get("OLLAMA_EMBED_MODEL", "nomic-embed-text:latest")
    dim = int(os.environ.get("OLLAMA_EMBED_DIM", "768"))

    provider = OllamaEmbeddingProvider(
        base_url=base_url,
        model=model,
        embedding_dim=dim,
        batch_size=16,
        num_ctx=2048,
        timeout_seconds=60,
        query_timeout_seconds=15,
        query_keep_alive=0,
    )
    health = provider.check_health()
    if not (health.reachable and health.model_available):
        pytest.skip(f"Local Ollama embedding model '{model}' not available at {base_url}.")

    try:
        docs = [
            "We agreed to switch list endpoints to cursor pagination before the beta release.",
            "We decided to defer automated speaker diarization and ship manual speaker labels.",
            "Parking validation for visitors on the east garage level expires at six pm.",
        ]
        batch_res = provider.embed_documents(docs)
        assert len(batch_res.vectors) == 3
        for vec in batch_res.vectors:
            assert len(vec) == dim
            assert all(math.isfinite(v) for v in vec)
            norm = math.sqrt(sum(v * v for v in vec))
            assert abs(norm - 1.0) < 1e-3

        q_res_1 = provider.embed_query("postpone automatic speaker separation")
        q_res_2 = provider.embed_query("postpone automatic speaker separation")
        assert len(q_res_1.vector) == dim
        # Determinism check
        max_abs_diff = max(abs(a - b) for a, b in zip(q_res_1.vector, q_res_2.vector, strict=True))
        assert max_abs_diff < 1e-5

        sims = [_cosine(q_res_1.vector, doc_vec) for doc_vec in batch_res.vectors]
        assert sims[1] > sims[0]
        assert sims[1] > sims[2]
    finally:
        provider.unload_model()
