# MeetMind — Phase 4B.2 Upload & Processing Resource Protection

- **Date:** 2027-01-01
- **Baseline:** [phase-4a-security-privacy-audit.md](phase-4a-security-privacy-audit.md) (Phase 4B.1 protections preserved intact)
- **Findings Closed:** **MM-SEC-03** (Medium), **MM-SEC-05** (Medium), **MM-SEC-11** (Low)
- **Scope:** Backend resource protection + regression tests only (zero database schema migrations, zero Redis/external infrastructure, zero new dependencies, zero frontend changes, zero commits/pushes)

---

## 1. Summary of Findings & Root Causes

| ID | Severity | Root Cause | Files Modified | Status |
|---|---|---|---|---|
| **MM-SEC-03** | Medium | Only `/auth/login` and `/auth/register` were rate-limited; `SlidingWindowRateLimiter` only pruned above 4,096 keys without hard eviction; manual `retry_job` incremented `max_attempts = attempt + 1` with no upper bound. | `backend/app/core/rate_limit.py`, `backend/app/core/config.py`, `backend/app/api/deps.py`, `backend/app/api/routes/{auth,audio,transcripts,intelligence,search,jobs}.py`, `backend/app/services/jobs.py`, `.env.example` | **Closed** |
| **MM-SEC-05** | Medium | `upload_audio` summed `AudioAsset.size_bytes` without locking the `workspaces` row (TOCTOU race across concurrent uploads); `_execute_normalize_stage` wrote derived PCM WAVs without checking `workspace.storage_quota_bytes`. | `backend/app/api/routes/audio.py`, `backend/app/services/pipeline.py` | **Closed** |
| **MM-SEC-11** | Low | `LocalAudioStorage.save_stream` created workspace directories and wrote the entire upload (up to 200 MB) to `.uploading` on disk before checking the filename extension or 64-byte magic signature. | `backend/app/services/storage.py` | **Closed** |

---

## 2. Implementation Details

### MM-SEC-03 — Bounded Rate Limiting & Manual Retry Cap
- **Bounded sliding-window limiter (`backend/app/core/rate_limit.py`):**
  - Added `max_keys: int = 4096` parameter and input validation (`max_attempts >= 1`, `window_seconds >= 1`, `max_keys >= 1`).
  - Prunes expired buckets opportunistically past `max_keys // 2` and before inserting when full; if still at `max_keys` after pruning, evicts the least-recently-active bucket so in-memory state stays strictly bounded under key-flooding.
  - Added read-only `bucket_count` property for test verification.
- **Workspace/user-aware endpoint rate limits (`backend/app/core/config.py`, `backend/app/api/deps.py`, `.env.example`):**
  - Default limits (configurable via env):
    - `POST /meetings/{meeting_id}/audio`: `20 / 60s` (`upload:ws:{workspace_id}:u:{user_id}`)
    - `POST /meetings/{meeting_id}/transcribe`: `10 / 60s` (`transcribe:ws:{workspace_id}:u:{user_id}`)
    - `POST /meetings/{meeting_id}/extract`: `10 / 60s` (`extract:ws:{workspace_id}:u:{user_id}`)
    - `POST /workspaces/{workspace_id}/search`: `60 / 60s` (`search:ws:{workspace_id}:u:{user_id}`)
    - `POST /jobs/{job_id}/retry`: `10 / 60s` (`job_retry:ws:{workspace_id}:u:{user_id}`)
    - Auth routes preserved unchanged (`10 / 60s`, now sharing `enforce_rate_limit`).
  - All limiters return HTTP `429` with `code="rate_limit_exceeded"` and a positive `Retry-After` header.
  - `get_client_ip` continues reading `request.client.host` directly — spoofable `X-Forwarded-For` / `X-Real-IP` headers are never trusted.
- **Manual retry cap (`backend/app/services/jobs.py`, `backend/app/api/routes/jobs.py`):**
  - Added `JOB_MAX_MANUAL_RETRIES` setting (default `5`).
  - `retry_job(..., max_manual_attempts=...)` rejects retries with HTTP `409` (`retry_limit_exceeded`) once `job.attempt >= max_manual_attempts`, and caps incremented `max_attempts` at `max_manual_attempts`.
