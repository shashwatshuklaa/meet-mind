from __future__ import annotations

import json
import os
import struct
import threading
import time
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import column, create_engine, delete, select, table, text, update
from sqlalchemy.orm import Session, aliased, sessionmaker

from app.api.deps import reset_auth_rate_limiters
from app.core.config import get_settings
from app.core.security import utcnow
from app.db.session import dispose_engine
from app.main import create_app
from app.models.audit import AuditEvent, AuditImmutabilityError
from app.models.intelligence import ReviewRecord
from app.models.job import ProcessingJob
from app.models.meeting import AudioAsset, Meeting
from app.models.transcript import Transcript, TranscriptSegment
from app.models.user import User
from app.models.workspace import Workspace
from app.providers.llm.base import LLMGenerationResult, LLMHealth
from app.schemas.audit import AuditEventResponse
from app.services.audit import (
    MAX_METADATA_BYTES,
    MAX_METADATA_LIST_ITEMS,
    MAX_METADATA_STR_LEN,
    _session_is_clean_for_audit_commit,
    record_audit_event,
    record_security_audit_event,
    resolve_audit_envelope,
    sanitize_audit_metadata,
    sanitize_ip_address,
    sanitize_request_id,
    validate_event_type,
    validate_resource_type,
)
from app.services.jobs import (
    acquire_next_job,
    enqueue_job,
    fail_job,
    recover_stale_leases,
)
from app.services.pipeline import run_next_job
from tests.pg_safety import assert_safe_for_truncate, resolve_pg_test_url


def _pg_url() -> str | None:
    return resolve_pg_test_url(
        required_tables=(
            "workspaces",
            "audit_events",
            "processing_jobs",
            "review_records",
        )
    )


PG_URL = _pg_url()
REQUIRE_PG_TESTS = os.environ.get("REQUIRE_PG_TESTS", "").strip().lower() in {
    "1",
    "true",
    "yes",
}
if PG_URL is None and REQUIRE_PG_TESTS:
    raise RuntimeError(
        "REQUIRE_PG_TESTS is enabled, but a validated disposable PostgreSQL database "
        "is not reachable via TEST_DATABASE_URL (with APP_ENV=test)."
    )


def _make_wav_bytes(sample_count: int = 128) -> bytes:
    data = b"\x00\x00" * sample_count
    riff_size = 36 + len(data)
    return (
        b"RIFF"
        + struct.pack("<I", riff_size)
        + b"WAVEfmt "
        + struct.pack("<IHHIIHH", 16, 1, 1, 16000, 32000, 2, 16)
        + b"data"
        + struct.pack("<I", len(data))
        + data
    )


def _register(
    client: TestClient, *, email: str, display_name: str
) -> tuple[dict[str, object], dict[str, str]]:
    resp = client.post(
        "/api/v1/auth/register",
        json={
            "email": email,
            "password": "StrongPassword!123",
            "display_name": display_name,
        },
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    return body, {"X-CSRF-Token": body["csrf_token"]}


# ---------------------------------------------------------------------------
# Unit tests (no database required)
# ---------------------------------------------------------------------------


def test_audit_metadata_sanitization_redacts_secrets_and_bounds_size() -> None:
    huge_value = "a" * (MAX_METADATA_STR_LEN + 200)
    meta = sanitize_audit_metadata(
        {
            "password": "super-secret-password",
            "session_token": "tok_abc123",
            "api_key": "sk-live-secret",
            "user_email": "alice@example.com",
            "raw_text": "confidential transcript body",
            "display_text": "edited transcript body",
            "storage_key": "ws/asset/secret.wav",
            "note": "private review note",
            "error_detail": "/home/secret/path/file.wav failed",
            "prompt": "system prompt contents",
            "audio_bytes": "RIFF....",
            "deleted_audio_assets": 2,
            "safe_message": "user alice@example.com signed in\r\n",
            "jwt_like": "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjMifQ.signature",
            "auth_value_sample": "Bearer supersecrettokenvalue",
            "non_finite": float("nan"),
            "Bad-Key!": "ignored",
            "long_val": huge_value,
            "items": [f"f{i}" for i in range(MAX_METADATA_LIST_ITEMS + 10)],
            "nested": {"ok": "yes", "password": "nope", "too_deep": {"a": 1}},
        },
        reserved={"actor_type": "user", "outcome": "succeeded", "request_id": "req-123"},
    )
    serialized = json.dumps(meta)
    for forbidden in (
        "super-secret-password",
        "tok_abc123",
        "sk-live-secret",
        "alice@example.com",
        "confidential transcript body",
        "edited transcript body",
        "ws/asset/secret.wav",
        "private review note",
        "/home/secret/path/file.wav",
        "system prompt contents",
        "RIFF....",
        "eyJhbGciOiJIUzI1NiJ9",
        "supersecrettokenvalue",
        "Bad-Key!",
    ):
        assert forbidden not in serialized

    assert meta["actor_type"] == "user"
    assert meta["outcome"] == "succeeded"
    assert meta["request_id"] == "req-123"
    assert meta["deleted_audio_assets"] == 2
    assert meta["safe_message"] == "user [REDACTED] signed in"
    assert meta["jwt_like"] == "[REDACTED]"
    assert meta["auth_value_sample"] == "[REDACTED]"
    assert len(meta["long_val"]) == MAX_METADATA_STR_LEN
    assert len(meta["items"]) == MAX_METADATA_LIST_ITEMS
    assert meta["nested"] == {"ok": "yes"}
    assert meta["redacted_field_count"] >= 11
    assert meta["dropped_field_count"] >= 2
    assert meta["truncated"] is True

    # Caller cannot spoof reserved envelope keys.
    spoofed = sanitize_audit_metadata(
        {"actor_type": "user", "ai_generated": False, "outcome": "succeeded"},
        reserved={"actor_type": "system", "ai_generated": True, "outcome": "failed"},
    )
    assert spoofed["actor_type"] == "system"
    assert spoofed["ai_generated"] is True
    assert spoofed["outcome"] == "failed"

    # Total serialized size is strictly capped while keeping reserved envelope keys.
    oversized = sanitize_audit_metadata(
        {f"field_{i}": "x" * MAX_METADATA_STR_LEN for i in range(40)},
        reserved={"actor_type": "system", "outcome": "succeeded", "request_id": "req-cap"},
    )
    assert len(json.dumps(oversized, separators=(",", ":")).encode("utf-8")) <= MAX_METADATA_BYTES
    assert oversized["actor_type"] == "system"
    assert oversized["outcome"] == "succeeded"
    assert oversized["request_id"] == "req-cap"
    assert oversized["truncated"] is True


def test_audit_validators_and_read_time_sanitization() -> None:
    assert validate_event_type("intelligence.summary_reviewed") == "intelligence.summary_reviewed"
    assert validate_resource_type("processing_job") == "processing_job"
    for bad_event in ("", "UPPER.event", "no_dot", "a..b", "a.b; DROP TABLE audit_events"):
        with pytest.raises(ValueError):
            validate_event_type(bad_event)
    for bad_resource in ("", "BadResource", "meeting-id", "a b"):
        with pytest.raises(ValueError):
            validate_resource_type(bad_resource)

    assert sanitize_request_id("req_123-abc.42") == "req_123-abc.42"
    for bad_rid in ("", "has space", "crlf\r\ninject", "x" * 65, "<script>"):
        assert sanitize_request_id(bad_rid) is None

    assert sanitize_ip_address("127.0.0.1") == "127.0.0.1"
    assert sanitize_ip_address("::1") == "::1"
    for bad_ip in ("", "testclient", "1.2.3.4\r\nX: y", "not-an-ip"):
        assert sanitize_ip_address(bad_ip) is None

    # Defensive read-time sanitization strips secrets even from out-of-band legacy rows.
    legacy = AuditEvent(
        id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        actor_id=None,
        event_type="auth.login_failed",
        resource_type="user",
        resource_id=None,
        ip_address=None,
        metadata_json={"password": "leaked", "reason": "invalid_credentials"},
        created_at=utcnow(),
    )
    assert resolve_audit_envelope(legacy) == ("anonymous", "failed", None)
    resp = AuditEventResponse.from_model(legacy)
    assert resp.actor_type == "anonymous"
    assert resp.outcome == "failed"
    assert resp.metadata_json is not None
    assert "leaked" not in json.dumps(resp.metadata_json)
    assert resp.metadata_json["reason"] == "invalid_credentials"


# ---------------------------------------------------------------------------
# PostgreSQL integration tests (disposable test DB only)
# ---------------------------------------------------------------------------


@pytest.fixture
def pg_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, object]]:
    if PG_URL is None:
        pytest.skip("PostgreSQL disposable test database unavailable via TEST_DATABASE_URL.")

    monkeypatch.setenv("APP_ENV", "test")
    monkeypatch.setenv("DATABASE_URL", PG_URL)
    monkeypatch.setenv("STORAGE_DIR", str(tmp_path / "storage"))
    monkeypatch.setenv("COOKIE_SECURE", "false")
    monkeypatch.setenv("AUTH_RATE_LIMIT_MAX_ATTEMPTS", "200")
    monkeypatch.setenv("UPLOAD_RATE_LIMIT_MAX_ATTEMPTS", "200")
    monkeypatch.setenv("EXTRACT_RATE_LIMIT_MAX_ATTEMPTS", "200")
    get_settings.cache_clear()
    dispose_engine()
    reset_auth_rate_limiters()

    engine = create_engine(PG_URL, pool_pre_ping=True)
    session_factory = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    safe_url = assert_safe_for_truncate(PG_URL)

    def _truncate() -> None:
        assert_safe_for_truncate(safe_url)
        with engine.begin() as conn:
            conn.execute(
                text(
                    "TRUNCATE TABLE search_chunk_segments, transcript_search_chunks, "
                    "transcript_index_states, review_records, evidence_references, "
                    "action_items, decisions, meeting_summaries, extraction_runs, "
                    "speaker_assignments, transcript_segments, transcripts, speakers, "
                    "audit_events, processing_jobs, audio_assets, participants, "
                    "meetings, memberships, workspaces, sessions, users CASCADE"
                )
            )

    _truncate()
    app = create_app()
    yield {
        "app": app,
        "engine": engine,
        "session_factory": session_factory,
        "storage_dir": tmp_path / "storage",
    }
    _truncate()
    engine.dispose()
    dispose_engine()
    get_settings.cache_clear()
    reset_auth_rate_limiters()


