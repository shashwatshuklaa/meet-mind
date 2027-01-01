from __future__ import annotations

import os
import uuid
from collections.abc import Generator
from datetime import timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select, text
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session, sessionmaker

from app.api.deps import reset_auth_rate_limiters
from app.core.config import get_settings
from app.core.errors import AppError
from app.core.security import hash_token, utcnow
from app.db.session import dispose_engine
from app.main import create_app
from app.models.audit import AuditEvent
from app.models.job import ProcessingJob
from app.models.meeting import AudioAsset
from app.models.user import User, UserSession
from app.services.jobs import (
    InvalidJobTransitionError,
    acquire_next_job,
    complete_job,
    enqueue_job,
    fail_job,
    heartbeat_job,
    recover_stale_leases,
    start_job,
)


def _make_wav_bytes(payload_size: int = 256) -> bytes:
    data = bytes(i % 256 for i in range(payload_size))
    riff_size = 36 + len(data)
    return (
        b"RIFF"
        + riff_size.to_bytes(4, "little")
        + b"WAVEfmt "
        + (16).to_bytes(4, "little")
        + (1).to_bytes(2, "little")
        + (1).to_bytes(2, "little")
        + (16000).to_bytes(4, "little")
        + (32000).to_bytes(4, "little")
        + (2).to_bytes(2, "little")
        + (16).to_bytes(2, "little")
        + b"data"
        + len(data).to_bytes(4, "little")
        + data
    )


def _pg_url() -> str | None:
    url = os.environ.get("TEST_DATABASE_URL") or os.environ.get("DATABASE_URL")
    if not url or not url.startswith("postgresql+psycopg://"):
        return None
    engine = create_engine(url, connect_args={"connect_timeout": 2})
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
            has_users = bool(
                conn.execute(
                    text(
                        "SELECT EXISTS ("
                        "SELECT 1 FROM information_schema.tables "
                        "WHERE table_schema = 'public' AND table_name = 'users'"
                        ")"
                    )
                ).scalar()
            )
            if not has_users:
                return None
    except OperationalError:
        return None
    finally:
        engine.dispose()
    return url


PG_URL = _pg_url()
REQUIRE_PG_TESTS = os.environ.get("REQUIRE_PG_TESTS", "").strip().lower() in {
    "1",
    "true",
    "yes",
}
if PG_URL is None and REQUIRE_PG_TESTS:
    raise RuntimeError(
        "REQUIRE_PG_TESTS is enabled, but PostgreSQL with the migrated Phase 1 schema "
        "is not reachable via TEST_DATABASE_URL/DATABASE_URL."
    )

pytestmark = pytest.mark.skipif(
    PG_URL is None,
    reason="PostgreSQL with Phase 1 schema is not reachable via TEST_DATABASE_URL/DATABASE_URL.",
)


@pytest.fixture()
def pg_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Generator[dict[str, object]]:
    assert PG_URL is not None
    storage_dir = tmp_path / "audio_storage"
    monkeypatch.setenv("DATABASE_URL", PG_URL)
    monkeypatch.setenv("STORAGE_DIR", str(storage_dir))
    monkeypatch.setenv("APP_ENV", "test")
    monkeypatch.setenv("CORS_ORIGINS", "http://127.0.0.1:5173")
    monkeypatch.setenv("COOKIE_SECURE", "false")
    monkeypatch.setenv("AUTH_RATE_LIMIT_MAX_ATTEMPTS", "25")
    monkeypatch.setenv("AUTH_RATE_LIMIT_WINDOW_SECONDS", "60")
    monkeypatch.setenv("AUDIO_MAX_UPLOAD_BYTES", "65536")

    reset_auth_rate_limiters()
    dispose_engine()
    get_settings.cache_clear()

    engine = create_engine(PG_URL)
    SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)

    def truncate_all() -> None:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "TRUNCATE TABLE audit_events, processing_jobs, audio_assets, "
                    "participants, meetings, memberships, workspaces, sessions, users "
                    "CASCADE"
                )
            )

    truncate_all()
    app = create_app()
    with TestClient(app) as client:
        yield {
            "client": client,
            "app": app,
            "engine": engine,
            "session_factory": SessionLocal,
            "storage_dir": storage_dir,
        }

    truncate_all()
    engine.dispose()
    dispose_engine()
    get_settings.cache_clear()
    reset_auth_rate_limiters()


