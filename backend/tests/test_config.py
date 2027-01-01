from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.core.config import Settings


def test_settings_masks_database_url_secret() -> None:
    secret_pw = "super-secret-value-123"
    settings = Settings(
        _env_file=None,
        database_url=f"postgresql+psycopg://meetmind:{secret_pw}@127.0.0.1:5432/meetmind",
    )
    assert secret_pw not in repr(settings)
    assert secret_pw not in str(settings)
    assert settings.database_url.get_secret_value().endswith("/meetmind")


def test_settings_normalizes_log_level_and_cors_origins() -> None:
    settings = Settings(
        _env_file=None,
        log_level="debug",
        cors_origins=" http://127.0.0.1:5173 , http://localhost:5173 ",
        database_url="postgresql+psycopg://u:p@127.0.0.1:5432/db",
    )
    assert settings.log_level == "DEBUG"
    assert settings.cors_origins_list == [
        "http://127.0.0.1:5173",
        "http://localhost:5173",
    ]


@pytest.mark.parametrize(
    "bad_url",
    [
        "",
        "sqlite:///./local.db",
        "postgresql://user:pass@127.0.0.1:5432/db",
    ],
)
def test_settings_rejects_invalid_database_url(bad_url: str) -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, database_url=bad_url)


@pytest.mark.parametrize(
    "bad_origins",
    [
        "",
        "   ",
        "*",
        "ftp://127.0.0.1:5173",
        "http://127.0.0.1:5173,*",
    ],
)
def test_settings_rejects_invalid_cors_origins(bad_origins: str) -> None:
    with pytest.raises(ValidationError):
        Settings(
            _env_file=None,
            cors_origins=bad_origins,
            database_url="postgresql+psycopg://u:p@127.0.0.1:5432/db",
        )


def test_settings_rejects_out_of_range_port() -> None:
    with pytest.raises(ValidationError):
        Settings(
            _env_file=None,
            api_port=70000,
            database_url="postgresql+psycopg://u:p@127.0.0.1:5432/db",
        )


def test_embedding_and_search_settings_defaults_and_normalization() -> None:
    settings = Settings(
        _env_file=None,
        database_url="postgresql+psycopg://u:p@127.0.0.1:5432/db",
        search_fts_config=" SIMPLE ",
        ollama_embed_query_keep_alive="2m",
    )
    assert settings.ollama_embed_model == "nomic-embed-text:latest"
    assert settings.ollama_embed_dim == 768
    assert settings.ollama_embed_batch_size == 16
    assert settings.ollama_embed_num_ctx == 2048
    assert settings.ollama_embed_timeout_seconds == 60
    assert settings.ollama_embed_query_timeout_seconds == 5
    assert settings.ollama_embed_query_keep_alive == "2m"
    assert settings.embedding_version == "nomic-embed-text-v1.5-d768-v1"
    assert settings.search_chunk_target_chars == 800
    assert settings.search_chunk_max_chars == 1200
    assert settings.search_chunk_overlap_segments == 0
    assert settings.search_fts_config == "simple"
    assert settings.search_rrf_k == 60
    assert settings.search_max_query_length == 300
    assert settings.search_max_limit == 50


@pytest.mark.parametrize(
    "overrides",
    [
        {"ollama_embed_model": "   "},
        {"embedding_version": "   "},
        {"ollama_embed_dim": 0},
        {"ollama_embed_dim": 2001},
        {"ollama_embed_batch_size": 0},
        {"ollama_embed_num_ctx": 128},
        {"ollama_embed_timeout_seconds": 4},
        {"ollama_embed_query_timeout_seconds": 0},
        {"ollama_embed_query_keep_alive": "-1"},
        {"ollama_embed_query_keep_alive": "forever"},
        {"ollama_embed_query_keep_alive": ""},
        {"ollama_embed_query_keep_alive": True},
        {"search_fts_config": "unknown"},
        {"search_fts_config": "english; DROP TABLE meetings"},
        {"search_chunk_target_chars": 1500, "search_chunk_max_chars": 1200},
        {"search_chunk_overlap_segments": 4},
        {"search_rrf_k": 0},
        {"search_max_query_length": 5},
        {"search_max_limit": 101},
    ],
)
def test_embedding_and_search_settings_reject_invalid_values(overrides: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        Settings(
            _env_file=None,
            database_url="postgresql+psycopg://u:p@127.0.0.1:5432/db",
            **overrides,
        )