- **Single-process limitation:** Rate-limit state is in-memory per Python process (resets on restart and is not shared across multiple workers or replicas). Multi-process or hosted deployments must move rate-limit counters to a shared store (and configure trusted proxy IP handling at the reverse proxy layer).

### MM-SEC-05 — Concurrency-Safe Workspace Quota & Derived-WAV Enforcement
- **Upload path (`backend/app/api/routes/audio.py`):**
  1. Quick non-locking pre-check rejects already-full workspaces fast (`413 workspace_quota_exceeded`), then calls `db.rollback()` so **no DB transaction or row lock stays open** during upload streaming or `ffprobe`.
  2. Streams upload to UUID storage path (bounded by `min(audio_max_upload_bytes, remaining_quota)`) and runs `ffprobe` inspection outside DB tx; deletes temp/saved file on any failure.
  3. Enters short commit transaction, locks the workspace row via `SELECT ... FROM workspaces WHERE id = :ws FOR UPDATE`, re-checks `SUM(AudioAsset.size_bytes) + stored.size_bytes <= locked_ws.storage_quota_bytes`, and either commits `AudioAsset` + `normalize` job + audit event atomically or rolls back, deletes the uploaded file from disk, and returns `413 workspace_quota_exceeded`.
- **Normalization path (`backend/app/services/pipeline.py`):**
  1. Phase A reads `workspace.storage_quota_bytes` and commits `running` status (zero lock held during FFmpeg).
  2. Phase B runs FFmpeg in isolated `temporary_audio_workdir()`, computes total `derived_total_bytes`, rejects immediately if `derived_total_bytes > ws_quota_bytes`, and caps each `save_stream` call at `ws_quota_bytes` (no longer `max(audio_max_upload_bytes, file_size)`).
  3. Phase C locks the workspace row with `SELECT ... FROM workspaces WHERE id = :ws FOR UPDATE`, sums existing assets **excluding** any derived rows being replaced by an idempotent re-run (`old_ids`), verifies `kept_bytes + derived_total_bytes <= locked_ws.storage_quota_bytes`, and if exceeded calls `fail_job(..., error_code="workspace_quota_exceeded", retryable=False)`, sets `meeting.status = "failed"`, commits, and deletes all newly saved derived files from disk while leaving the original asset intact.

### MM-SEC-11 — Early Upload Extension & Magic-Byte Validation
- Extracted `validate_audio_extension(...)` and updated `LocalAudioStorage.save_stream(...)` in `backend/app/services/storage.py`:
  1. Sanitizes display filename and validates extension against `allowed_extensions` **before reading the stream or touching disk**.
  2. Reads only the initial header buffer (up to 64 bytes; accumulates safely across tiny chunked reads) in memory, enforcing `max_bytes` and rejecting empty uploads (`400 empty_audio_upload`) before creating any directory or file.
  3. Runs `validate_audio_extension_and_magic` on the initial header bytes **before** calling `_ensure_dir(...)` or opening `.uploading` (`O_WRONLY | O_CREAT | O_EXCL`, `0o600`). Disguised non-audio files and truncated headers fail with `415` after reading at most one initial chunk and writing **zero bytes to disk**.
  4. Streams the remainder in 64 KiB chunks with SHA-256 hashing and bounded memory, moves atomically via `os.replace`, applies `0o600`, and deletes `temp_path` (`unlink(missing_ok=True)`) on every exception path.

---

## 3. Regression Tests Added

- **`backend/tests/test_storage_unit.py`:**
  - Updated `test_storage_rejects_disguised_non_audio_and_cleans_up` to assert zero directory/file creation on early rejection.
  - Added `test_storage_rejects_bad_extension_and_magic_before_reading_full_stream` (proves disallowed extensions perform `0` stream reads and disguised files perform only `1` initial read with zero disk writes).
  - Added `test_storage_handles_truncated_headers_and_midstream_cleanup` (2-byte chunked truncated WAV header rejected with zero disk writes; mid-stream `OSError` cleans up `.uploading` temp file).