class _AuditFakeLLM:
    model_name = "fake-audit-llm"

    def check_health(self) -> LLMHealth:
        return LLMHealth(
            reachable=True,
            model_available=True,
            model_name=self.model_name,
            available_models=[self.model_name],
            detail="ok",
        )

    def generate_chat(self, **kwargs: object) -> LLMGenerationResult:
        return self.generate_structured_json(**kwargs)

    def generate_structured_json(self, **kwargs: object) -> LLMGenerationResult:
        if "PASS 1 FOCUS" in str(kwargs.get("system_prompt", "")):
            payload = {
                "overview": "Alice agreed to ship PostgreSQL 16 next Monday.",
                "discussion_topics": ["PostgreSQL 16 rollout"],
                "key_takeaways": ["Ship PostgreSQL 16 next Monday."],
                "unresolved_questions": [],
                "key_outcomes": ["Release scheduled."],
                "confirmed_decisions": [
                    {
                        "statement": "Ship PostgreSQL 16 next Monday.",
                        "context": "Agreed during release sync.",
                        "evidence_turn_ids": [0],
                        "model_confidence": "high",
                    }
                ],
                "proposed_decisions": [],
            }
        else:
            payload = {
                "action_items": [
                    {
                        "task": "Verify PostgreSQL 16 backups",
                        "owner": "Alice",
                        "deadline": "next Monday",
                        "assignment_status": "assigned",
                        "evidence_turn_ids": [0],
                        "model_confidence": "high",
                    }
                ]
            }
        return LLMGenerationResult(
            content=json.dumps(payload),
            model_name=self.model_name,
            prompt_tokens=10,
            eval_tokens=10,
            done_reason="stop",
            elapsed_seconds=0.05,
            truncated=False,
        )

    def unload_model(self) -> None:
        return None


