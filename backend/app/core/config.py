from __future__ import annotations

import re
from functools import lru_cache
from typing import Literal

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

AppEnvironment = Literal["development", "test", "staging", "production"]
LogLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]
CookieSameSite = Literal["lax", "strict", "none"]
SearchFTSConfig = Literal[
    "simple",
    "english",
    "spanish",
    "italian",
    "portuguese",
    "french",
    "german",
    "dutch",
]
_KEEP_ALIVE_RE = re.compile(r"^(?:0|[1-9]\d*(?:ms|s|m|h)?)$")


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

    # Expensive-endpoint rate limits (single-process in-memory sliding window)
    upload_rate_limit_max_attempts: int = Field(default=20, ge=1, le=1000)
    upload_rate_limit_window_seconds: int = Field(default=60, ge=1, le=3600)
    transcribe_rate_limit_max_attempts: int = Field(default=10, ge=1, le=1000)
    transcribe_rate_limit_window_seconds: int = Field(default=60, ge=1, le=3600)
    extract_rate_limit_max_attempts: int = Field(default=10, ge=1, le=1000)
    extract_rate_limit_window_seconds: int = Field(default=60, ge=1, le=3600)
    search_rate_limit_max_attempts: int = Field(default=60, ge=1, le=5000)
    search_rate_limit_window_seconds: int = Field(default=60, ge=1, le=3600)
    job_retry_rate_limit_max_attempts: int = Field(default=10, ge=1, le=1000)
    job_retry_rate_limit_window_seconds: int = Field(default=60, ge=1, le=3600)

    # Audio upload constraints
    audio_max_upload_bytes: int = Field(default=200 * 1024 * 1024, ge=1024, le=1024 * 1024 * 1024)
    audio_allowed_extensions: str = ".wav,.mp3,.m4a,.ogg,.flac,.webm"

    # Job queue defaults
    job_default_lease_seconds: int = Field(default=120, ge=10, le=3600)
    job_default_max_attempts: int = Field(default=3, ge=1, le=10)
    job_max_manual_retries: int = Field(default=5, ge=1, le=50)

    # Audio inspection, preprocessing & chunking (FFmpeg / ffprobe)
    ffmpeg_bin: str = Field(default="ffmpeg", min_length=1, max_length=255)
    ffprobe_bin: str = Field(default="ffprobe", min_length=1, max_length=255)
    audio_max_duration_seconds: int = Field(default=7200, ge=10, le=28800)
    audio_probe_timeout_seconds: int = Field(default=30, ge=5, le=300)
    audio_preprocess_timeout_seconds: int = Field(default=300, ge=10, le=1800)
    audio_enable_dynaudnorm: bool = True
    audio_stereo_correlation_threshold: float = Field(default=0.85, ge=0.0, le=1.0)
    audio_chunk_target_seconds: int = Field(default=60, ge=5, le=300)
    audio_chunk_max_seconds: int = Field(default=75, ge=10, le=600)

    # TinyASR native C API v10 (isolated subprocess)
    tinyasr_lib_path: str | None = None
    tinyasr_model_path: str | None = None
    tinyasr_vad_path: str | None = None
    tinyasr_threads: int = Field(default=2, ge=1, le=16)
    tinyasr_subprocess_timeout_seconds: int = Field(default=600, ge=10, le=3600)

    # Local AI Extraction (Ollama, sequential, keep_alive: 0)
    ollama_base_url: str = Field(default="http://127.0.0.1:11434", min_length=1, max_length=255)
    ollama_model: str = Field(default="qwen2.5:1.5b", min_length=1, max_length=120)
    ollama_timeout_seconds: int = Field(default=120, ge=5, le=600)
    ollama_num_ctx: int = Field(default=3072, ge=512, le=16384)
    ollama_repeat_penalty: float = Field(default=1.15, ge=1.0, le=2.0)
    ollama_num_predict_p1: int = Field(default=1280, ge=128, le=4096)
    ollama_num_predict_p2: int = Field(default=1024, ge=128, le=4096)
    extraction_chunk_max_chars: int = Field(default=2400, ge=400, le=8000)
    extraction_max_retries_per_chunk: int = Field(default=1, ge=0, le=3)
    extraction_prompt_version: str = Field(
        default="2P_v3_zeroshot_turnid_v1", min_length=1, max_length=64
    )

    # Local Semantic Embeddings & Hybrid Search (Phase 3B, Ollama nomic-embed-text)
    ollama_embed_model: str = Field(default="nomic-embed-text:latest", min_length=1, max_length=120)
    ollama_embed_dim: int = Field(default=768, ge=1, le=2000)
    ollama_embed_batch_size: int = Field(default=16, ge=1, le=128)
    ollama_embed_num_ctx: int = Field(default=2048, ge=256, le=8192)
    ollama_embed_timeout_seconds: int = Field(default=60, ge=5, le=600)
    ollama_embed_query_timeout_seconds: int = Field(default=5, ge=1, le=60)
    ollama_embed_query_keep_alive: str = Field(default="0", min_length=1, max_length=32)
    embedding_version: str = Field(
        default="nomic-embed-text-v1.5-d768-v1", min_length=1, max_length=64
    )
    search_chunk_target_chars: int = Field(default=800, ge=100, le=4000)
    search_chunk_max_chars: int = Field(default=1200, ge=200, le=8000)
    search_chunk_overlap_segments: int = Field(default=0, ge=0, le=3)
    search_fts_config: SearchFTSConfig = "english"
    search_rrf_k: int = Field(default=60, ge=1, le=500)
    search_max_query_length: int = Field(default=300, ge=10, le=1000)
    search_max_limit: int = Field(default=50, ge=1, le=100)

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

    @field_validator("ollama_base_url")
    @classmethod
    def validate_ollama_base_url(cls, value: str) -> str:
        cleaned = value.strip().rstrip("/")
        if not cleaned.startswith(("http://", "https://")):
            raise ValueError("OLLAMA_BASE_URL must start with 'http://' or 'https://'.")
        return cleaned

    @field_validator("search_fts_config", mode="before")
    @classmethod
    def normalize_search_fts_config(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip().lower()
        return value

    @field_validator("ollama_embed_model", "embedding_version")
    @classmethod
    def validate_nonblank_embedding_fields(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Embedding identifier must not be empty or whitespace.")
        return cleaned

    @field_validator("ollama_embed_query_keep_alive", mode="before")
    @classmethod
    def validate_embed_query_keep_alive(cls, value: object) -> str:
        if isinstance(value, bool):
            raise ValueError("OLLAMA_EMBED_QUERY_KEEP_ALIVE must be '0' or an Ollama duration.")
        cleaned = str(value).strip()
        if not _KEEP_ALIVE_RE.fullmatch(cleaned):
            raise ValueError(
                "OLLAMA_EMBED_QUERY_KEEP_ALIVE must be '0', a positive integer, "
                "or a duration like '30s' or '2m'."
            )
        return cleaned

    @model_validator(mode="after")
    def validate_search_chunk_bounds(self) -> Settings:
        if self.search_chunk_target_chars > self.search_chunk_max_chars:
            raise ValueError("SEARCH_CHUNK_TARGET_CHARS must not exceed SEARCH_CHUNK_MAX_CHARS.")
        return self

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