- **`backend/tests/test_security_phase4b2.py`** (new):
  - `test_rate_limiter_bounds_keys_and_prunes_expired_entries` (key-flooding capped at `max_keys`, expired entries pruned, `Retry-After >= 1`).
  - `test_expensive_endpoint_rate_limits_isolation_and_retry_cap` (enforces `429` on `upload`, `transcribe`, `extract`, `search`; proves spoofed `X-Forwarded-For` does not bypass; proves separate user/workspace isolation; proves `retry_job` caps at `409 retry_limit_exceeded`).
  - `test_concurrent_uploads_respect_workspace_quota_and_cleanup` (`ThreadPoolExecutor(max_workers=4)` racing against a `1.5×` quota: strictly `1` × `201`, `3` × `413`, DB `SUM(size_bytes) <= quota`, `1` file on disk).
  - `test_derived_wav_normalization_enforces_quota_and_cleans_up` (dual-speaker stereo WAV fits original quota + 1 KB headroom; normalization fails cleanly with `workspace_quota_exceeded`, `meeting.status="failed"`, zero derived DB rows, zero orphaned derived files, original asset preserved).

---

## 4. Verification Results

- **Ruff format check:** `91 files already formatted`
- **Ruff lint check:** `All checks passed!`
- **Alembic parity check:** `No new upgrade operations detected.`
- **Focused Phase 4B.2 + storage suite (`REQUIRE_PG_TESTS=1 uv run pytest tests/test_security_phase4b2.py tests/test_storage_unit.py -v -ra`):**
  - **`20 passed in 2.20s`**
- **Full backend suite (`REQUIRE_PG_TESTS=1 uv run pytest -m "not ollama" -ra`):**
  - **`153 passed, 2 skipped, 4 deselected, 1 warning in 10.24s`**
  - *(2 skipped = native TinyASR smoke tests requiring external `.so`/model paths; 1 pre-existing benign teardown `SAWarning` in `test_integration_phase3b3_indexing.py:204`.)*
- **Real Ollama smoke tests:** Not rerun (no LLM/embedding provider code modified).
- **Frontend suite:** Not rerun (no frontend files modified).

*(Phase 4B.1 tests in `test_intelligence_unit.py` and `test_integration_phase3a.py` all continued passing inside the full 153-test suite.)*

---

## 5. Independent Audit Follow-Up Remediation (2027-01-01)

Following the independent read-only Phase 4B source audit, all confirmed findings touching resource protection, retry concurrency, test-DB safety, rate limiting, and cleanup were closed (see [phase-4b1-ai-security-remediation.md](phase-4b1-ai-security-remediation.md) for AUD-4B-05, 07, and 10):

