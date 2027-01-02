"""Fail-closed PostgreSQL safety guard for destructive integration tests.

Never allows integration fixtures (especially those running ``TRUNCATE ... CASCADE``)
to silently fall back to ``DATABASE_URL`` or touch a non-disposable database.
"""

from __future__ import annotations

import os
from urllib.parse import urlsplit

from sqlalchemy import create_engine, text
from sqlalchemy.exc import OperationalError

APPROVED_DISPOSABLE_DB_NAMES: frozenset[str] = frozenset({"meetmind_ci"})
_DISALLOWED_APP_ENVS: frozenset[str] = frozenset({"production", "staging", "prod", "stage"})


class UnsafeTestDatabaseError(RuntimeError):
    """Raised when a configured test database URL fails safety validation."""


def _extract_db_name(url: str) -> str:
    parsed = urlsplit(url)
    return parsed.path.lstrip("/").split("/", 1)[0].strip()


def validate_test_database_url(url: str | None, *, app_env: str | None = None) -> str:
    """Validate that ``url`` targets an explicitly approved disposable test database.

    Pure function — performs no network or database connection and never includes
    credentials in raised error messages.
    """
    resolved_env = (app_env if app_env is not None else os.environ.get("APP_ENV", "")).strip()
    env_lower = resolved_env.lower()
    if env_lower in _DISALLOWED_APP_ENVS:
        raise UnsafeTestDatabaseError(
            f"Refusing to run destructive PostgreSQL tests with APP_ENV={resolved_env!r}."
        )
    if env_lower != "test":
        raise UnsafeTestDatabaseError(
            f"Destructive PostgreSQL integration tests require APP_ENV=test (got {resolved_env!r})."
        )

    cleaned = (url or "").strip()
    if not cleaned:
        raise UnsafeTestDatabaseError(
            "TEST_DATABASE_URL must be explicitly set for PostgreSQL integration tests. "
            "Silent fallback to DATABASE_URL is disabled."
        )
    if not cleaned.startswith("postgresql+psycopg://"):
        raise UnsafeTestDatabaseError(
            "TEST_DATABASE_URL must use the 'postgresql+psycopg://' scheme."
        )

    db_name = _extract_db_name(cleaned)
    if not db_name:
        raise UnsafeTestDatabaseError("TEST_DATABASE_URL is missing a database name.")
    db_lower = db_name.lower()
    if not (db_lower.endswith("_test") or db_lower in APPROVED_DISPOSABLE_DB_NAMES):
        raise UnsafeTestDatabaseError(
            f"Database name {db_name!r} is not an approved disposable test database. "
            "Use a database ending in '_test' (e.g., 'meetmind_test') or 'meetmind_ci'."
        )
    return cleaned


def assert_safe_for_truncate(url: str | None, *, app_env: str | None = None) -> str:
    """Fail-closed guard invoked immediately before executing ``TRUNCATE`` SQL."""
    return validate_test_database_url(url, app_env=app_env)


def resolve_pg_test_url(*, required_tables: tuple[str, ...] = ()) -> str | None:
    """Return validated ``TEST_DATABASE_URL`` if reachable and migrated, else ``None``.

    Never falls back to ``DATABASE_URL``. If ``TEST_DATABASE_URL`` IS set, safety
    validation runs immediately and raises ``UnsafeTestDatabaseError`` on unsafe
    configuration even when ``REQUIRE_PG_TESTS`` is disabled.
    """
    raw_url = os.environ.get("TEST_DATABASE_URL")
    if raw_url is None or not raw_url.strip():
        return None

    validated_url = validate_test_database_url(raw_url)
    engine = create_engine(validated_url, connect_args={"connect_timeout": 2})
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
            if required_tables:
                found = conn.execute(
                    text(
                        "SELECT count(*) FROM information_schema.tables "
                        "WHERE table_schema = 'public' AND table_name = ANY(:names)"
                    ),
                    {"names": list(required_tables)},
                ).scalar()
                if int(found or 0) != len(set(required_tables)):
                    return None
    except OperationalError:
        return None
    finally:
        engine.dispose()
    return validated_url