def test_phase4c_full_lifecycle_audit_coverage_and_privacy(pg_env: dict[str, object]) -> None:
    app = pg_env["app"]
    session_factory: sessionmaker[Session] = pg_env["session_factory"]  # type: ignore[assignment]
    settings = get_settings()

    with TestClient(app) as owner_client, TestClient(app) as other_client:  # type: ignore[arg-type]
        owner_body, owner_csrf = _register(
            owner_client, email="owner4c@example.com", display_name="Owner 4C"
        )
        owner_id = owner_body["user"]["id"]
        owner_ws = owner_client.get("/api/v1/workspaces").json()[0]["id"]

        # Valid X-Request-ID is echoed and persisted in audit_events.
        custom_rid = "req-4c-meeting-create-01"
        mtg_resp = owner_client.post(
            f"/api/v1/workspaces/{owner_ws}/meetings",
            json={"title": "Top Secret Board Plan", "description": "Confidential text"},
            headers={**owner_csrf, "X-Request-ID": custom_rid},
        )
        assert mtg_resp.status_code == 201
        assert mtg_resp.headers["X-Request-ID"] == custom_rid
        meeting_id = mtg_resp.json()["id"]

        # Malformed X-Request-ID is replaced with a safe generated hex ID.
        bad_rid_resp = owner_client.patch(
            f"/api/v1/meetings/{meeting_id}",
            json={"title": "Updated Board Plan"},
            headers={**owner_csrf, "X-Request-ID": "bad rid\r\ninjected"},
        )
        assert bad_rid_resp.status_code == 200
        safe_generated_rid = bad_rid_resp.headers["X-Request-ID"]
        assert sanitize_request_id(safe_generated_rid) == safe_generated_rid
        assert safe_generated_rid != "bad rid\r\ninjected"

        # No-op workspace update emits no extra audit event.
        ws_noop = owner_client.patch(
            f"/api/v1/workspaces/{owner_ws}",
            json={"name": owner_client.get(f"/api/v1/workspaces/{owner_ws}").json()["name"]},
            headers=owner_csrf,
        )
        assert ws_noop.status_code == 200

        # Participant CRUD audited without PII.
        p_add = owner_client.post(
            f"/api/v1/meetings/{meeting_id}/participants",
            json={"display_name": "Alice Secret", "email": "alice.secret@example.com"},
            headers=owner_csrf,
        )
        assert p_add.status_code == 201
        participant_id = p_add.json()["id"]
        assert (
            owner_client.patch(
                f"/api/v1/meetings/{meeting_id}/participants/{participant_id}",
                json={"role_label": "Lead"},
                headers=owner_csrf,
            ).status_code
            == 200
        )
        assert (
            owner_client.delete(
                f"/api/v1/meetings/{meeting_id}/participants/{participant_id}",
                headers=owner_csrf,
            ).status_code
            == 204
        )

        # Create speaker, transcript, segments for edit + speaker + intelligence tests.
        sp_resp = owner_client.post(
            f"/api/v1/meetings/{meeting_id}/speakers",
            json={"label": "Speaker Secret A"},
            headers=owner_csrf,
        )
        assert sp_resp.status_code == 201
        speaker_id = sp_resp.json()["id"]
        assert (
            owner_client.patch(
                f"/api/v1/meetings/{meeting_id}/speakers/{speaker_id}",
                json={"label": "Speaker Secret B"},
                headers=owner_csrf,
            ).status_code
            == 200
        )

        with session_factory() as db:
            tx = Transcript(
                workspace_id=uuid.UUID(owner_ws),
                meeting_id=uuid.UUID(meeting_id),
                version=1,
                source="tinyasr",
                language="en",
                is_active=True,
            )
            db.add(tx)
            db.flush()
            seg0 = TranscriptSegment(
                workspace_id=uuid.UUID(owner_ws),
                transcript_id=tx.id,
                segment_index=0,
                start_ms=0,
                end_ms=4000,
                raw_text="Alice agreed to ship PostgreSQL 16 next Monday and verify backups.",
                display_text="Alice agreed to ship PostgreSQL 16 next Monday and verify backups.",
            )
            seg1 = TranscriptSegment(
                workspace_id=uuid.UUID(owner_ws),
                transcript_id=tx.id,
                segment_index=1,
                start_ms=4000,
                end_ms=8000,
                raw_text="Top secret internal codename Zephyr.",
                display_text="Top secret internal codename Zephyr.",
            )
            db.add_all([seg0, seg1])
            db.commit()
            seg0_id, seg1_id = str(seg0.id), str(seg1.id)

        # No-op segment edit must NOT create transcript.segment_edited.
        assert (
            owner_client.patch(
                f"/api/v1/meetings/{meeting_id}/transcript/segments/{seg1_id}",
                json={"display_text": "Top secret internal codename Zephyr."},
                headers=owner_csrf,
            ).status_code
            == 200
        )
        # Real edit creates transcript.segment_edited WITHOUT leaking raw text.
        assert (
            owner_client.patch(
                f"/api/v1/meetings/{meeting_id}/transcript/segments/{seg1_id}",
                json={"display_text": "Edited confidential codename Omega."},
                headers=owner_csrf,
            ).status_code
            == 200
        )

        # Speaker single + bulk assign + delete.
        assert (
            owner_client.put(
                f"/api/v1/meetings/{meeting_id}/segments/{seg0_id}/speaker",
                json={"speaker_id": speaker_id},
                headers=owner_csrf,
            ).status_code
            == 200
        )
        assert (
            owner_client.put(
                f"/api/v1/meetings/{meeting_id}/speakers/bulk-assign",
                json={"speaker_id": speaker_id, "segment_ids": [seg0_id, seg1_id]},
                headers=owner_csrf,
            ).status_code
            == 200
        )
        assert (
            owner_client.delete(
                f"/api/v1/meetings/{meeting_id}/speakers/{speaker_id}",
                headers=owner_csrf,
            ).status_code
            == 204
        )

        # AI extraction + human edit + review (verify AI vs human attribution & no prose leak).
        assert (
            owner_client.post(
                f"/api/v1/meetings/{meeting_id}/extract",
                headers=owner_csrf,
            ).status_code
            == 201
        )
        ext_res = run_next_job(
            session_factory,
            worker_id="w-audit-4c",
            settings=settings,
            llm_provider=_AuditFakeLLM(),
        )
        assert ext_res is not None and ext_res.status == "completed"

        intel = owner_client.get(f"/api/v1/meetings/{meeting_id}/intelligence").json()
        summary_id = intel["summary"]["id"]
        decision_id = intel["decisions"][0]["id"]
        action_id = intel["action_items"][0]["id"]

        assert (
            owner_client.patch(
                f"/api/v1/meetings/{meeting_id}/intelligence/summary/{summary_id}",
                json={
                    "overview": "Alice and Bob agreed to ship PostgreSQL 16 next Monday morning.",
                    "note": "Private reviewer note Alpha",
                },
                headers=owner_csrf,
            ).status_code
            == 200
        )
        assert (
            owner_client.post(
                f"/api/v1/meetings/{meeting_id}/intelligence/summary/{summary_id}/review",
                json={"action": "approve", "note": "Private approval note Beta"},
                headers=owner_csrf,
            ).status_code
            == 200
        )
        assert (
            owner_client.patch(
                f"/api/v1/meetings/{meeting_id}/decisions/{decision_id}",
                json={
                    "statement": "Ship PostgreSQL 16 next Monday morning.",
                    "note": "Private decision edit note Gamma",
                },
                headers=owner_csrf,
            ).status_code
            == 200
        )
        assert (
            owner_client.post(
                f"/api/v1/meetings/{meeting_id}/decisions/{decision_id}/review",
                json={"action": "reject", "note": "Private decision review note Delta"},
                headers=owner_csrf,
            ).status_code
            == 200
        )
        assert (
            owner_client.patch(
                f"/api/v1/meetings/{meeting_id}/action-items/{action_id}",
                json={
                    "task": "Alice will verify PostgreSQL 16 backups by Monday noon.",
                    "note": "Private action edit note Epsilon",
                },
                headers=owner_csrf,
            ).status_code
            == 200
        )
        assert (
            owner_client.post(
                f"/api/v1/meetings/{meeting_id}/action-items/{action_id}/review",
                json={"action": "reopen", "note": "Private action review note Zeta"},
                headers=owner_csrf,
            ).status_code
            == 200
        )

        # Auth CSRF rotate + failed login (unknown + known user) + logout.
        csrf_resp = owner_client.get("/api/v1/auth/csrf")
        assert csrf_resp.status_code == 200
        new_csrf = {"X-CSRF-Token": csrf_resp.json()["csrf_token"]}
        assert (
            other_client.post(
                "/api/v1/auth/login",
                json={"email": "nobody@example.com", "password": "WrongPassword!1"},
            ).status_code
            == 401
        )
        assert (
            other_client.post(
                "/api/v1/auth/login",
                json={"email": "owner4c@example.com", "password": "WrongPassword!1"},
            ).status_code
            == 401
        )
        # CSRF failure creates security.csrf_failed (global, workspace_id=None).
        assert (
            owner_client.patch(
                f"/api/v1/meetings/{meeting_id}",
                json={"title": "Blocked"},
                headers={"X-CSRF-Token": "wrong-csrf-token"},
            ).status_code
            == 403
        )
        # Logout uses rotated CSRF token.
        assert owner_client.post("/api/v1/auth/logout", headers=new_csrf).status_code == 204
        # Re-login to query owner workspace audit events.
        relogin = owner_client.post(
            "/api/v1/auth/login",
            json={"email": "owner4c@example.com", "password": "StrongPassword!123"},
        )
        assert relogin.status_code == 200

        audit_resp = owner_client.get(
            f"/api/v1/workspaces/{owner_ws}/audit-events",
            params={"limit": 200},
        )
        assert audit_resp.status_code == 200
        events = audit_resp.json()
        event_types = [e["event_type"] for e in events]
        assert int(audit_resp.headers["X-Total-Count"]) == len(events)

        for expected in (
            "auth.register",
            "meeting.created",
            "meeting.updated",
            "participant.added",
            "participant.updated",
            "participant.removed",
            "speaker.created",
            "speaker.updated",
            "speaker.assigned",
            "speaker.bulk_assigned",
            "speaker.deleted",
            "transcript.segment_edited",
            "intelligence.extract_requested",
            "intelligence.extracted",
            "intelligence.summary_edited",
            "intelligence.summary_reviewed",
            "intelligence.decision_edited",
            "intelligence.decision_reviewed",
            "intelligence.action_item_edited",
            "intelligence.action_item_reviewed",
        ):
            assert expected in event_types, expected

        # Verify ReviewRecord count matches intelligence edit/review audit events.
        with session_factory() as db:
            rr_count = len(
                db.execute(
                    select(ReviewRecord).where(ReviewRecord.meeting_id == uuid.UUID(meeting_id))
                )
                .scalars()
                .all()
            )
            intel_audit_count = sum(
                1
                for e in events
                if e["event_type"].startswith("intelligence.")
                and (e["event_type"].endswith("_edited") or e["event_type"].endswith("_reviewed"))
            )
            assert rr_count == 6
            assert intel_audit_count == 6

        # No-op workspace update & segment edit produced no spurious events.
        assert "workspace.updated" not in event_types
        assert event_types.count("transcript.segment_edited") == 1

        # Verify AI extraction event is attributed to system + ai_generated=True,
        # while human review/edit events are attributed to owner user.
        ext_event = next(e for e in events if e["event_type"] == "intelligence.extracted")
        assert ext_event["actor_id"] is None
        assert ext_event["actor_type"] == "system"
        assert ext_event["metadata_json"]["ai_generated"] is True

        summary_rev = next(e for e in events if e["event_type"] == "intelligence.summary_reviewed")
        assert summary_rev["actor_id"] == owner_id
        assert summary_rev["actor_type"] == "user"
        assert summary_rev["metadata_json"]["has_note"] is True
        assert "ai_generated" not in summary_rev["metadata_json"]

        # Verify custom X-Request-ID persisted on meeting.created.
        mtg_created = next(e for e in events if e["event_type"] == "meeting.created")
        assert mtg_created["request_id"] == custom_rid

        # Global auth/csrf events must NEVER appear in workspace-scoped audit API.
        assert "auth.login_failed" not in event_types
        assert "auth.csrf_rotated" not in event_types
        assert "auth.logout" not in event_types
        assert "security.csrf_failed" not in event_types

        # Verify global events exist in DB with correct actor_type & outcome.
        with session_factory() as db:
            global_events = (
                db.execute(select(AuditEvent).where(AuditEvent.workspace_id.is_(None)))
                .scalars()
                .all()
            )
            global_types = {e.event_type for e in global_events}
            assert {
                "auth.login_failed",
                "auth.login_succeeded",
                "auth.csrf_rotated",
                "auth.logout",
                "security.csrf_failed",
            }.issubset(global_types)
            failed_logins = [e for e in global_events if e.event_type == "auth.login_failed"]
            assert {resolve_audit_envelope(e)[:2] for e in failed_logins} == {
                ("anonymous", "failed"),
                ("user", "failed"),
            }

        # Zero sensitive content, PII, passwords, tokens, or notes leaked anywhere.
        all_serialized = json.dumps(events)
        for secret in (
            "StrongPassword!123",
            "WrongPassword!1",
            "Top Secret Board Plan",
            "Confidential text",
            "alice.secret@example.com",
            "Alice Secret",
            "Speaker Secret A",
            "Speaker Secret B",
            "Zephyr",
            "Omega",
            "Private reviewer note Alpha",
            "Private approval note Beta",
            "Private decision edit note Gamma",
            "Private decision review note Delta",
            "Private action edit note Epsilon",
            "Private action review note Zeta",
            "wrong-csrf-token",
            "bad rid",
        ):
            assert secret not in all_serialized