| ID | Issue | Fix & Files |
|---|---|---|
| **AUD-4B-01** | `retry_job()` validated an unlocked ORM object, could overwrite an active `leased`/`running` job (because `ALLOWED_JOB_TRANSITIONS` permits `leased`/`running -> queued` for automatic worker retries), and conflated total `attempt` with manual retries. | `backend/app/models/job.py`, `backend/app/schemas/job.py`, `backend/alembic/versions/20270102_0006_job_manual_retry_count.py`, `backend/app/services/jobs.py`, `backend/app/api/routes/jobs.py`: added non-negative `manual_retry_count` column + reversible migration `20270102_0006` (revises `20270101_0005`, check constraint `ck_processing_jobs_manual_retry_nonneg`); `retry_job()` now locks with `SELECT ... FOR UPDATE` (`populate_existing=True`), enforces `MANUAL_RETRYABLE_STATUSES = frozenset({"failed", "cancelled"})` (rejecting `leased`, `running`, `queued`, `completed` with `409`), and caps `manual_retry_count` against `settings.job_max_manual_retries` independently of automatic `attempt`. |
| **AUD-4B-02** | `POST /meetings/{meeting_id}/jobs` (`create_meeting_job`) bypassed stage-specific rate limits and could enqueue unsupported stages. | `backend/app/api/routes/jobs.py`: rejects unsupported stages (e.g., `verify` → `400 unsupported_job_stage`) and enforces shared workspace/user rate limiters matched by stage (`normalize` → upload, `transcribe` → transcribe, `extract` → extract, `embed` → extract limiter under `embed:ws:...:u:...`). |
| **AUD-4B-03** | Integration test fixtures ran `TRUNCATE ... CASCADE` without fail-closed disposable-DB guards and could fall back to `DATABASE_URL`. | Added `backend/tests/pg_safety.py` (`validate_test_database_url`, `assert_safe_for_truncate`, `resolve_pg_test_url`, `UnsafeTestDatabaseError`, `APPROVED_DISPOSABLE_DB_NAMES = {"meetmind_ci"}`): requires `APP_ENV=test`, explicit `TEST_DATABASE_URL` with `postgresql+psycopg://` scheme (no `DATABASE_URL` fallback), and DB name ending in `_test` or equal to `meetmind_ci`. Applied across all 7 PG integration test files (`test_integration_phase{1,2,3a,3b2_schema,3b3_indexing,3b4_search}.py`, `test_security_phase4b2.py`) and updated `.github/workflows/ci.yml` to pass `APP_ENV: "test"`. |
| **AUD-4B-04** | Evicting the least-recently-active bucket allowed key-flooding to reset active users' limits; all auth endpoints shared one `"auth"` bucket. | `backend/app/core/rate_limit.py`: removes active-bucket eviction; prunes expired buckets first and fails closed with `_earliest_retry_after_locked(now)` for unseen keys when at `max_keys`. `backend/app/api/deps.py`, `backend/app/api/routes/auth.py`: split auth limiters into isolated scopes `auth_login_ip`, `auth_login_email`, and `auth_register`. |
| **AUD-4B-06** | Unexpected `ffprobe` errors in `upload_audio` and Phase C normalization DB failures in `pipeline.py` could leave orphaned files on disk, and a single delete error could abort cleanup of remaining files. | `backend/app/api/routes/audio.py`: catches unexpected `Exception` around `inspect_audio_file`, deletes the saved file safely, logs only `type(exc).__name__`, and returns `500 audio_probe_error`. `backend/app/services/pipeline.py`: added `_safe_delete_keys` (guards each delete individually, logs `type(exc).__name__`) and wrapped Phase C in `try/except Exception` to clean up all `saved_derived` keys and record best-effort failure state. |
| **AUD-4B-08** | Minor cleanup: header read-size expression in `storage.py` and raw exception logging on audio deletion warnings. | `backend/app/services/storage.py`: simplified `read_size = min(_CHUNK_SIZE, 64 - len(initial_buffer))`. `audio.py` / `pipeline.py`: log `type(exc).__name__` instead of raw exception strings. |
| **AUD-4B-09** | Test coverage gaps: threaded `TestClient` lifespan race, `job_retry` `429`, cross-user isolation, `/jobs` bypass, retry concurrency, derived-WAV replacement/Phase C cleanup, unexpected `ffprobe` cleanup, `Settings` bounds. | Rewrote `backend/tests/test_security_phase4b2.py` with comprehensive unit and PG integration coverage (`test_pg_safety_guard_fails_closed`, `test_rate_limiter_preserves_active_buckets_and_fails_closed`, `test_auth_rate_limiter_scopes_are_isolated`, `test_settings_rejects_invalid_rate_limit_and_retry_bounds`, `test_aud_4b_05_compound_literal_and_asr_obfuscated_summary`, `test_safe_delete_keys_continues_after_individual_failure`, `test_expensive_endpoint_rate_limits_isolation_and_job_bypass`, `test_retry_concurrency_manual_retry_count_and_active_lease_safety` incl. `queued`/`leased`/`running`/`completed` rejection & worker-lease race, `test_concurrent_uploads_respect_workspace_quota_and_cleanup`, `test_derived_wav_quota_replacement_and_phase_c_cleanup`, `test_upload_unexpected_ffprobe_error_cleans_up_file`, `test_action_item_owner_edit_updates_clears_and_isolates_participant_id`). |

