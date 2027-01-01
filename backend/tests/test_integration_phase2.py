from __future__ import annotations

import array
import math
import os
import uuid
import wave
from collections.abc import Generator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from app.api.deps import reset_auth_rate_limiters
from app.core.config import get_settings
from app.core.security import utcnow
from app.db.session import dispose_engine
from app.main import create_app
from app.models.job import ProcessingJob
from app.models.meeting import AudioAsset
from app.models.transcript import Transcript
from app.providers.transcription import ChunkTranscriptionOutput, TranscriptionError, WordTimestamp
from app.services.audio_processing import AudioChunkPlan
from app.services.pipeline import run_next_job


def _make_wav_bytes(
    *,
    channels: int = 1,
    sample_rate: int = 16000,
    duration_s: float = 2.0,
    left_freq: float = 440.0,
    right_freq: float | None = None,
    amplitude: float = 0.08,
) -> bytes:
    import io

    n_frames = int(sample_rate * duration_s)
    amp = int(32767 * amplitude)
    samples = array.array("h")
    for i in range(n_frames):
        t = i / sample_rate
        samples.append(int(amp * math.sin(2.0 * math.pi * left_freq * t)))
        if channels == 2:
            rf = right_freq if right_freq is not None else left_freq
            samples.append(int(amp * math.sin(2.0 * math.pi * rf * t)))

    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(samples.tobytes())
    return buf.getvalue()


def _pg_url() -> str | None:
    url = os.environ.get("TEST_DATABASE_URL") or os.environ.get("DATABASE_URL")
    if not url or not url.startswith("postgresql+psycopg://"):
        return None
    engine = create_engine(url, connect_args={"connect_timeout": 2})
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
            has_transcripts = bool(
                conn.execute(
                    text(
                        "SELECT EXISTS ("
                        "SELECT 1 FROM information_schema.tables "
                        "WHERE table_schema = 'public' AND table_name = 'transcripts'"
                        ")"
                    )
                ).scalar()
            )
            if not has_transcripts:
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
        "REQUIRE_PG_TESTS is enabled, but PostgreSQL with the migrated Phase 2 schema "
        "is not reachable via TEST_DATABASE_URL/DATABASE_URL."
    )

pytestmark = pytest.mark.skipif(
    PG_URL is None,
    reason="PostgreSQL with Phase 2 schema is not reachable via TEST_DATABASE_URL/DATABASE_URL.",
)


class FakeTranscriptionProvider:
    """Deterministic local fake returning offset-adjusted word timestamps."""

    def __init__(self, *, fail_once: bool = False) -> None:
        self.calls = 0
        self.fail_once = fail_once

    def transcribe_chunk(
        self,
        *,
        wav_path: Path,
        chunk: AudioChunkPlan,
        language: str,
        context_title: str | None = None,
        context_description: str | None = None,
    ) -> ChunkTranscriptionOutput:
        self.calls += 1
        if self.fail_once and self.calls == 1:
            raise TranscriptionError(
                code="transient_worker_blip",
                message="Simulated temporary transcription failure.",
                retryable=True,
            )
        is_ch1 = "normalized_ch1" in wav_path.name
        words = (
            [
                WordTimestamp("Sounds", chunk.offset_ms + 300, chunk.offset_ms + 650),
                WordTimestamp("great.", chunk.offset_ms + 680, chunk.offset_ms + 980),
            ]
            if is_ch1
            else [
                WordTimestamp("Welcome", chunk.offset_ms + 100, chunk.offset_ms + 450),
                WordTimestamp("everyone.", chunk.offset_ms + 480, chunk.offset_ms + 850),
            ]
        )
        return ChunkTranscriptionOutput(
            chunk_index=chunk.chunk_index,
            offset_ms=chunk.offset_ms,
            duration_ms=chunk.duration_ms,
            language=language,
            model_version="fake-tinyasr-v10",
            words=words,
            elapsed_seconds=0.05,
            peak_rss_mib=64.0,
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

    reset_auth_rate_limiters()
    dispose_engine()
    get_settings.cache_clear()

    engine = create_engine(PG_URL)
    session_factory = sessionmaker(bind=engine, autoflush=False, autocommit=False)

    def truncate_all() -> None:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "TRUNCATE TABLE speaker_assignments, transcript_segments, transcripts, "
                    "speakers, audit_events, processing_jobs, audio_assets, participants, "
                    "meetings, memberships, workspaces, sessions, users CASCADE"
                )
            )

    truncate_all()
    app = create_app()
    with TestClient(app) as client:
        yield {
            "client": client,
            "app": app,
            "engine": engine,
            "session_factory": session_factory,
            "storage_dir": storage_dir,
        }

    truncate_all()
    engine.dispose()
    dispose_engine()
    get_settings.cache_clear()
    reset_auth_rate_limiters()