def test_phase4c_job_failure_retry_cancel_and_lease_recovery_audit(
    pg_env: dict[str, object],
) -> None:
    app = pg_env["app"]
    session_factory: sessionmaker[Session] = pg_env["session_factory"]  # type: ignore[assignment]

    with TestClient(app) as client:  # type: ignore[arg-type]
        _body, csrf = _register(client, email="jobs4c@example.com", display_name="Jobs 4C")
        ws_id = client.get("/api/v1/workspaces").json()[0]["id"]
        mtg_id = client.post(
            f"/api/v1/workspaces/{ws_id}/meetings",
            json={"title": "Jobs Audit"},
            headers=csrf,
        ).json()["id"]

        # Create job -> immediate cancel -> retry -> fail_job (retryable & terminal) -> stale lease.
        with session_factory() as db:
            job, created = enqueue_job(
                db,
                workspace_id=uuid.UUID(ws_id),
                meeting_id=uuid.UUID(mtg_id),
                stage="extract",
                max_attempts=2,
            )
            assert created
            db.commit()
            job_id = str(job.id)

        cancel_resp = client.post(f"/api/v1/jobs/{job_id}/cancel", headers=csrf)
        assert cancel_resp.status_code == 200
        assert cancel_resp.json()["status"] == "cancelled"

        retry_resp = client.post(f"/api/v1/jobs/{job_id}/retry", headers=csrf)
        assert retry_resp.status_code == 200

        with session_factory() as db:
            claimed = acquire_next_job(db, worker_id="w-1", lease_seconds=60)
            assert claimed is not None
            fail_job(
                db,
                job=claimed,
                error_code="provider_timeout",
                error_detail="/secret/host/path Ollama timed out with raw payload",
                retryable=True,
            )
            db.commit()

        with session_factory() as db:
            jb = db.execute(
                select(ProcessingJob).where(ProcessingJob.id == uuid.UUID(job_id))
            ).scalar_one()
            jb.available_at = utcnow() - timedelta(seconds=5)
            db.commit()

        with session_factory() as db:
            claimed2 = acquire_next_job(db, worker_id="w-2", lease_seconds=1)
            assert claimed2 is not None
            claimed2.lease_expires_at = utcnow() - timedelta(seconds=10)
            db.commit()

        with session_factory() as db:
            recovered = recover_stale_leases(db)
            assert len(recovered) == 1
            db.commit()

        events = client.get(
            f"/api/v1/workspaces/{ws_id}/audit-events", params={"limit": 100}
        ).json()
        by_type = {e["event_type"]: e for e in events}
        assert by_type["job.cancelled"]["metadata_json"]["cancel_mode"] == "immediate"
        assert by_type["job.retried"]["metadata_json"]["manual_retry_count"] == 1
        assert by_type["job.retry_scheduled"]["actor_type"] == "system"
        assert by_type["job.retry_scheduled"]["outcome"] == "failed"
        assert by_type["job.lease_recovered"]["actor_type"] == "system"
        assert by_type["job.lease_recovered"]["outcome"] == "failed"
        assert "/secret/host/path" not in json.dumps(events)