def _register(
    client: TestClient,
    *,
    email: str,
    password: str = "correct-horse-battery",
    display_name: str = "Maya Lin",
    workspace_name: str | None = "Maya Workspace",
) -> tuple[dict[str, object], dict[str, str]]:
    resp = client.post(
        "/api/v1/auth/register",
        json={
            "email": email,
            "password": password,
            "display_name": display_name,
            "workspace_name": workspace_name,
        },
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    csrf = body["csrf_token"]
    return body, {"X-CSRF-Token": csrf}


def _new_client(app: object) -> TestClient:
    return TestClient(app)  # type: ignore[arg-type]


def test_auth_lifecycle_hashing_expiry_revocation_and_csrf(pg_env: dict[str, object]) -> None:
    client: TestClient = pg_env["client"]  # type: ignore[assignment]
    session_factory: sessionmaker[Session] = pg_env["session_factory"]  # type: ignore[assignment]

    body, csrf_headers = _register(client, email="Maya@Example.com")
    assert body["user"]["email"] == "maya@example.com"
    session_cookie = client.cookies.get("meetmind_session")
    assert session_cookie is not None

    # Verify Argon2id password hash & hashed session token in PostgreSQL
    with session_factory() as db:
        user = db.execute(select(User).where(User.email == "maya@example.com")).scalar_one()
        assert user.password_hash.startswith("$argon2id$")
        assert "correct-horse-battery" not in user.password_hash
        stored_session = db.execute(select(UserSession)).scalar_one()
        assert stored_session.token_hash == hash_token(session_cookie)
        assert stored_session.token_hash != session_cookie

    # Duplicate email fails cleanly
    dup = client.post(
        "/api/v1/auth/register",
        json={
            "email": "maya@example.com",
            "password": "another-strong-password",
            "display_name": "Duplicate",
        },
    )
    assert dup.status_code == 409

    # Missing or invalid CSRF token blocked on mutating request
    no_csrf = client.post("/api/v1/workspaces", json={"name": "Blocked"})
    assert no_csrf.status_code == 403
    assert no_csrf.json()["error"]["code"] == "csrf_validation_failed"

    bad_csrf = client.post(
        "/api/v1/workspaces",
        json={"name": "Blocked"},
        headers={"X-CSRF-Token": "wrong-token"},
    )
    assert bad_csrf.status_code == 403

    # Valid CSRF succeeds
    ok_ws = client.post("/api/v1/workspaces", json={"name": "Research Lab"}, headers=csrf_headers)
    assert ok_ws.status_code == 201

    # Logout revokes session server-side immediately
    assert client.post("/api/v1/auth/logout", headers=csrf_headers).status_code == 204
    assert client.get("/api/v1/auth/me").status_code == 401

    # Reusing revoked token fails even if manually attached
    client.cookies.set("meetmind_session", session_cookie)
    assert client.get("/api/v1/auth/me").status_code == 401

    # Invalid credentials return 401 and record audit event
    client.cookies.clear()
    bad_login = client.post(
        "/api/v1/auth/login",
        json={"email": "maya@example.com", "password": "wrong-password"},
    )
    assert bad_login.status_code == 401
    unknown_login = client.post(
        "/api/v1/auth/login",
        json={"email": "nobody@example.com", "password": "wrong-password"},
    )
    assert unknown_login.status_code == 401

    # Disallowed Origin on login rejected (defense-in-depth)
    bad_origin = client.post(
        "/api/v1/auth/login",
        json={"email": "maya@example.com", "password": "correct-horse-battery"},
        headers={"Origin": "https://evil.example"},
    )
    assert bad_origin.status_code == 403

    # Valid login + session expiry enforcement
    good_login = client.post(
        "/api/v1/auth/login",
        json={"email": "maya@example.com", "password": "correct-horse-battery"},
    )
    assert good_login.status_code == 200
    assert client.get("/api/v1/auth/me").status_code == 200
    with session_factory() as db:
        active = (
            db.execute(select(UserSession).where(UserSession.revoked_at.is_(None)))
            .scalars()
            .first()
        )
        assert active is not None
        active.expires_at = utcnow() - timedelta(minutes=5)
        db.commit()
    assert client.get("/api/v1/auth/me").status_code == 401

    with session_factory() as db:
        events = db.execute(select(AuditEvent.event_type)).scalars().all()
        assert "auth.register" in events
        assert "auth.logout" in events
        assert "auth.login_failed" in events
        assert "auth.login_succeeded" in events


def test_auth_rate_limiting(pg_env: dict[str, object], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AUTH_RATE_LIMIT_MAX_ATTEMPTS", "2")
    monkeypatch.setenv("AUTH_RATE_LIMIT_WINDOW_SECONDS", "60")
    reset_auth_rate_limiters()
    get_settings.cache_clear()
    app = create_app()
    with _new_client(app) as client:
        for _ in range(2):
            resp = client.post(
                "/api/v1/auth/login",
                json={"email": "ratelimit@example.com", "password": "bad"},
            )
            assert resp.status_code == 401
        blocked = client.post(
            "/api/v1/auth/login",
            json={"email": "ratelimit@example.com", "password": "bad"},
        )
        assert blocked.status_code == 429
        assert "retry-after" in blocked.headers


def test_workspace_roles_cross_tenant_isolation_and_composite_fk(
    pg_env: dict[str, object],
) -> None:
    app = pg_env["app"]
    session_factory: sessionmaker[Session] = pg_env["session_factory"]  # type: ignore[assignment]

    with (
        _new_client(app) as owner_client,
        _new_client(app) as other_client,
        _new_client(app) as viewer_client,
    ):
        owner_body, owner_csrf = _register(
            owner_client, email="owner@example.com", display_name="Owner"
        )
        other_body, other_csrf = _register(
            other_client, email="other@example.com", display_name="Other"
        )
        viewer_body, viewer_csrf = _register(
            viewer_client, email="viewer@example.com", display_name="Viewer"
        )

        owner_ws = owner_client.get("/api/v1/workspaces").json()[0]
        other_ws = other_client.get("/api/v1/workspaces").json()[0]

        # Owner creates meeting + participant + audio
        meeting = owner_client.post(
            f"/api/v1/workspaces/{owner_ws['id']}/meetings",
            json={"title": "Board Sync", "language": "en"},
            headers=owner_csrf,
        )
        assert meeting.status_code == 201
        meeting_id = meeting.json()["id"]

        audio = owner_client.post(
            f"/api/v1/meetings/{meeting_id}/audio",
            files={"file": ("board.wav", _make_wav_bytes(128), "audio/wav")},
            headers=owner_csrf,
        )
        assert audio.status_code == 201
        asset_id = audio.json()["id"]
        job_id = owner_client.get(f"/api/v1/meetings/{meeting_id}/jobs").json()[0]["id"]

        # Cross-workspace IDOR attempts must ALL return 404
        assert other_client.get(f"/api/v1/workspaces/{owner_ws['id']}").status_code == 404
        assert other_client.get(f"/api/v1/workspaces/{owner_ws['id']}/meetings").status_code == 404
        assert other_client.get(f"/api/v1/meetings/{meeting_id}").status_code == 404
        assert (
            other_client.patch(
                f"/api/v1/meetings/{meeting_id}", json={"title": "Hacked"}, headers=other_csrf
            ).status_code
            == 404
        )
        assert (
            other_client.delete(f"/api/v1/meetings/{meeting_id}", headers=other_csrf).status_code
            == 404
        )
        assert (
            other_client.get(f"/api/v1/meetings/{meeting_id}/audio/{asset_id}").status_code == 404
        )
        assert other_client.get(f"/api/v1/jobs/{job_id}").status_code == 404
        assert (
            other_client.post(f"/api/v1/jobs/{job_id}/cancel", headers=other_csrf).status_code
            == 404
        )

        # Last-owner protection
        owner_id = owner_body["user"]["id"]
        assert (
            owner_client.patch(
                f"/api/v1/workspaces/{owner_ws['id']}/members/{owner_id}",
                json={"role": "editor"},
                headers=owner_csrf,
            ).status_code
            == 409
        )
        assert (
            owner_client.delete(
                f"/api/v1/workspaces/{owner_ws['id']}/members/{owner_id}",
                headers=owner_csrf,
            ).status_code
            == 409
        )

        # Add viewer -> read allowed, mutations forbidden (403)
        add_v = owner_client.post(
            f"/api/v1/workspaces/{owner_ws['id']}/members",
            json={"email": "viewer@example.com", "role": "viewer"},
            headers=owner_csrf,
        )
        assert add_v.status_code == 201
        assert viewer_client.get(f"/api/v1/meetings/{meeting_id}").status_code == 200
        assert (
            viewer_client.get(f"/api/v1/meetings/{meeting_id}/audio/{asset_id}").status_code == 200
        )
        assert (
            viewer_client.post(
                f"/api/v1/workspaces/{owner_ws['id']}/meetings",
                json={"title": "Denied"},
                headers=viewer_csrf,
            ).status_code
            == 403
        )
        assert (
            viewer_client.post(
                f"/api/v1/meetings/{meeting_id}/audio",
                files={"file": ("nope.wav", _make_wav_bytes(64), "audio/wav")},
                headers=viewer_csrf,
            ).status_code
            == 403
        )
        assert (
            viewer_client.get(f"/api/v1/workspaces/{owner_ws['id']}/audit-events").status_code
            == 403
        )

        # Promote to editor -> can update meeting, cannot delete meeting or manage workspace
        viewer_id = viewer_body["user"]["id"]
        assert (
            owner_client.patch(
                f"/api/v1/workspaces/{owner_ws['id']}/members/{viewer_id}",
                json={"role": "editor"},
                headers=owner_csrf,
            ).status_code
            == 200
        )
        assert (
            viewer_client.patch(
                f"/api/v1/meetings/{meeting_id}",
                json={"title": "Board Sync Updated"},
                headers=viewer_csrf,
            ).status_code
            == 200
        )
        assert (
            viewer_client.delete(f"/api/v1/meetings/{meeting_id}", headers=viewer_csrf).status_code
            == 403
        )
        assert (
            viewer_client.delete(
                f"/api/v1/meetings/{meeting_id}/audio/{asset_id}", headers=viewer_csrf
            ).status_code
            == 403
        )
        assert (
            viewer_client.patch(
                f"/api/v1/workspaces/{owner_ws['id']}",
                json={"name": "Nope"},
                headers=viewer_csrf,
            ).status_code
            == 403
        )

        # Owner can read audit events
        audit_resp = owner_client.get(f"/api/v1/workspaces/{owner_ws['id']}/audit-events")
        assert audit_resp.status_code == 200
        assert len(audit_resp.json()) >= 3

        # Database composite FK prevents cross-workspace audio_assets linkage
        assert other_body["user"]["id"] != owner_id
        with session_factory() as db:
            db.add(
                AudioAsset(
                    id=uuid.uuid4(),
                    workspace_id=uuid.UUID(other_ws["id"]),
                    meeting_id=uuid.UUID(meeting_id),  # belongs to owner_ws!
                    kind="original",
                    storage_key=f"bad/{uuid.uuid4()}",
                    original_filename="bad.wav",
                    sha256="0" * 64,
                    mime_type="audio/wav",
                    size_bytes=64,
                )
            )
            with pytest.raises(IntegrityError):
                db.flush()
            db.rollback()


def test_audio_upload_validation_path_safety_and_range_streaming(
    pg_env: dict[str, object],
) -> None:
    app = pg_env["app"]
    storage_dir: Path = pg_env["storage_dir"]  # type: ignore[assignment]
    session_factory: sessionmaker[Session] = pg_env["session_factory"]  # type: ignore[assignment]

    with _new_client(app) as client, _new_client(app) as anon_client:
        _, csrf = _register(client, email="audio@example.com")
        ws = client.get("/api/v1/workspaces").json()[0]
        meeting = client.post(
            f"/api/v1/workspaces/{ws['id']}/meetings",
            json={"title": "Audio Test"},
            headers=csrf,
        ).json()
        meeting_id = meeting["id"]

        # Disguised non-audio rejected
        fake = client.post(
            f"/api/v1/meetings/{meeting_id}/audio",
            files={"file": ("evil.wav", b"not a wav file at all", "audio/wav")},
            headers=csrf,
        )
        assert fake.status_code == 415

        # Oversized (> 65536 test cap) rejected
        too_big = client.post(
            f"/api/v1/meetings/{meeting_id}/audio",
            files={"file": ("huge.wav", _make_wav_bytes(70000), "audio/wav")},
            headers=csrf,
        )
        assert too_big.status_code == 413

        # Valid WAV with traversal filename is sanitized & stored at UUID path
        wav_payload = _make_wav_bytes(512)
        uploaded = client.post(
            f"/api/v1/meetings/{meeting_id}/audio",
            files={"file": ("../../traversal-attempt.wav", wav_payload, "audio/wav")},
            headers=csrf,
        )
        assert uploaded.status_code == 201
        asset = uploaded.json()
        assert asset["original_filename"] == "traversal-attempt.wav"
        assert "storage_key" not in asset
        assert str(storage_dir) not in uploaded.text

        with session_factory() as db:
            row = db.execute(
                select(AudioAsset).where(AudioAsset.id == uuid.UUID(asset["id"]))
            ).scalar_one()
            assert row.storage_key == f"{ws['id']}/{asset['id']}"
            assert (storage_dir / row.storage_key).is_file()

        stream_url = f"/api/v1/meetings/{meeting_id}/audio/{asset['id']}"

        # Unauthenticated streaming blocked
        assert anon_client.get(stream_url).status_code == 401

        # Full response
        full = client.get(stream_url)
        assert full.status_code == 200
        assert full.content == wav_payload
        assert full.headers["accept-ranges"] == "bytes"
        assert full.headers["x-content-type-options"] == "nosniff"
        assert "no-store" in full.headers["cache-control"]

        # Partial range response
        partial = client.get(stream_url, headers={"Range": "bytes=4-19"})
        assert partial.status_code == 206
        assert partial.content == wav_payload[4:20]
        assert partial.headers["content-range"] == f"bytes 4-19/{len(wav_payload)}"

        # Out-of-bounds range returns 416
        oos = client.get(stream_url, headers={"Range": "bytes=999999-"})
        assert oos.status_code == 416
        assert oos.headers["content-range"] == f"bytes */{len(wav_payload)}"

        # Deleting meeting removes stored audio file from disk
        assert client.delete(f"/api/v1/meetings/{meeting_id}", headers=csrf).status_code == 204
        assert not (storage_dir / ws["id"] / asset["id"]).exists()


def test_job_idempotency_leasing_heartbeat_stale_recovery_and_transitions(
    pg_env: dict[str, object],
) -> None:
    client: TestClient = pg_env["client"]  # type: ignore[assignment]
    session_factory: sessionmaker[Session] = pg_env["session_factory"]  # type: ignore[assignment]

    _, csrf = _register(client, email="jobs@example.com")
    ws = client.get("/api/v1/workspaces").json()[0]
    ws_id = uuid.UUID(ws["id"])
    meeting_id = uuid.UUID(
        client.post(
            f"/api/v1/workspaces/{ws['id']}/meetings",
            json={"title": "Queue Test"},
            headers=csrf,
        ).json()["id"]
    )

    # API-level idempotent job creation
    first = client.post(
        f"/api/v1/meetings/{meeting_id}/jobs",
        json={"stage": "normalize", "idempotency_key": "meeting-norm-1"},
        headers=csrf,
    )
    assert first.status_code == 201
    second = client.post(
        f"/api/v1/meetings/{meeting_id}/jobs",
        json={"stage": "normalize", "idempotency_key": "meeting-norm-1"},
        headers=csrf,
    )
    assert second.status_code == 200
    assert second.json()["id"] == first.json()["id"]

    job_id = uuid.UUID(first.json()["id"])

    # Lease acquisition, heartbeat, start, complete, and invalid transition
    with session_factory() as db:
        claimed = acquire_next_job(db, worker_id="worker-a", lease_seconds=60)
        assert claimed is not None and claimed.id == job_id
        assert claimed.status == "leased" and claimed.attempt == 1

        # Second worker gets nothing while job is leased
        assert acquire_next_job(db, worker_id="worker-b", lease_seconds=60) is None

        # Wrong worker cannot heartbeat
        assert heartbeat_job(db, job=claimed, worker_id="worker-b", lease_seconds=60) is False
        assert heartbeat_job(db, job=claimed, worker_id="worker-a", lease_seconds=60) is True

        start_job(db, job=claimed, worker_id="worker-a")
        assert claimed.status == "running"

        # Simulate stale lease expiry -> expired worker cannot complete,
        # and recover_stale_leases re-queues with backoff
        claimed.lease_expires_at = utcnow() - timedelta(seconds=10)
        db.commit()

        with pytest.raises(AppError) as expired_exc:
            complete_job(db, job=claimed, worker_id="worker-a")
        assert expired_exc.value.code == "lease_expired"

    with session_factory() as db:
        recovered = recover_stale_leases(db)
        assert len(recovered) == 1
        assert recovered[0].status == "queued"
        assert recovered[0].error_code == "lease_expired"
        assert recovered[0].lease_owner is None
        # Make immediately runnable again
        recovered[0].available_at = utcnow() - timedelta(seconds=1)
        db.commit()

    # Re-acquire, exhaust attempts with retryable failure -> becomes failed
    with session_factory() as db:
        job2 = acquire_next_job(db, worker_id="worker-b", lease_seconds=60)
        assert job2 is not None and job2.attempt == 2
        fail_job(db, job=job2, error_code="boom", error_detail="transient", retryable=True)
        assert job2.status == "queued"
        job2.available_at = utcnow() - timedelta(seconds=1)
        db.commit()

    with session_factory() as db:
        job3 = acquire_next_job(db, worker_id="worker-b", lease_seconds=60)
        assert job3 is not None and job3.attempt == 3
        job3.lease_expires_at = utcnow() - timedelta(seconds=5)
        db.commit()

    with session_factory() as db:
        exhausted = recover_stale_leases(db)
        assert len(exhausted) == 1
        assert exhausted[0].status == "failed"
        db.commit()

    # Enqueue a separate job, complete it, verify invalid transitions blocked
    with session_factory() as db:
        j_new, created = enqueue_job(
            db,
            workspace_id=ws_id,
            meeting_id=meeting_id,
            stage="transcribe",
            idempotency_key="tx-1",
        )
        assert created is True
        with pytest.raises(InvalidJobTransitionError):
            complete_job(db, job=j_new, worker_id="worker-c")
        db.commit()

    with session_factory() as db:
        claimed_tx = acquire_next_job(db, worker_id="worker-c", stage="transcribe")
        assert claimed_tx is not None
        start_job(db, job=claimed_tx, worker_id="worker-c")
        complete_job(db, job=claimed_tx, worker_id="worker-c", checkpoint={"segments": 12})
        assert claimed_tx.status == "completed"
        assert claimed_tx.checkpoint == {"segments": 12}

        with pytest.raises(InvalidJobTransitionError):
            start_job(db, job=claimed_tx, worker_id="worker-c")
        db.commit()

    # API cannot cancel a completed job (409)
    completed_row = client.get(f"/api/v1/meetings/{meeting_id}/jobs").json()
    completed_id = next(j["id"] for j in completed_row if j["status"] == "completed")
    assert client.post(f"/api/v1/jobs/{completed_id}/cancel", headers=csrf).status_code == 409

    # Verify DB check constraint enforces valid status
    with session_factory() as db:
        db.add(
            ProcessingJob(
                workspace_id=ws_id,
                meeting_id=meeting_id,
                stage="normalize",
                status="bogus_status",
            )
        )
        with pytest.raises(IntegrityError):
            db.flush()
        db.rollback()
