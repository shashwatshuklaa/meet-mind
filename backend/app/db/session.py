from __future__ import annotations

import logging
from collections.abc import Generator
from dataclasses import dataclass

from sqlalchemy import Engine, create_engine, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import get_settings

logger = logging.getLogger(__name__)

_engine: Engine | None = None
_session_factory: sessionmaker[Session] | None = None


@dataclass(frozen=True)
class DatabaseHealth:
    connected: bool
    pgvector_enabled: bool


def get_engine() -> Engine:
    """Lazily create and return the shared SQLAlchemy engine."""
    global _engine, _session_factory
    if _engine is None:
        settings = get_settings()
        _engine = create_engine(
            settings.database_url.get_secret_value(),
            pool_pre_ping=True,
            pool_size=3,
            max_overflow=2,
            pool_timeout=10,
            connect_args={"connect_timeout": 5},
        )
        _session_factory = sessionmaker(bind=_engine, autoflush=False, autocommit=False)
    return _engine


def get_db_session() -> Generator[Session]:
    """Yield a database session scoped to a single request."""
    if _session_factory is None:
        get_engine()
    assert _session_factory is not None
    session = _session_factory()
    try:
        yield session
    finally:
        session.close()


def dispose_engine() -> None:
    """Dispose the shared SQLAlchemy engine and reset cached references."""
    global _engine, _session_factory
    if _engine is not None:
        _engine.dispose()
    _engine = None
    _session_factory = None


def check_database_readiness(engine: Engine | None = None) -> DatabaseHealth:
    """Verify database connectivity and whether the pgvector extension is installed."""
    target_engine = engine if engine is not None else get_engine()
    try:
        with target_engine.connect() as connection:
            connection.execute(text("SELECT 1"))
            pgvector_enabled = bool(
                connection.execute(
                    text("SELECT EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'vector')")
                ).scalar()
            )
        return DatabaseHealth(connected=True, pgvector_enabled=pgvector_enabled)
    except SQLAlchemyError as exc:
        logger.warning("Database readiness check failed (%s).", type(exc).__name__)
        return DatabaseHealth(connected=False, pgvector_enabled=False)