def _register(client: TestClient, email: str) -> tuple[dict[str, object], dict[str, str]]:
    resp = client.post(
        "/api/v1/auth/register",
        json={
            "email": email,
            "password": "strong-password-phase2",
            "display_name": email.split("@")[0].title(),
        },
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    return body, {"X-CSRF-Token": body["csrf_token"]}


def test_end_to_end_stereo_pipeline_idempotency_retry_and_speakers(
    pg_env: dict[str, object],
) -> None:
    app = pg_env["app"]
    session_factory: sessionmaker[Session] = pg_env["session_factory"]  # type: ignore[assignment]
    storage_dir: Path = pg_env["storage_dir"]  # type: ignore[assignment]
    settings = get_settings()

    with TestClient(app) as owner, TestClient(app) as other:  # type: ignore[arg-type]
        _, owner_csrf = _register(owner, "p2owner@example.com")
        _, other_csrf = _register(other, "p2other@example.com")
        ws = owner.get("/api/v1/workspaces").json()[0]

        meeting_id = owner.post(
            f"/api/v1/workspaces/{ws['id']}/meetings",
            json={"title": "Stereo Kickoff", "language": "en"},
            headers=owner_csrf,
        ).json()["id"]

        # Corrupt WAV rejected at upload time by ffprobe
        bad_upload = owner.post(
            f"/api/v1/meetings/{meeting_id}/audio",
            files={"file": ("broken.wav", b"RIFF\x24\x00\x00\x00WAVEcorruptdata", "audio/wav")},
            headers=owner_csrf,
        )
        assert bad_upload.status_code == 422

        # Upload independent dual-speaker stereo WAV
        dual_wav = _make_wav_bytes(channels=2, left_freq=300.0, right_freq=1031.0, duration_s=2.0)
        up = owner.post(
            f"/api/v1/meetings/{meeting_id}/audio",
            files={"file": ("stereo.wav", dual_wav, "audio/wav")},
            headers=owner_csrf,
        )
        assert up.status_code == 201
        orig_asset_id = up.json()["id"]
        assert up.json()["channels"] == 2

        # Execute normalize job via sequential worker
        norm_res = run_next_job(session_factory, worker_id="w1", settings=settings)
        assert norm_res is not None
        assert norm_res.stage == "normalize" and norm_res.status == "completed"
        assert norm_res.detail["stereo_mode"] == "split_channels"

        with session_factory() as db:
            derived = (
                db.execute(
                    select(AudioAsset).where(AudioAsset.source_asset_id == uuid.UUID(orig_asset_id))
                )
                .scalars()
                .all()
            )
            assert sorted(a.kind for a in derived) == ["normalized_ch0", "normalized_ch1"]

        # First transcribe attempt fails transiently -> queued for retry
        flaky_provider = FakeTranscriptionProvider(fail_once=True)
        tx_fail = run_next_job(
            session_factory,
            worker_id="w1",
            settings=settings,
            transcription_provider=flaky_provider,
        )
        assert tx_fail is not None and tx_fail.status == "queued"

        # Fast-forward backoff and retry -> completes with split stereo & overlap flags!
        with session_factory() as db:
            tx_job = db.execute(
                select(ProcessingJob).where(ProcessingJob.id == tx_fail.job_id)
            ).scalar_one()
            tx_job.available_at = utcnow()
            db.commit()

        good_provider = FakeTranscriptionProvider(fail_once=False)
        tx_ok = run_next_job(
            session_factory,
            worker_id="w1",
            settings=settings,
            transcription_provider=good_provider,
        )
        assert tx_ok is not None and tx_ok.stage == "transcribe" and tx_ok.status == "completed"

        # Verify transcript, speakers, and overlap flags via API
        tx_resp = owner.get(f"/api/v1/meetings/{meeting_id}/transcript")
        assert tx_resp.status_code == 200
        tx_data = tx_resp.json()
        assert tx_data["version"] == 1
        assert tx_data["source"] == "tinyasr"
        assert len(tx_data["segments"]) == 2
        assert all(seg["is_overlap"] is True for seg in tx_data["segments"])
        assert {seg["speaker"]["label"] for seg in tx_data["segments"]} == {
            "Speaker Left",
            "Speaker Right",
        }

        # Idempotent retry of transcribe job does NOT duplicate transcript row!
        # Also confirm Phase 3B.3 auto-enqueued an embed job on transcript completion.
        with session_factory() as db:
            embed_jobs = (
                db.execute(
                    select(ProcessingJob).where(
                        ProcessingJob.meeting_id == uuid.UUID(meeting_id),
                        ProcessingJob.stage == "embed",
                    )
                )
                .scalars()
                .all()
            )
            assert len(embed_jobs) == 1
            tx_job = db.execute(
                select(ProcessingJob).where(ProcessingJob.id == tx_ok.job_id)
            ).scalar_one()
            tx_job.status = "queued"
            # Schedule before the auto-enqueued embed job so run_next_job executes tx_job.
            tx_job.available_at = tx_job.created_at
            db.commit()

        tx_rerun = run_next_job(
            session_factory,
            worker_id="w2",
            settings=settings,
            transcription_provider=good_provider,
        )
        assert tx_rerun is not None and tx_rerun.status == "completed"
        with session_factory() as db:
            tx_count = len(
                db.execute(select(Transcript).where(Transcript.meeting_id == uuid.UUID(meeting_id)))
                .scalars()
                .all()
            )
            assert tx_count == 1

        # Manual speaker creation, assignment, unassign, rename & duplicate protection
        tx_data = owner.get(f"/api/v1/meetings/{meeting_id}/transcript").json()
        sp = owner.post(
            f"/api/v1/meetings/{meeting_id}/speakers",
            json={"label": "Maya"},
            headers=owner_csrf,
        )
        assert sp.status_code == 201
        maya_id = sp.json()["id"]

        dup_sp = owner.post(
            f"/api/v1/meetings/{meeting_id}/speakers",
            json={"label": "Maya"},
            headers=owner_csrf,
        )
        assert dup_sp.status_code == 409

        seg0_id = tx_data["segments"][0]["id"]
        seg1_id = tx_data["segments"][1]["id"]
        assign = owner.put(
            f"/api/v1/meetings/{meeting_id}/segments/{seg0_id}/speaker",
            json={"speaker_id": maya_id},
            headers=owner_csrf,
        )
        assert assign.status_code == 200
        assert assign.json()["label"] == "Maya"
        assert assign.json()["source"] == "manual"

        # Bulk assign
        bulk = owner.put(
            f"/api/v1/meetings/{meeting_id}/speakers/bulk-assign",
            json={"segment_ids": [seg0_id, seg1_id], "speaker_id": maya_id},
            headers=owner_csrf,
        )
        assert bulk.status_code == 200 and bulk.json()["updated_count"] == 2

        # Segment text edit preserves immutable raw_text
        edited = owner.patch(
            f"/api/v1/meetings/{meeting_id}/transcript/segments/{seg0_id}",
            json={"display_text": "Welcome, everyone!"},
            headers=owner_csrf,
        )
        assert edited.status_code == 200
        assert edited.json()["display_text"] == "Welcome, everyone!"
        assert edited.json()["raw_text"] != edited.json()["display_text"]

        # Unassign & delete speaker
        unassign = owner.put(
            f"/api/v1/meetings/{meeting_id}/segments/{seg0_id}/speaker",
            json={"speaker_id": None},
            headers=owner_csrf,
        )
        assert unassign.status_code == 200 and unassign.json()["speaker_id"] is None
        assert (
            owner.delete(
                f"/api/v1/meetings/{meeting_id}/speakers/{maya_id}", headers=owner_csrf
            ).status_code
            == 204
        )

        # Workspace isolation: foreign user gets 404 on every transcript & speaker endpoint
        assert other.get(f"/api/v1/meetings/{meeting_id}/transcript").status_code == 404
        assert (
            other.post(f"/api/v1/meetings/{meeting_id}/transcribe", headers=other_csrf).status_code
            == 404
        )
        assert other.get(f"/api/v1/meetings/{meeting_id}/speakers").status_code == 404
        assert (
            other.post(
                f"/api/v1/meetings/{meeting_id}/speakers",
                json={"label": "Intruder"},
                headers=other_csrf,
            ).status_code
            == 404
        )
        assert (
            other.patch(
                f"/api/v1/meetings/{meeting_id}/transcript/segments/{seg0_id}",
                json={"display_text": "Hacked"},
                headers=other_csrf,
            ).status_code
            == 404
        )
        assert (
            other.put(
                f"/api/v1/meetings/{meeting_id}/segments/{seg0_id}/speaker",
                json={"speaker_id": None},
                headers=other_csrf,
            ).status_code
            == 404
        )

        # Source audio file still exists untouched until meeting delete
        assert any(storage_dir.rglob("*"))
        assert owner.delete(f"/api/v1/meetings/{meeting_id}", headers=owner_csrf).status_code == 204