### Migration Details
- **Revision:** `20270102_0006` (`backend/alembic/versions/20270102_0006_job_manual_retry_count.py`), revises `20270101_0005`.
- **Upgrade:** adds `processing_jobs.manual_retry_count` (`INTEGER NOT NULL DEFAULT 0`) and `CHECK (manual_retry_count >= 0)` (`ck_processing_jobs_manual_retry_nonneg`).
- **Downgrade:** drops `ck_processing_jobs_manual_retry_nonneg` and `manual_retry_count`.
- **Verified on disposable `meetmind_test` (`APP_ENV=test`):** `upgrade head -> downgrade -1 -> upgrade head -> check` (`No new upgrade operations detected.`).

### Post-Audit Verification Results
- **Ruff format & lint:** `93 files already formatted`, `All checks passed!`
- **Full backend suite (`REQUIRE_PG_TESTS=1 APP_ENV=test uv run pytest -m "not ollama" -ra`):** `167 passed, 2 skipped, 4 deselected, 1 warning in 11.95s`
  - *(2 skipped = native TinyASR smoke tests requiring external `.so`/model paths; 1 pre-existing benign teardown `SAWarning` in `tests/test_integration_phase3b3_indexing.py:185`.)*
- **Real local Ollama smoke test (`tests/test_intelligence_unit.py -m ollama -ra`):** `1 passed, 12 deselected in 11.03s` (`ollama ps` empty afterward).
- **Dev DB cleanliness check:** `meetmind` untouched (`users=0`, `workspaces=0`); disposable `meetmind_test` dropped automatically.
- **Frontend suite:** Not rerun (no frontend files modified).

*(Note: Section 4 above reflects the pre-audit Phase 4B.2 run prior to the AUD-4B fixes; the post-audit run above supersedes it.)*

---

## 6. Independent Audit Defect Closure — DEF-2, DEF-3 & Test Hardening (2027-01-02)

Remaining upload, worker lease-ownership, and test-assertion defects identified during the independent Phase 4B audit were closed (see [phase-4b1-ai-security-remediation.md](phase-4b1-ai-security-remediation.md) for DEF-1 and DEF-4):

| ID | Severity | Issue | Fix & Files |
|---|---|---|---|
| **DEF-2** | Medium | `upload_audio` called `db.refresh(asset)` inside the same `try/except Exception` block that deleted the uploaded file on any error, risking deletion of a file referenced by a committed `AudioAsset`. | `backend/app/api/routes/audio.py`: snapshots `AudioAssetResponse.model_validate(asset)` before `db.commit()` (all fields including `created_at` are already populated by `db.flush()`), tracks `committed = False`/`True`, deletes the stored file only when `not committed`, and handles post-commit `db.refresh(asset)` failure safely by logging only `type(exc).__name__` and returning the pre-commit validated response without deleting the file. |
| **DEF-3** | High | Worker A losing its lease during FFmpeg normalization could overwrite Worker B's active lease via `fail_job()` inside Phase B (`AudioProcessingError`) or Phase C (`except Exception`) handlers. | `backend/app/services/pipeline.py`: added `_worker_owns_active_lease()` and `_delete_unreferenced_keys()` (queries `AudioAsset.storage_key` before deleting and skips deletion if reference check fails). Phase B error handling, Phase C main transaction, and Phase C exception handling now lock and reload `ProcessingJob` (`with_for_update().execution_options(populate_existing=True)`), verify active lease ownership (`status in {"leased", "running"}` and `lease_owner == worker_id`, plus `lease_expires_at > now` before Phase C commit), never call `fail_job()` or modify `Meeting.status` on lost leases, return `status="lease_lost"` cleanly, and never delete keys referenced by committed `AudioAsset` rows. |