def test_phase4c_security_denial_isolation_and_flood_bound(pg_env: dict[str, object]) -> None:
    app = pg_env["app"]
    with (
        TestClient(app) as owner_client,  # type: ignore[arg-type]
        TestClient(app) as viewer_client,  # type: ignore[arg-type]
        TestClient(app) as outsider_client,  # type: ignore[arg-type]
    ):
        _register(owner_client, email="iso_owner@example.com", display_name="Iso Owner")
        _register(viewer_client, email="iso_viewer@example.com", display_name="Iso Viewer")
        _register(outsider_client, email="iso_out@example.com", display_name="Iso Outsider")
        ws_id = owner_client.get("/api/v1/workspaces").json()[0]["id"]
        assert (
            owner_client.post(
                f"/api/v1/workspaces/{ws_id}/members",
                json={"email": "iso_viewer@example.com", "role": "viewer"},
                headers={"X-CSRF-Token": owner_client.cookies["meetmind_csrf"]},
            ).status_code
            == 201
        )

        # Outsider gets 404 and cannot read or pollute owner's audit log.
        assert outsider_client.get(f"/api/v1/workspaces/{ws_id}/audit-events").status_code == 404

        # Viewer triggers 15 unauthorized requests -> all 403, audit log capped at 10 events.
        for _ in range(15):
            assert viewer_client.get(f"/api/v1/workspaces/{ws_id}/audit-events").status_code == 403

        resp = owner_client.get(
            f"/api/v1/workspaces/{ws_id}/audit-events",
            params={"event_type": "security.access_denied", "outcome": "denied"},
        )
        assert resp.status_code == 200
        denied = resp.json()
        assert len(denied) == 10
        assert int(resp.headers["X-Total-Count"]) == 10
        assert all(e["actor_type"] == "user" for e in denied)


def test_phase4c_immutability_and_transaction_rollback(pg_env: dict[str, object]) -> None:
    app = pg_env["app"]
    session_factory: sessionmaker[Session] = pg_env["session_factory"]  # type: ignore[assignment]

    with TestClient(app) as client:  # type: ignore[arg-type]
        _register(client, email="imm@example.com", display_name="Imm")
        ws_id = client.get("/api/v1/workspaces").json()[0]["id"]
        mtg_id = client.post(
            f"/api/v1/workspaces/{ws_id}/meetings",
            json={"title": "Rollback Test"},
            headers={"X-CSRF-Token": client.cookies["meetmind_csrf"]},
        ).json()["id"]

        # 1. ORM update, ORM delete, Core update(), Core delete() all raise AuditImmutabilityError.
        with session_factory() as db:
            ev = db.execute(
                select(AuditEvent).where(AuditEvent.workspace_id == uuid.UUID(ws_id)).limit(1)
            ).scalar_one()
            ev_id = ev.id
            ev.event_type = "tampered.event"
            with pytest.raises(AuditImmutabilityError):
                db.flush()
            db.rollback()

        with session_factory() as db:
            ev = db.execute(select(AuditEvent).where(AuditEvent.id == ev_id)).scalar_one()
            db.delete(ev)
            with pytest.raises(AuditImmutabilityError):
                db.flush()
            db.rollback()

        with session_factory() as db:
            with pytest.raises(AuditImmutabilityError):
                db.execute(
                    update(AuditEvent)
                    .where(AuditEvent.id == ev_id)
                    .values(event_type="tampered.bulk")
                )
            db.rollback()

        with session_factory() as db:
            with pytest.raises(AuditImmutabilityError):
                db.execute(delete(AuditEvent).where(AuditEvent.id == ev_id))
            db.rollback()

        # Verify original event remains completely unchanged.
        with session_factory() as db:
            preserved = db.execute(select(AuditEvent).where(AuditEvent.id == ev_id)).scalar_one()
            assert preserved.event_type != "tampered.event"
            assert preserved.event_type != "tampered.bulk"

        # 2. Direct transaction rollback leaves NO ghost audit row.
        with session_factory() as db:
            record_audit_event(
                db,
                event_type="meeting.updated",
                resource_type="meeting",
                workspace_id=uuid.UUID(ws_id),
                resource_id=uuid.UUID(mtg_id),
            )
            db.flush()
            db.rollback()

        with session_factory() as db:
            ghost = db.execute(
                select(AuditEvent).where(
                    AuditEvent.workspace_id == uuid.UUID(ws_id),
                    AuditEvent.event_type == "meeting.updated",
                )
            ).scalar_one_or_none()
            assert ghost is None

        # 3. Failed upload_audio DB commit leaves NO audio.uploaded audit row and no AudioAsset.
        real_commit = Session.commit

        def _boom_commit(self: Session) -> None:
            if any(isinstance(obj, AudioAsset) for obj in self.identity_map.values()):
                raise RuntimeError("simulated pre-commit failure")
            real_commit(self)

        with (
            patch.object(Session, "commit", _boom_commit),
            pytest.raises(RuntimeError, match="simulated pre-commit failure"),
        ):
            client.post(
                f"/api/v1/meetings/{mtg_id}/audio",
                files={"file": ("clip.wav", _make_wav_bytes(), "audio/wav")},
                headers={"X-CSRF-Token": client.cookies["meetmind_csrf"]},
            )

        with session_factory() as db:
            assert (
                db.execute(
                    select(AuditEvent).where(
                        AuditEvent.workspace_id == uuid.UUID(ws_id),
                        AuditEvent.event_type == "audio.uploaded",
                    )
                ).scalar_one_or_none()
                is None
            )
            assert (
                db.execute(
                    select(AudioAsset).where(AudioAsset.workspace_id == uuid.UUID(ws_id))
                ).scalar_one_or_none()
                is None
            )


