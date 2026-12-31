from __future__ import annotations

from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError

from app.db.session import DatabaseHealth, check_database_readiness


def test_liveness_returns_ok(client: TestClient) -> None:
    response = client.get("/api/v1/health/live")
    assert response.status_code == 200
    assert response.json() == {
        "status": "ok",
        "service": "MeetMind",
        "environment": "test",
    }


def test_readiness_returns_200_when_database_and_pgvector_ready(client: TestClient) -> None:
    with patch(
        "app.api.routes.health.check_database_readiness",
        return_value=DatabaseHealth(connected=True, pgvector_enabled=True),
    ):
        response = client.get("/api/v1/health/ready")

    assert response.status_code == 200
    assert response.json() == {
        "status": "ready",
        "database": "ok",
        "pgvector_enabled": True,
    }


def test_readiness_returns_503_without_leaking_credentials(client: TestClient) -> None:
    secret_marker = "leaked-db-secret-token"
    with patch(
        "app.api.routes.health.check_database_readiness",
        return_value=DatabaseHealth(connected=False, pgvector_enabled=False),
    ):
        response = client.get("/api/v1/health/ready")

    assert response.status_code == 503
    assert response.json() == {
        "status": "unavailable",
        "database": "unavailable",
        "pgvector_enabled": False,
    }
    assert secret_marker not in response.text


def test_check_database_readiness_handles_sqlalchemy_error_safely() -> None:
    class FailingEngine:
        def connect(self) -> None:
            raise OperationalError(
                statement="SELECT 1",
                params={},
                orig=RuntimeError("password=do-not-leak"),
            )

    result = check_database_readiness(engine=FailingEngine())  # type: ignore[arg-type]
    assert result == DatabaseHealth(connected=False, pgvector_enabled=False)


def test_cors_allows_configured_origin_and_blocks_unknown(client: TestClient) -> None:
    allowed = client.options(
        "/api/v1/health/live",
        headers={
            "Origin": "http://127.0.0.1:5173",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert allowed.headers.get("access-control-allow-origin") == "http://127.0.0.1:5173"

    blocked = client.options(
        "/api/v1/health/live",
        headers={
            "Origin": "http://evil.example.com",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert blocked.headers.get("access-control-allow-origin") is None