**Added & Strengthened Regression Tests (`backend/tests/test_security_phase4b2.py`):**
- `test_upload_post_commit_refresh_failure_keeps_committed_file`: simulates successful commit followed by `Session.refresh` raising an exception with a secret path; verifies HTTP `201`, no path leak, DB row present, and committed file retained on disk.
- `test_normalize_lease_loss_race_preserves_worker_b_and_referenced_files`: verifies both Phase C failure after lease takeover by Worker B and Phase B-to-C lease loss return `status="lease_lost"`, leave Worker B's lease/status/attempt untouched, remove Worker A's uncommitted derived files, and protect committed files via `_delete_unreferenced_keys`.
- **Retry/worker concurrency (`test_retry_concurrency_manual_retry_count_and_active_lease_safety`):** explicitly tests cancelled-job manual retry (`status="cancelled" -> "queued"`, `cancel_requested_at=None`) and deterministically exercises PostgreSQL row-lock contention in both directions (`retry_job` holding `FOR UPDATE` uncommitted forces `acquire_next_job` `SKIP LOCKED` to return `None`; `acquire_next_job` holding `FOR UPDATE` uncommitted blocks `retry_job` until commit, after which it rejects with `409`).
- **Phase C failure (`test_derived_wav_quota_replacement_and_phase_c_cleanup`):** asserts exact `AudioAsset` count and `storage_key` set match pre-failure state (zero unexpected rows) and verifies `ProcessingJob` transitions to `failed` (`error_code="normalize_persist_failed"`, cleared lease) with `Meeting.status="failed"`.
- **Concurrent limiter (`test_rate_limiter_preserves_active_buckets_and_fails_closed`):** asserts exact counts (`10` allowed, `90` rejected) and `conc_limiter.bucket_count == 10`.
- **Generic job endpoint & retry isolation (`test_expensive_endpoint_rate_limits_isolation_and_job_bypass`):** verifies `normalize` shares the `upload` bucket, `embed` enforces its own isolated bucket (even after `extract` is exhausted), and cross-user `POST /jobs/{id}/retry` returns `404` without mutating the owner's job or exhausting the caller's retry budget.

**Latest Verification Results (disposable `meetmind_test` DB, `APP_ENV=test`):**
- **Disposable DB guard:** `assert_safe_for_truncate` passed for `meetmind_test`.
- **Ruff format & lint:** `93 files already formatted`, `All checks passed!`
- **Alembic parity:** `upgrade head` + `alembic check` passed (`No new upgrade operations detected.`).
- **Full backend suite (`REQUIRE_PG_TESTS=1 APP_ENV=test uv run pytest -m "not ollama" -ra`):** `169 passed, 2 skipped, 4 deselected, 1 warning in 13.02s`
  - *(2 skipped = native TinyASR smoke tests requiring external `.so`/model paths; 1 pre-existing benign teardown `SAWarning` in `tests/test_integration_phase3b3_indexing.py:185`.)*
- **Real local Ollama smoke test (`tests/test_intelligence_unit.py -m ollama -ra`):** `1 passed, 12 deselected in 9.57s` (`qwen2.5:1.5b`).
- **Dev DB cleanliness check:** `meetmind` untouched (`users=0`, `workspaces=0`); disposable `meetmind_test` dropped cleanly.
- **Frontend suite:** Not rerun (no frontend files modified).

*(Note: Sections 4 and 5 reflect earlier Phase 4B.2 runs prior to the 2027-01-02 DEF-2/DEF-3 closure above.)*

---

## 7. Phase 4B.3 Final Concurrency, Lease & Limiter Remediation — AUD-FINAL-03..06 (2027-01-02)

Following the independent final Phase 4B audit, the remaining test-integrity, lease-expiry, sibling-stage lease-safety, and limiter-pool isolation findings were closed (see [phase-4b1-ai-security-remediation.md](phase-4b1-ai-security-remediation.md) for AUD-FINAL-01, 02, and 07):