def test_phase4c_pagination_stable_ordering_and_filters(pg_env: dict[str, object]) -> None:
    app = pg_env["app"]
    session_factory: sessionmaker[Session] = pg_env["session_factory"]  # type: ignore[assignment]

    with TestClient(app) as client:  # type: ignore[arg-type]
        owner_body, _csrf = _register(client, email="page4c@example.com", display_name="Page 4C")
        owner_id = uuid.UUID(owner_body["user"]["id"])
        ws_id = uuid.UUID(client.get("/api/v1/workspaces").json()[0]["id"])
        target_res = uuid.uuid4()
        same_ts = datetime(2027, 1, 2, 12, 0, 0, tzinfo=UTC)

        with session_factory() as db:
            for i in range(4):
                record_audit_event(
                    db,
                    event_type="meeting.updated",
                    resource_type="meeting",
                    workspace_id=ws_id,
                    actor_id=owner_id,
                    actor_type="user",
                    outcome="succeeded",
                    request_id=f"req-page-{i}",
                    resource_id=target_res if i < 2 else uuid.uuid4(),
                )
            # Legacy row with null metadata_json.
            db.add(
                AuditEvent(
                    id=uuid.uuid4(),
                    workspace_id=ws_id,
                    actor_id=None,
                    event_type="audio.normalized",
                    resource_type="audio_asset",
                    resource_id=uuid.uuid4(),
                    metadata_json=None,
                    created_at=same_ts,
                )
            )
            # Tie-timestamp rows to verify stable (created_at DESC, id DESC) ordering.
            tie_rows = [
                AuditEvent(
                    id=uuid.UUID(f"00000000-0000-0000-0000-00000000000{j}"),
                    workspace_id=ws_id,
                    actor_id=owner_id,
                    event_type="speaker.assigned",
                    resource_type="transcript_segment",
                    resource_id=uuid.uuid4(),
                    metadata_json={"actor_type": "user", "outcome": "succeeded"},
                    created_at=same_ts,
                )
                for j in (1, 2, 3)
            ]
            db.add_all(tie_rows)
            db.commit()

        # Verify tie-breaker order strictly descends by id.
        tie_resp = client.get(
            f"/api/v1/workspaces/{ws_id}/audit-events",
            params={"event_type": "speaker.assigned"},
        )
        assert tie_resp.status_code == 200
        assert [r["id"] for r in tie_resp.json()] == [
            "00000000-0000-0000-0000-000000000003",
            "00000000-0000-0000-0000-000000000002",
            "00000000-0000-0000-0000-000000000001",
        ]

        # Pagination covers every row without overlap or gap.
        p1 = client.get(
            f"/api/v1/workspaces/{ws_id}/audit-events",
            params={"limit": 3, "offset": 0},
        )
        p2 = client.get(
            f"/api/v1/workspaces/{ws_id}/audit-events",
            params={"limit": 3, "offset": 3},
        )
        p3 = client.get(
            f"/api/v1/workspaces/{ws_id}/audit-events",
            params={"limit": 3, "offset": 6},
        )
        total = int(p1.headers["X-Total-Count"])
        assert total == 9  # auth.register + 4 meeting.updated + 1 legacy + 3 tie rows
        ids = [r["id"] for r in p1.json() + p2.json() + p3.json()]
        assert len(ids) == len(set(ids)) == total

        # Filters: resource_id, request_id, actor_type (including legacy null metadata), date range.
        assert (
            len(
                client.get(
                    f"/api/v1/workspaces/{ws_id}/audit-events",
                    params={"resource_id": str(target_res)},
                ).json()
            )
            == 2
        )
        assert (
            len(
                client.get(
                    f"/api/v1/workspaces/{ws_id}/audit-events",
                    params={"request_id": "req-page-2"},
                ).json()
            )
            == 1
        )
        sys_rows = client.get(
            f"/api/v1/workspaces/{ws_id}/audit-events",
            params={"actor_type": "system"},
        ).json()
        assert len(sys_rows) == 1
        assert sys_rows[0]["event_type"] == "audio.normalized"
        assert sys_rows[0]["actor_type"] == "system"

        # Naive date bounds treated safely as UTC.
        date_rows = client.get(
            f"/api/v1/workspaces/{ws_id}/audit-events",
            params={
                "date_from": "2027-01-02T12:00:00",
                "date_to": "2027-01-02T12:00:00Z",
            },
        )
        assert date_rows.status_code == 200
        assert len(date_rows.json()) == 4

        # Invalid filter formats & reversed date range rejected with 422.
        assert (
            client.get(
                f"/api/v1/workspaces/{ws_id}/audit-events",
                params={"date_from": "2027-01-03T00:00:00Z", "date_to": "2027-01-02T00:00:00Z"},
            ).status_code
            == 422
        )
        assert (
            client.get(
                f"/api/v1/workspaces/{ws_id}/audit-events",
                params={"event_type": "INVALID!"},
            ).status_code
            == 422
        )
        assert (
            client.get(
                f"/api/v1/workspaces/{ws_id}/audit-events",
                params={"request_id": "bad id!"},
            ).status_code
            == 422
        )


def test_aud_4c_01_bulk_and_engine_immutability(pg_env: dict[str, object]) -> None:
    engine = pg_env["engine"]
    session_factory: sessionmaker[Session] = pg_env["session_factory"]  # type: ignore[assignment]

    with session_factory() as db:
        ev = record_audit_event(
            db,
            event_type="auth.login_failed",
            resource_type="user",
            actor_type="anonymous",
            outcome="failed",
        )
        db.commit()
        ev_id = ev.id

    with session_factory() as db:
        with pytest.raises(AuditImmutabilityError):
            db.bulk_update_mappings(AuditEvent, [{"id": ev_id, "event_type": "tampered.bulk"}])
        db.rollback()

    with session_factory() as db:
        ev = db.execute(select(AuditEvent).where(AuditEvent.id == ev_id)).scalar_one()
        ev.event_type = "tampered.save_obj"
        with pytest.raises(AuditImmutabilityError):
            db.bulk_save_objects([ev], update_changed_only=True)
        db.rollback()

    with pytest.raises(AuditImmutabilityError), engine.begin() as conn:  # type: ignore[attr-defined]
        conn.execute(
            update(AuditEvent).where(AuditEvent.id == ev_id).values(event_type="tampered.conn")
        )

    with pytest.raises(AuditImmutabilityError), engine.begin() as conn:  # type: ignore[attr-defined]
        conn.execute(delete(AuditEvent).where(AuditEvent.id == ev_id))

    with session_factory() as db:
        preserved = db.execute(select(AuditEvent).where(AuditEvent.id == ev_id)).scalar_one()
        assert preserved.event_type == "auth.login_failed"


def test_aud_4c_02_concurrent_403_no_pool_deadlock_and_dirty_session_isolation(
    pg_env: dict[str, object],
) -> None:
    app = pg_env["app"]
    session_factory: sessionmaker[Session] = pg_env["session_factory"]  # type: ignore[assignment]

    with (
        TestClient(app) as owner_client,  # type: ignore[arg-type]
        TestClient(app) as viewer_client,  # type: ignore[arg-type]
    ):
        _owner_body, owner_csrf = _register(
            owner_client, email="pool_owner@example.com", display_name="Pool Owner"
        )
        _register(viewer_client, email="pool_viewer@example.com", display_name="Pool Viewer")
        ws_id = owner_client.get("/api/v1/workspaces").json()[0]["id"]
        assert (
            owner_client.post(
                f"/api/v1/workspaces/{ws_id}/members",
                json={"email": "pool_viewer@example.com", "role": "viewer"},
                headers=owner_csrf,
            ).status_code
            == 201
        )
        viewer_cookies = dict(viewer_client.cookies)

        # Reproduce 5 simultaneous 403 requests saturating pool_size=3 + max_overflow=2.
        barrier = threading.Barrier(5)
        statuses: list[int] = []
        errors: list[Exception] = []
        lock = threading.Lock()

        def _hit_403(idx: int) -> None:
            try:
                with TestClient(app, cookies=viewer_cookies) as c:  # type: ignore[arg-type]
                    barrier.wait(timeout=5)
                    resp = c.get(
                        f"/api/v1/workspaces/{ws_id}/audit-events",
                        headers={"X-Request-ID": f"req-pool-{idx}"},
                    )
                with lock:
                    statuses.append(resp.status_code)
            except Exception as exc:
                with lock:
                    errors.append(exc)

        start = time.monotonic()
        threads = [threading.Thread(target=_hit_403, args=(i,)) for i in range(5)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=15)
        elapsed = time.monotonic() - start

        assert not errors, errors
        assert statuses == [403] * 5
        assert elapsed < 5.0, f"Expected no pool timeout stall, took {elapsed:.2f}s"

        denied_resp = owner_client.get(
            f"/api/v1/workspaces/{ws_id}/audit-events",
            params={"event_type": "security.access_denied", "outcome": "denied"},
        )
        assert denied_resp.status_code == 200
        denied_rids = {row["request_id"] for row in denied_resp.json()}
        assert denied_rids == {f"req-pool-{i}" for i in range(5)}

        # Dirty-session safety: uncommitted flushed Meeting must NOT be committed
        # when record_security_audit_event persists a denial event.
        owner_user_id = uuid.UUID(_owner_body["user"]["id"])  # type: ignore[index]
        with session_factory() as db:
            pending_mtg = Meeting(
                workspace_id=uuid.UUID(ws_id),
                title="Must Roll Back",
                language="en",
                status="draft",
                created_by=owner_user_id,
            )
            db.add(pending_mtg)
            db.flush()
            pending_mtg_id = pending_mtg.id

            record_security_audit_event(
                db,
                event_type="security.access_denied",
                resource_type="workspace",
                rate_limit_key=f"dirty-test:{ws_id}",
                workspace_id=uuid.UUID(ws_id),
                actor_id=owner_user_id,
                actor_type="user",
                outcome="denied",
                resource_id=uuid.UUID(ws_id),
                metadata={"reason": "dirty_session_probe"},
            )
            db.rollback()

        with session_factory() as db:
            assert (
                db.execute(select(Meeting).where(Meeting.id == pending_mtg_id)).scalar_one_or_none()
                is None
            )
            dirty_audit = [
                ev
                for ev in db.execute(
                    select(AuditEvent).where(
                        AuditEvent.workspace_id == uuid.UUID(ws_id),
                        AuditEvent.event_type == "security.access_denied",
                    )
                )
                .scalars()
                .all()
                if (ev.metadata_json or {}).get("reason") == "dirty_session_probe"
            ]
            assert len(dirty_audit) == 1

        # Audit persistence error must NEVER turn a 403 into a 500.
        with patch("app.services.audit.record_audit_event", side_effect=RuntimeError("boom")):
            still_403 = viewer_client.get(f"/api/v1/workspaces/{ws_id}/audit-events")
        assert still_403.status_code == 403


