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