| ID | Severity | Status | Fix & Files |
|---|---|---|---|
| **AUD-FINAL-03** | Low | **Closed** *(pending independent re-audit)* | Replaced the flawed Contention 1 test in `backend/tests/test_security_phase4b2.py` with a true `SKIP LOCKED` test on a **committed eligible `status="queued"`** row: proves eligibility before locking, locks via `SELECT ... FOR UPDATE` in Transaction A (confirmed via `pg_locks` `RowShareLock`), verifies `acquire_next_job()` skips it and returns `None` (with `lock_timeout = '500ms'`), then claims it after rollback. Upgraded the reverse contention test to poll `pg_stat_activity` for `wait_event_type = 'Lock'` instead of `time.sleep(0.15)`. |
| **AUD-FINAL-04** | Low | **Closed** *(pending independent re-audit)* | Applied locked, freshly reloaded `worker_owns_active_lease()` checks across `_execute_transcribe_stage()` (Phase A, chunk cancel/heartbeat, `AudioProcessingError`/`TranscriptionError` handler, Phase C), `run_next_job()` unimplemented-stage fallback, `intelligence_pipeline.py` (Phase A + Phase C checking `heartbeat_job()` return), and `search_indexing.py` (Phase A, `EmbeddingError`, Phase C) — returning `lease_lost` without mutating another worker's state. |
| **AUD-FINAL-05** | Low | **Closed** *(pending independent re-audit)* | Moved shared `worker_owns_active_lease(job, worker_id)` into `backend/app/services/jobs.py` (enforcing `status in {"leased", "running"}`, `lease_owner == worker_id`, non-null `lease_expires_at`, and `lease_expires_at > utcnow()`) and used it uniformly via `_lock_job()` across normalize, transcribe, extract, and embed error/commit paths. |
| **AUD-FINAL-06** | Low | **Closed** *(pending independent re-audit)* | Added independent `get_embed_rate_limiter()` scope (`"embed"`) in `backend/app/api/deps.py` and wired it into `create_meeting_job` (`backend/app/api/routes/jobs.py`) while preserving existing limits (`extract_rate_limit_*`) and key namespaces (`embed:ws:...:u:...`). |

**Added Regression Tests (`backend/tests/test_security_phase4b2.py`):**
- `test_worker_owns_active_lease_requires_unexpired_lease`
- `test_phase_b_expired_and_transcribe_lease_loss_safety` (Phase B `AudioProcessingError` after expiry without takeover + `TranscriptionError` after Worker B takeover, asserting `lease_lost` and zero mutation to job/meeting/files)
- Updated `test_auth_rate_limiter_scopes_are_isolated` (verifies distinct `extract`/`embed` instances and independent `max_keys` capacity pools)
- Strengthened `test_normalize_lease_loss_race_preserves_worker_b_and_referenced_files` (adds `after_b.error_code == "lease_expired"` and `mtg_after.status == "processing"`)
- Upgraded `test_retry_concurrency_manual_retry_count_and_active_lease_safety` (`SKIP LOCKED` on committed eligible `queued` row + `pg_locks` + `pg_stat_activity` `wait_event_type='Lock'`)

**Phase 4B.3 Verification Results (disposable `meetmind_test` DB, `APP_ENV=test`):**
- **Disposable DB guard:** `assert_safe_for_truncate` passed for `meetmind_test`.
- **Ruff format & lint:** `93 files already formatted`, `All checks passed!`
- **Alembic parity:** `upgrade head` (`-> 20270102_0006`) + `alembic check` passed (`No new upgrade operations detected.`).
- **Focused Phase 4B.3 tests (`test_security_phase4b2.py`, `test_intelligence_unit.py -k "not ollama"`):** `34 passed, 3 deselected in 4.81s`
- **Full backend suite (`REQUIRE_PG_TESTS=1 APP_ENV=test uv run pytest -m "not ollama" -ra`):** `173 passed, 2 skipped, 4 deselected, 1 warning in 12.07s`
  - *(2 skipped = native TinyASR smoke tests requiring external `.so`/model paths; 1 pre-existing benign teardown `SAWarning` in `tests/test_integration_phase3b3_indexing.py:185`.)*