def test_aud_4c_03_04_05_sanitizer_hardening_huge_ints_and_legacy_ip() -> None:
    # AUD-4C-03: sensitive variants, Basic auth, URL creds/query secrets, C1/ZWSP/bidi controls.
    sanitized = sanitize_audit_metadata(
        {
            "notes": "private_plural_note",
            "my_note": "private_prefixed_note",
            "review_notes": "private_review_notes",
            "transcript_snippet": "private_snippet",
            "meeting_title": "private_title",
            "speaker_label": "private_speaker",
            "client_pass": "secret_pass_val",
            "db_password": "secret_db_password",
            "api_keys": "sk-plural-secret",
            "basic_auth": "Basic YWRtaW46cGFzcw==",
            "http_detail": "Basic YWRtaW46cGFzcw==",
            "url_with_creds": "https://user:pass@evil.example/cb?token=abc123&api_key=xyz&secret=s1",
            "bidi_chars": "ok\u202eREV\u200bZWSP\x85NEL\ufeffBOM",
            "has_note": "smuggled note string",
            "has_email": "smuggled@example.com",
            "actor_type": "spoof",
            "outcome": "spoof",
            "request_id": "spoof",
            "ai_generated": False,
            # Safe operational metadata must NOT be over-redacted.
            "deleted_audio_assets": 3,
            "changed_fields": ["display_text", "overview"],
            "has_participant": True,
            "has_role_label": False,
        },
        reserved={
            "actor_type": "system",
            "outcome": "failed",
            "request_id": "real-req-1",
            "ai_generated": True,
        },
    )
    serialized = json.dumps(sanitized)
    for forbidden in (
        "private_plural_note",
        "private_prefixed_note",
        "private_review_notes",
        "private_snippet",
        "private_title",
        "private_speaker",
        "secret_pass_val",
        "secret_db_password",
        "sk-plural-secret",
        "YWRtaW46cGFzcw==",
        "user:pass",
        "abc123",
        "xyz",
        "s1",
        "\u202e",
        "\u200b",
        "\x85",
        "\ufeff",
        "smuggled note string",
        "smuggled@example.com",
    ):
        assert forbidden not in serialized, forbidden

    assert "basic_auth" not in sanitized
    assert sanitized["http_detail"] == "[REDACTED]"
    assert sanitized["url_with_creds"] == (
        "https://[REDACTED]@evil.example/cb?token=[REDACTED]&api_key=[REDACTED]&secret=[REDACTED]"
    )
    assert sanitized["bidi_chars"] == "okREVZWSPNELBOM"
    assert sanitized["deleted_audio_assets"] == 3
    assert sanitized["changed_fields"] == ["display_text", "overview"]
    assert sanitized["has_participant"] is True
    assert sanitized["has_role_label"] is False
    assert sanitized["actor_type"] == "system"
    assert sanitized["outcome"] == "failed"
    assert sanitized["request_id"] == "real-req-1"
    assert sanitized["ai_generated"] is True

    # Safe boolean indicators stay intact when values are strictly bool.
    bool_ok = sanitize_audit_metadata({"has_note": True, "has_email": False})
    assert bool_ok["has_note"] is True
    assert bool_ok["has_email"] is False

    # AUD-4C-04: oversized Python integers are dropped cleanly without ValueError.
    int_meta = sanitize_audit_metadata(
        {
            "huge_pos": 10**5000,
            "huge_neg": -(10**5000),
            "over_i64": 2**63,
            "under_i64": -(2**63) - 1,
            "max_i64": 2**63 - 1,
            "min_i64": -(2**63),
            "zero": 0,
        }
    )
    assert "huge_pos" not in int_meta
    assert "huge_neg" not in int_meta
    assert "over_i64" not in int_meta
    assert "under_i64" not in int_meta
    assert int_meta["max_i64"] == 2**63 - 1
    assert int_meta["min_i64"] == -(2**63)
    assert int_meta["zero"] == 0
    assert int_meta["dropped_field_count"] == 4

    # AUD-4C-05: legacy read-time ip_address sanitization rejects malformed/CRLF inputs.
    for bad_ip in ("spoofed\r\nX-Evil: 1", "1.2.3.4\r\nInjected", "not-an-ip", "\u202e127.0.0.1"):
        row = AuditEvent(
            id=uuid.uuid4(),
            workspace_id=uuid.uuid4(),
            actor_id=None,
            event_type="meeting.created",
            resource_type="meeting",
            resource_id=None,
            ip_address=bad_ip,
            metadata_json={"notes": "old"},
            created_at=utcnow(),
        )
        out = AuditEventResponse.from_model(row)
        assert out.ip_address is None, bad_ip
        assert "old" not in json.dumps(out.metadata_json)

    for good_ip in ("127.0.0.1", "::1"):
        row = AuditEvent(
            id=uuid.uuid4(),
            workspace_id=uuid.uuid4(),
            actor_id=None,
            event_type="meeting.created",
            resource_type="meeting",
            resource_id=None,
            ip_address=good_ip,
            metadata_json=None,
            created_at=utcnow(),
        )
        assert AuditEventResponse.from_model(row).ip_address == good_ip


