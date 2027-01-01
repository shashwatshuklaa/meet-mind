from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

AppEnvironment = Literal["development", "test", "staging", "production"]
LogLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]
CookieSameSite = Literal["lax", "strict", "none"]


class Settings(BaseSettings):
    """Typed runtime configuration loaded from environment variables."""

    model_config = SettingsConfigDict(
        env_file=("../.env", ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    app_name: str = Field(default="MeetMind", min_length=1, max_length=100)
    app_env: AppEnvironment = "development"
    app_debug: bool = False
    log_level: LogLevel = "INFO"

    api_host: str = "127.0.0.1"
    api_port: int = Field(default=8000, ge=1, le=65535)
    cors_origins: str = "http://127.0.0.1:5173,http://localhost:5173"

    database_url: SecretStr = Field(
        description="SQLAlchemy PostgreSQL URL using the psycopg 3 driver.",
    )
    storage_dir: str = "./storage"

    # Authentication & session cookies
    session_cookie_name: str = Field(default="meetmind_session", min_length=1, max_length=64)
    csrf_cookie_name: str = Field(default="meetmind_csrf", min_length=1, max_length=64)
    csrf_header_name: str = Field(default="X-CSRF-Token", min_length=1, max_length=64)
    session_ttl_hours: int = Field(default=168, ge=1, le=2160)
    cookie_secure: bool = False
    cookie_samesite: CookieSameSite = "lax"
    auth_rate_limit_max_attempts: int = Field(default=10, ge=1, le=1000)
    auth_rate_limit_window_seconds: int = Field(default=60, ge=1, le=3600)

    # Audio upload constraints
    audio_max_upload_bytes: int = Field(default=200 * 1024 * 1024, ge=1024, le=1024 * 1024 * 1024)
    audio_allowed_extensions: str = ".wav,.mp3,.m4a,.ogg,.flac,.webm"

    # Job queue defaults
    job_default_lease_seconds: int = Field(default=120, ge=10, le=3600)
    job_default_max_attempts: int = Field(default=3, ge=1, le=10)

    @field_validator("log_level", mode="before")
    @classmethod
    def normalize_log_level(cls, value: object) -> object:
        if isinstance(value, str):
            return value.upper()
        return value

    @field_validator("cookie_samesite", mode="before")
    @classmethod
    def normalize_samesite(cls, value: object) -> object:
        if isinstance(value, str):
            return value.lower()
        return value

    @field_validator("database_url")
    @classmethod
    def validate_database_url(cls, value: SecretStr) -> SecretStr:
        raw = value.get_secret_value().strip()
        if not raw:
            raise ValueError("DATABASE_URL must not be empty.")
        if not raw.startswith("postgresql+psycopg://"):
            raise ValueError("DATABASE_URL must use the 'postgresql+psycopg://' scheme.")
        return SecretStr(raw)

    @field_validator("cors_origins")
    @classmethod
    def validate_cors_origins(cls, value: str) -> str:
        origins = [origin.strip() for origin in value.split(",") if origin.strip()]
        if not origins:
            raise ValueError("CORS_ORIGINS must include at least one explicit origin.")
        for origin in origins:
            if origin == "*":
                raise ValueError("CORS_ORIGINS must not use wildcard '*'.")
            if not origin.startswith(("http://", "https://")):
                raise ValueError("Each CORS origin must start with 'http://' or 'https://'.")
        return ",".join(origins)

    @field_validator("audio_allowed_extensions")
    @classmethod
    def validate_audio_extensions(cls, value: str) -> str:
        exts = [ext.strip().lower() for ext in value.split(",") if ext.strip()]
        if not exts:
            raise ValueError("AUDIO_ALLOWED_EXTENSIONS must include at least one extension.")
        for ext in exts:
            if not ext.startswith(".") or not ext[1:].isalnum():
                raise ValueError(f"Invalid audio extension: {ext!r}.")
        return ",".join(exts)

    @property
    def cors_origins_list(self) -> list[str]:
        return [origin.strip() for origin in self.cors_origins.split(",") if origin.strip()]

    @property
    def audio_allowed_extensions_set(self) -> frozenset[str]:
        return frozenset(
            ext.strip().lower() for ext in self.audio_allowed_extensions.split(",") if ext.strip()
        )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached application settings."""
    return Settings()