- **Real local Ollama smoke test (`tests/test_intelligence_unit.py -m ollama -ra`):** `1 passed, 12 deselected in 10.70s` (`qwen2.5:1.5b`).
- **Dev DB cleanliness check:** `meetmind` untouched (`users=0`, `workspaces=0`); disposable `meetmind_test` dropped cleanly.
- **Frontend suite:** Not rerun (no frontend files modified).

*(Note: Section 6 above reflects the pre-Phase 4B.3 pass; Contention 1, transcribe/expired-lease safety, and embed/extract limiter-pool isolation are superseded by Section 7 above.)*

---

## 8. Phase 4B.4 Embedding Cancel Lease-Safety Closure — REAUDIT-06 (2027-01-02)

| ID | Severity | Status | Fix & File |
|---|---|---|---|
| **REAUDIT-06** | Low | **Fixed (pending independent review)** | `backend/app/services/search_indexing.py`: Phase B batch loop now locks `ProcessingJob` (`with_for_update().execution_options(populate_existing=True)`), and both Phase B batch loop and Phase C now verify `worker_owns_active_lease(job, worker_id)` **before** checking `job.cancel_requested_at` or mutating `job.status` / `TranscriptIndexState`. Returns `("lease_lost", {"error_code": "lease_lost"})` if ownership is lost. |

**Regression Test Added (`backend/tests/test_security_phase4b2.py`):**
- `test_embed_worker_cancel_after_lease_loss_preserves_worker_b`: deterministically verifies both Phase C and Phase B batch-loop cancellation-after-lease-loss return `lease_lost` while leaving Worker B's `status="running"`, `lease_owner="worker-b"`, `lease_expires_at`, `attempt`, and `TranscriptIndexState.status="indexing"` intact.

**Phase 4B.4 Verification Results (disposable `meetmind_test` DB, `APP_ENV=test`):**
- **Ruff format & lint:** `93 files already formatted`, `All checks passed!`
- **Alembic parity:** `upgrade head` (`-> 20270102_0006`) + `alembic check` passed (`No new upgrade operations detected.`).
- **Focused Phase 4B.4 tests (`test_security_phase4b2.py`, `test_intelligence_unit.py -k "not ollama"`):** `35 passed, 3 deselected in 5.69s`
- **Full backend suite (`REQUIRE_PG_TESTS=1 APP_ENV=test uv run pytest -m "not ollama" -ra`):** `174 passed, 2 skipped, 4 deselected, 1 warning in 12.52s`
- **Real local Ollama smoke test (`tests/test_intelligence_unit.py -m ollama -ra`):** `1 passed, 12 deselected in 9.78s` (`qwen2.5:1.5b`).
- **Dev DB cleanliness check:** `meetmind` untouched (`users=0`, `workspaces=0`); disposable `meetmind_test` dropped cleanly.

*(See [phase-4b1-ai-security-remediation.md](phase-4b1-ai-security-remediation.md) for REAUDIT-01..05 and 07.)*

---

## 9. Remaining Risks & Limitations

- **In-memory rate limiting:** Single-process only (resets on restart, not shared across replicas/workers). Multi-process deployments require a shared backing store.
- **Rate-limiter capacity saturation (fail-closed tradeoff):** Because active unexpired buckets are never evicted, flooding all `max_keys` slots with distinct keys can temporarily reject unseen legitimate keys with `429` until expired buckets drain — trading availability over active-limit reset bypass.
- **Synchronous `ffprobe` & temporary local disk:** `upload_audio` still runs `ffprobe` in the API request thread (now rate-limited and bounded by timeout). Very large uploads up to `200 MB` that pass magic-byte inspection still stream to disk before `ffprobe` completes.
- **Phase 4A items still queued for later sub-milestones:** **MM-SEC-06** (secondary composite DB FKs), **MM-SEC-07** (email enumeration / disabled-account timing), **MM-SEC-08** (CSP / conditional HSTS / catch-all 500 handler), **MM-SEC-09** (sanitizing remaining error bodies / exception logs), **MM-SEC-10, 12, 13, 14, 16, 17, 19**.