def test_r4c_01_dirty_tracking_bypasses_savepoints_and_connection_isolation(
    pg_env: dict[str, object],
) -> None:
    session_factory: sessionmaker[Session] = pg_env["session_factory"]  # type: ignore[assignment]

    with session_factory() as db:
        u = User(email="r4c01@example.com", password_hash="h", display_name="R4C01")
        db.add(u)
        db.flush()
        ws = Workspace(name="R4C01 WS", slug=f"r4c01-{uuid.uuid4().hex[:6]}", created_by=u.id)
        db.add(ws)
        db.flush()
        mtg = Meeting(
            workspace_id=ws.id, title="ORIG", language="en", status="draft", created_by=u.id
        )
        db.add(mtg)
        db.commit()
        u_id, ws_id, mtg_id = u.id, ws.id, mtg.id

    def _assert_uncommitted_write_rolls_back(
        label: str,
        mutate: object,
    ) -> None:
        reason = f"r4c01_{label}"
        with session_factory() as db:
            mutate(db)  # type: ignore[operator]
            assert _session_is_clean_for_audit_commit(db) is False, label
            record_security_audit_event(
                db,
                event_type="security.access_denied",
                resource_type="workspace",
                rate_limit_key=f"r4c01:{label}:{uuid.uuid4()}",
                workspace_id=ws_id,
                actor_id=u_id,
                actor_type="user",
                outcome="denied",
                resource_id=ws_id,
                metadata={"reason": reason},
            )
            db.rollback()

        with session_factory() as db:
            assert db.execute(select(Meeting.title).where(Meeting.id == mtg_id)).scalar_one() == (
                "ORIG"
            ), label
            matches = [
                ev
                for ev in db.execute(
                    select(AuditEvent).where(
                        AuditEvent.workspace_id == ws_id,
                        AuditEvent.event_type == "security.access_denied",
                    )
                )
                .scalars()
                .all()
                if (ev.metadata_json or {}).get("reason") == reason
            ]
            assert len(matches) == 1, label

    # Three independently reproduced bypasses + exec_driver_sql + data-modifying CTE.
    _assert_uncommitted_write_rolls_back(
        "bulk_update_mappings",
        lambda db: db.bulk_update_mappings(Meeting, [{"id": mtg_id, "title": "BULK_DIRTY"}]),
    )
    _assert_uncommitted_write_rolls_back(
        "conn_execute_text_update",
        lambda db: db.connection().execute(
            text("UPDATE meetings SET title = 'CONN_DIRTY' WHERE id = :id"), {"id": mtg_id}
        ),
    )
    _assert_uncommitted_write_rolls_back(
        "do_block",
        lambda db: db.execute(
            text(
                f"DO $$ BEGIN UPDATE meetings SET title = 'DO_DIRTY' WHERE id = '{mtg_id}'; END $$;"
            )
        ),
    )
    _assert_uncommitted_write_rolls_back(
        "exec_driver_sql",
        lambda db: db.connection().exec_driver_sql(
            f"UPDATE meetings SET title = 'DRIVER_DIRTY' WHERE id = '{mtg_id}'"
        ),
    )
    _assert_uncommitted_write_rolls_back(
        "data_modifying_cte",
        lambda db: db.execute(
            text(
                f"WITH u AS (UPDATE meetings SET title = 'CTE_DIRTY' WHERE id = '{mtg_id}' "
                "RETURNING id) SELECT id FROM u"
            )
        ),
    )

    # SELECT ... FOR UPDATE and opaque TextClause function calls stay conservatively dirty.
    with session_factory() as db:
        db.execute(select(Meeting).where(Meeting.id == mtg_id).with_for_update())
        assert _session_is_clean_for_audit_commit(db) is False
        db.rollback()

    with session_factory() as db:
        db.execute(text("SELECT lower('abc')"))
        assert _session_is_clean_for_audit_commit(db) is False
        db.rollback()

    # Savepoints must never reset dirty state; rollback/commit resets for next transaction.
    with session_factory() as db:
        db.connection().execute(
            text("UPDATE meetings SET title = 'SP_PRE_DIRTY' WHERE id = :id"), {"id": mtg_id}
        )
        with db.begin_nested():
            db.execute(select(1))
            assert _session_is_clean_for_audit_commit(db) is False
        assert _session_is_clean_for_audit_commit(db) is False
        db.rollback()
        db.execute(select(1))
        assert _session_is_clean_for_audit_commit(db) is True
        db.rollback()

    with session_factory() as db:
        with db.begin_nested():
            db.bulk_update_mappings(Meeting, [{"id": mtg_id, "title": "SP_BULK"}])
            assert _session_is_clean_for_audit_commit(db) is False
        assert _session_is_clean_for_audit_commit(db) is False
        db.rollback()

    # Transaction completion via commit resets state for connection reuse.
    with session_factory() as db:
        db.execute(update(Meeting).where(Meeting.id == mtg_id).values(title="COMMITTED_OK"))
        assert _session_is_clean_for_audit_commit(db) is False
        db.commit()
        db.execute(select(1))
        assert _session_is_clean_for_audit_commit(db) is True
        db.rollback()

    # Cross-connection isolation: dirty Session A must not taint unrelated clean Session B.
    with session_factory() as db_a, session_factory() as db_b:
        db_a.bulk_update_mappings(Meeting, [{"id": mtg_id, "title": "A_DIRTY"}])
        db_b.execute(select(1))
        assert _session_is_clean_for_audit_commit(db_a) is False
        assert _session_is_clean_for_audit_commit(db_b) is True
        db_a.rollback()
        db_b.rollback()

    # Single-connection pool clean read-only session persists denial without deadlock.
    assert PG_URL is not None
    tiny_engine = create_engine(PG_URL, pool_size=1, max_overflow=0, pool_timeout=1)
    try:
        tiny_factory = sessionmaker(bind=tiny_engine, autoflush=False, autocommit=False)
        with tiny_factory() as db:
            db.execute(select(1))
            assert _session_is_clean_for_audit_commit(db) is True
            record_security_audit_event(
                db,
                event_type="security.access_denied",
                resource_type="workspace",
                rate_limit_key=f"r4c01:tiny:{uuid.uuid4()}",
                workspace_id=ws_id,
                actor_id=u_id,
                actor_type="user",
                outcome="denied",
                resource_id=ws_id,
                metadata={"reason": "tiny_pool_reuse"},
            )
    finally:
        tiny_engine.dispose()


def test_r4c_02_aliased_and_wrapped_audit_event_immutability(
    pg_env: dict[str, object],
) -> None:
    session_factory: sessionmaker[Session] = pg_env["session_factory"]  # type: ignore[assignment]

    with session_factory() as db:
        ev = record_audit_event(
            db,
            event_type="auth.login_failed",
            resource_type="user",
            actor_type="anonymous",
            outcome="failed",
        )
        db.commit()
        ev_id = ev.id

    a1 = aliased(AuditEvent)
    a2 = aliased(a1)
    raw_tbl = table("audit_events", column("id"), column("event_type"))
    for label, stmt in [
        ("update_aliased", update(a1).where(a1.id == ev_id).values(event_type="x.alias")),
        ("delete_aliased", delete(a1).where(a1.id == ev_id)),
        ("update_nested_aliased", update(a2).where(a2.id == ev_id).values(event_type="x.nested")),
        (
            "update_table_clause",
            update(raw_tbl).where(raw_tbl.c.id == ev_id).values(event_type="x.tc"),
        ),
        ("delete_table_clause", delete(raw_tbl).where(raw_tbl.c.id == ev_id)),
    ]:
        with session_factory() as db:
            with pytest.raises(AuditImmutabilityError, match="append-only"):
                db.execute(stmt)
            db.rollback()
            assert label  # keep label in scope for clarity

    # Confirm non-audit table updates referencing audit_events are unaffected.
    with session_factory() as db:
        u = User(email="r4c02@example.com", password_hash="h", display_name="R4C02")
        db.add(u)
        db.flush()
        ws = Workspace(name="R4C02 WS", slug=f"r4c02-{uuid.uuid4().hex[:6]}", created_by=u.id)
        db.add(ws)
        db.flush()
        mtg = Meeting(
            workspace_id=ws.id, title="BEFORE", language="en", status="draft", created_by=u.id
        )
        db.add(mtg)
        db.commit()
        db.execute(update(Meeting).where(Meeting.id == mtg.id).values(title="AFTER"))
        db.commit()
        assert db.execute(select(Meeting.title).where(Meeting.id == mtg.id)).scalar_one() == "AFTER"

    with session_factory() as db:
        preserved = db.execute(select(AuditEvent).where(AuditEvent.id == ev_id)).scalar_one()
        assert preserved.event_type == "auth.login_failed"
