from __future__ import annotations

import os
from collections.abc import Generator

import pytest
from fastapi.testclient import TestClient

# Provide a safe non-secret test URL before importing app modules.
os.environ.setdefault("APP_ENV", "test")
os.environ.setdefault(
    "DATABASE_URL", "postgresql+psycopg://testuser:testpass@127.0.0.1:5432/testdb"
)
os.environ.setdefault("CORS_ORIGINS", "http://127.0.0.1:5173")

from app.core.config import get_settings
from app.db.session import dispose_engine
from app.main import create_app


@pytest.fixture()
def client() -> Generator[TestClient]:
    get_settings.cache_clear()
    app = create_app()
    with TestClient(app) as test_client:
        yield test_client
    dispose_engine()
    get_settings.cache_clear()
