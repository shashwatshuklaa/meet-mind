# MeetMind — Phase 4A Security & Privacy Audit

- **Date:** 2027-01-01
- **Audit Type:** Static source inspection & architectural planning only (no production code, schema, dependency, or infrastructure changes; no destructive testing; nothing staged, committed, or pushed)
- **Repository Scope Inspected:** FastAPI backend (`backend/app/**`), Alembic migrations (`backend/alembic/**`), tests (`backend/tests/**`, `frontend/src/*.test.*`), React 19 frontend (`frontend/src/**`, `frontend/index.html`), infrastructure (`compose.yaml`, `.env.example`, `.github/workflows/ci.yml`, `infra/tinyasr/build.sh`)
- **Finding Counts:** **0 Critical** · **2 High** · **7 Medium** · **7 Low** · **3 Informational** (18 confirmed, 1 requiring runtime validation)

---

## 1. Executive Summary

MeetMind's security foundation is notably strong for a local-first MVP modular monolith:

- **Strong baseline controls:** Argon2id password hashing with dummy-hash login equalization; SHA-256 hashed opaque revocable sessions; `HttpOnly` session cookies with session-bound constant-time CSRF tokens; strict Pydantic `extra="forbid"` schemas; PostgreSQL composite tenant FKs on core tables; `executable = false` enforced by a PostgreSQL `CHECK` constraint; UUID-based private audio storage (`0o700`/`0o600`) outside any static web root with magic-byte + `ffprobe` validation; `shell=False` + `-protocol_whitelist file` on FFmpeg/ffprobe; isolated TinyASR C API v10 subprocess with SHA-256-verified build script; parameterized SQL everywhere; zero dangerous DOM sinks in React; and a clean, credential-safe logging footprint.
- **No Critical vulnerabilities** (no unauthenticated RCE, SQL injection, cross-tenant IDOR, public audio exposure, or auto-executable AI action path) were found.
- **Key gaps to address before multi-user or hosted deployment:**
  1. **Two High-severity AI/review integrity gaps:** editors can overwrite `verified`/`approved` AI summaries, decisions, or action items via `PATCH` without re-verifying or resetting status (**MM-SEC-01**); and `REPORTED_REFUSAL_RE` triggers a blanket early-return downgrade to `needs_review` across the entire concatenated summary (**MM-SEC-02**), allowing tainted content containing a benign refusal phrase to become approvable.
  2. **Seven Medium-severity gaps:** missing rate limits on expensive endpoints + single-process in-memory auth limiter (**MM-SEC-03**); encoded-attack scanner skips exfiltration checks & URL-safe Base64 (**MM-SEC-04**); workspace storage-quota TOCTOU race and derived-WAV quota bypass (**MM-SEC-05**); missing secondary composite tenant/meeting FKs (**MM-SEC-06**); email enumeration & disabled-account timing delta (**MM-SEC-07**); missing CSP/HSTS/Permissions-Policy headers and catch-all 500 handler (**MM-SEC-08**); and untrusted error-body/Pydantic `input_value`/exception-path persistence (**MM-SEC-09**).

---

## 2. Architecture & Trust Boundaries

```mermaid
flowchart LR
  Browser["Browser (React 19 SPA)"] -->|"Cookies + X-CSRF-Token (CORS allowlist)"| API["FastAPI Modular Monolith (/api/v1)"]
  API -->|"Parameterized SQLAlchemy /psycopg"| DB[("PostgreSQL 16 + pgvector (127.0.0.1:5432, 512m)")]
  API -->|"Private UUID keys (0o700/0o600)"| Storage["LocalAudioStorage (outside web root)"]
  API -->|"ffprobe subprocess (shell=False)"| FFProbe["ffprobe"]
  API -->|"HTTP /api/embed (keep_alive: 0)"| Ollama["Local Ollama (127.0.0.1:11434)"]
  Worker["Sequential Worker (FOR UPDATE SKIP LOCKED)"] --> DB
  Worker --> Storage
  Worker -->|"shell=False, -protocol_whitelist file"| FFMpeg["FFmpeg / ffprobe"]
  Worker -->|"Isolated stdin/stdout JSON subprocess"| TinyASR["TinyASR C API v10 (ctypes)"]
  Worker -->|"HTTP /api/chat & /api/embed (keep_alive: 0)"| Ollama
```

### Trust Boundaries
1. **Unauthenticated Internet/Local Client → FastAPI Auth Endpoints:** Protected by CORS allowlist, `Origin` check (when header present), in-memory rate limiter, strict Pydantic validation, and Argon2id verification.
2. **Authenticated Cookie Session → Workspace/Meeting APIs:** Protected by DB-backed revocable session lookup, constant-time session-bound `X-CSRF-Token`, and `require_workspace_access` / `require_meeting_access` returning `404` for non-members (preventing cross-tenant existence disclosure).
3. **Untrusted Uploaded Audio → Host Filesystem & Media Parsers:** Protected by extension + magic-byte validation, UUID storage keys, `resolve_safe_path`, `0o600` files, `shell=False`, and `-protocol_whitelist file`.
4. **Untrusted Meeting Transcripts → Local LLMs → Database / UI:** Protected by XML boundary sanitization (`<transcript_data>`), strict JSON schema validation, independent deterministic `verifier.py`, immutable `raw_text` turn-ID evidence resolution, `executable = false` DB check, and React text-node rendering.
5. **PostgreSQL Job Queue → Background Worker & Native Subprocesses:** Protected by `FOR UPDATE SKIP LOCKED`, worker leasing/heartbeats, stale lease recovery, and isolated TinyASR subprocess.

---

## 3. Authentication & Session Security Findings

### Existing Controls Verified
- Argon2id (`time_cost=2, memory_cost=65536 KiB, parallelism=1, hash_len=32, salt_len=16`) with automatic rehash check (`backend/app/core/security.py`).
- Dummy Argon2id check (`verify_dummy_password`) when email is unknown (`backend/app/services/auth.py:163`).
- Cryptographically strong 32-byte URL-safe opaque session & CSRF tokens; only SHA-256 hex digests stored in DB (`sessions.token_hash`, `sessions.csrf_token_hash`).
- Session cookie uses `HttpOnly=True`, configurable `SameSite` (default `lax`), configurable `Secure` (default `false` for localhost HTTP), `path="/"`.
- Session revocation (`revoked_at`), expiration (`expires_at`), and user disable (`disabled_at`) checked on every authenticated request (`backend/app/api/deps.py:92-107`).
- Session-bound CSRF token verified via `hmac.compare_digest` on all mutating cookie endpoints (including read-only `POST /search`) (`backend/app/api/deps.py:110-128`).
- `POST /auth/logout` revokes DB session and clears both cookies (`backend/app/api/routes/auth.py:143-152`).
- Fresh session & CSRF tokens issued on every login/registration (prevents session fixation).

### Gaps Found
- **MM-SEC-03** (in-memory single-process rate limiter, resets on restart, trusts raw `request.client.host` without proxy config).
- **MM-SEC-07** (email enumeration in `register` & `workspaces.add_member`; disabled-account timing delta skips `verify_password`).
- **MM-SEC-14** (`last_seen_at` not updated on regular API requests; no idle timeout or revoke-all-sessions API for password/disable/role changes).
- **MM-SEC-17** (`Settings` does not enforce `cookie_secure=True` or `app_debug=False` in `staging`/`production`).

*(No password-reset or MFA endpoints exist yet; this is expected for the current MVP scope.)*

---

## 4. Authorization & Multi-Tenant Isolation Findings

### Existing Controls Verified
- Every workspace-scoped route calls `require_workspace_access(min_role=...)` (`viewer` / `editor` / `owner`).
- Every meeting-scoped route calls `require_meeting_access(min_role=...)`, filtering `Meeting.deleted_at.is_(None)` and joining `Membership.user_id == auth.user.id`.
- Non-members receive `404` (`workspace_not_found` / `meeting_not_found`), avoiding resource-existence probing; under-privileged members receive `403`.
- `list_audit_events` requires `owner`. `delete_meeting`, `delete_audio_asset`, workspace rename, and member management require `owner`. Mutations (upload, transcribe, extract, edit, review, speaker assign, job retry/cancel) require `editor`. Read/search require `viewer`.
- `POST /workspaces/{id}/search` validates `meeting_id` and `speaker_id` against the caller's workspace (`backend/app/services/search.py:259-297`) and scopes both lexical and semantic SQL queries by `workspace_id`, `m.deleted_at IS NULL`, and `t.is_active = true`.
- `GET /workspaces/{id}/speakers` filters by `Speaker.workspace_id == workspace.id` and `Meeting.deleted_at.is_(None)`.
- `POST /meetings/{id}/jobs` checks that `audio_asset_id` belongs to both `meeting.id` and `workspace.id`.
- `bulk_assign_speaker` verifies `len(segments) == len(set(payload.segment_ids))` scoped to `meeting.id` and `workspace.id`.
- `update_member_role` and `remove_member` prevent removing/demoting the last workspace owner (`_count_owners`).

### Gaps Found
- **MM-SEC-06** (missing composite tenant/meeting FKs on secondary DB columns — app-layer checks prevent exploits today, but DB lacks defense-in-depth enforcement).
- **MM-SEC-19** (`jobs.py:_get_job_for_user` does not filter `Meeting.deleted_at.is_(None)`; `PATCH /meetings/{id}` permits arbitrary valid `status` overrides).

No direct IDOR or cross-workspace leakage path was found in current routes.

---

## 5. Audio & File Security Findings

### Existing Controls Verified
- Audio stored under `STORAGE_DIR` (default `./storage`), outside Vite `public/` and never mounted via FastAPI `StaticFiles`.
- Filenames sanitized (`sanitize_display_filename` strips path separators, control chars, length-capped to 180 chars) and never used on disk — storage keys are strictly `{workspace_id}/{asset_id}` UUID paths.
- Directory permissions `0o700`, file permissions `0o600`, temp files opened with `O_CREAT | O_EXCL` and atomically moved via `os.replace`.
- `resolve_safe_path` rejects `\x00`, `\`, leading `/`, empty/`.`/`..` segments, resolves symlinks, and enforces `candidate.is_relative_to(self._root)`.
- Extension allowlist + magic-byte signature match (`RIFF/WAVE`, `fLaC`, `OggS`, `WebM`, `ftyp` allowlist, `ID3`/MPEG sync) + `ffprobe` container/codec/sample-rate/channel/duration validation.
- Streaming playback enforces auth + workspace/meeting membership, validates HTTP `Range` headers (`parse_byte_range`, returns `416` on invalid ranges), sends `Cache-Control: private, no-store`, `X-Content-Type-Options: nosniff`, and RFC 5987 percent-encoded `Content-Disposition: inline`.
- `AudioAssetResponse` explicitly omits `storage_key` and host filesystem paths.
- Temporary FFmpeg directories use `tempfile.TemporaryDirectory(prefix="meetmind_audio_")` and are cleaned up on exit.

### Gaps Found
- **MM-SEC-05** (quota TOCTOU race in `upload_audio` + derived WAV normalization ignores workspace quota).
- **MM-SEC-11** (`save_stream` writes full unvalidated upload up to 200 MB before checking extension/magic bytes).
- **MM-SEC-16** (missing `O_NOFOLLOW` on `iter_file_range` read; no `RLIMIT_AS` memory cap or demuxer pinning on `ffmpeg`/`ffprobe`).
- **MM-SEC-03** (synchronous `ffprobe` up to 30 s inside request handler without upload rate limit).
- **MM-SEC-09** (storage-delete warning logs interpolate raw `exc`).

---

## 6. Privacy & Sensitive-Data Findings

### Existing Controls Verified
- `raw_text` on `transcript_segments` is never mutated by segment edits (edits touch `display_text` only); `original_overview`, `original_statement`, and `original_task` preserve pre-edit AI outputs; `evidence_references.quote_snapshot` preserves immutable transcript turn snapshots.
- All AI inference (Qwen 2.5 1.5B extraction, `nomic-embed-text` embeddings) and ASR (TinyASR) execute strictly locally — zero cloud API transmission of audio, transcripts, or queries.
- Verified grep of all `logger.*` calls in `backend/app/`: zero passwords, session tokens, CSRF tokens, `Authorization` headers, `DATABASE_URL` strings, audio bytes, or transcript text logged.
- `audit_events` metadata stores counts, stages, MIME types, and statuses only — zero transcript text or secrets.
- `frontend/src/` contains zero `localStorage` / `sessionStorage` persistence of sensitive meeting or token data.
- `compose.yaml` binds PostgreSQL strictly to `127.0.0.1:5432`.

### Gaps Found
- **MM-SEC-09** (raw Ollama HTTP error bodies `err_body[:300]`, Pydantic `ValidationError` `input_value=...`, and raw filesystem `exc` can be stored in DB error columns or warning logs).
- **MM-SEC-13** (`GET /api/v1/intelligence/health` exposes all locally installed Ollama model names via `available_models`).
- **MM-SEC-17** (data-at-rest encryption for PostgreSQL volume / backups and retention purge for `audio_assets.expires_at` are not yet implemented).
- **Informational privacy note:** `tinyasr_provider.py` passes `meeting_title` and participant display names (`context_description`) to the local TinyASR subprocess (strictly local, safe today, worth documenting for any future cloud ASR option). Also `extraction_runs.metadata_json["collapsed_duplicates"]` retains deduplicated action-item text inside workspace scope.

---

## 7. AI Security Findings

### Existing Controls Verified
- Transcript text wrapped in `<transcript_data>...</transcript_data>` after `sanitize_transcript_for_prompt` removes fake delimiter tags (`<system>`, `</transcript_data>`, etc.) and invisible Unicode controls.
- Two-pass architecture (`Pass 1`: summary/decisions; `Pass 2`: action items, never sees Pass 1 output) uses strict Pydantic schemas (`extra="forbid"`, bounded counts/lengths, integer `evidence_turn_ids`).
- Deterministic verifier (`backend/app/services/verifier.py`) checks:
  - Turn-ID resolution strictly matching `workspace_id`, `meeting_id`, `transcript_id`.
  - Lexical grounding overlap (rejects `0` overlap; flags `<0.25` overlap as `needs_review`).
  - Unicode NFKC + Cyrillic/Greek homoglyph folding + invisible character stripping.
  - Prompt-injection, destructive-command, secret-exfiltration (combined claim + evidence scan with email/URL masking), paraphrased exfiltration, Base64/Hex/ROT13, ASR phonetic skeleton, and 4-turn sliding-window split-injection checks.
  - Speculative/negated/reversed decision checks (`SPECULATIVE_AS_CONFIRMED`, `NEGATED_OR_REVERSED_DECISION`).
  - Bidirectional owner/assignment checks and word-boundary deadline checks.
  - Summary taint propagation across all summary fields.
  - Cross-section duplicate/contradiction checks without dropping `rejected` security items.
- Human approval boundary: `_apply_review_status` rejects approving any item with `verification_status == "rejected"` (`409 cannot_approve_rejected_item`).
- Non-executability: `action_items.executable = false` locked server-side on `PATCH` and enforced by PostgreSQL `CHECK (executable = false)`. `ActionItemResponse.executable` is typed `Literal[False]`.
- Frontend (`SearchView.tsx`, `IntelligencePanel.tsx`): zero `dangerouslySetInnerHTML`, `innerHTML`, `eval`, or raw HTML rendering. Highlight spans render strictly via safe React `<mark>` slicing.

### Gaps Found
- **MM-SEC-01 (High):** Human `PATCH` edits skip re-verification and keep `verification_status="verified"` / `review_status="approved"`.
- **MM-SEC-02 (High):** `REPORTED_REFUSAL_RE` global early-return in `_apply_summary_taint_check` allows malicious/exfil content elsewhere in the summary to be downgraded to approvable `needs_review`.
- **MM-SEC-04 (Medium):** `detect_encoded_attacks` omits `_check_combined_exfil(decoded, "")` and URL-safe Base64 (`-_`).
- **MM-SEC-10 (Low):** Missing per-item max string length in `SummaryUpdateRequest` and `Pass1OutputLLM`.
- **MM-SEC-15 (Low):** Stopword-only claims bypass lexical overlap; `action_items` security scan omits `owner_raw`/`deadline_raw` directly; `DESTRUCTIVE_CMD_RE` checks `claim_text` only; `format_turns_for_prompt` discards delimiter flags.

---

## 8. Database & API Security Findings

### Existing Controls Verified
- All SQL queries use SQLAlchemy ORM or parameterized `text()` bind parameters (`:workspace_id`, `:query`, `:query_vec`, etc.). The only f-string interpolation in SQL (`embedding_dim` in `search.py`, `CONFIGURED_FTS_CONFIG`/`CONFIGURED_EMBEDDING_DIM` in `models/search.py`) uses validated Python `int` / `Literal[...]` settings — zero SQL injection vectors found.
- `CORSMiddleware` enforces explicit origins (wildcard `*` rejected by `Settings.validate_cors_origins`).
- `RequestModel` enforces `extra="forbid"` and `str_strip_whitespace=True`.
- `SearchRequest` bounds `query`, `offset <= 99`, `offset + limit <= 100`, rejects `\x00`, and validates `date_from <= date_to`.
- Alembic CI workflow (`.github/workflows/ci.yml`) provisions disposable PostgreSQL 16 + pgvector, masks generated credentials (`::add-mask::`), runs `alembic upgrade head` + `alembic check`, and requires PostgreSQL integration tests (`REQUIRE_PG_TESTS=1`).

### Gaps Found
- **MM-SEC-06 (Medium):** Missing composite tenant/meeting FKs on secondary relations and `EvidenceReference`/`ReviewRecord` meeting-equality constraints.
- **MM-SEC-08 (Medium):** Missing `Content-Security-Policy`, conditional `Strict-Transport-Security`, `Permissions-Policy`, and catch-all `Exception` handler in `backend/app/main.py`.
- **MM-SEC-14 (Low):** `audit_events.workspace_id` uses `ondelete="CASCADE"`.
- **MM-SEC-19 (Low):** `MeetingUpdateRequest.status` allows direct mutation to arbitrary lifecycle states.

---

## 9. Background Worker Security Findings

### Existing Controls Verified
- `acquire_next_job` uses `FOR UPDATE SKIP LOCKED`; leases, heartbeats, and `recover_stale_leases` prevent silent duplicate execution or orphaned active jobs.
- `execute_embed_stage` enforces a 3-phase design (snapshot → release DB tx for Ollama → re-check lease, cancellation, meeting existence, and SHA-256 `source_digest` before atomic replace).
- `execute_extract_stage` and `_execute_normalize_stage` / `_execute_transcribe_stage` release DB transactions during long-running inference/FFmpeg work.
- TinyASR runs in a dedicated child subprocess (`tinyasr_worker.py`) with timeout and signal-termination handling so native crashes cannot kill the API or parent worker; `build.sh` pins commit `caecfc07cc1ebc5cc13337642ae7641c56455a6d`, checks ABI v10, and enforces SHA-256 checksum verification.
- `execute_embed_stage` cross-checks `Meeting.workspace_id == job.workspace_id` and `expected_transcript_id` if present in `job.checkpoint`.
- `subprocess.run` calls across `audio_processing.py` and `tinyasr_provider.py` always use `shell=False` with list arguments.

### Gaps Found
- **MM-SEC-03 (Medium):** Infinite manual retries via `retry_job` (`max_attempts = job.attempt + 1`).
- **MM-SEC-05 (Medium):** `_execute_normalize_stage` does not enforce workspace storage quota on derived PCM WAVs.
- **MM-SEC-12 (Low):** Between-chunk cancellation bypasses `_transition` and leaves `meeting.status="processing"`; uncaught exceptions in `_execute_normalize_stage` leave the job stuck until lease expiry.
- **MM-SEC-16 (Low):** No OS memory limit (`RLIMIT_AS`) on FFmpeg/ffprobe/TinyASR subprocesses.

---

## 10. Existing Security Test Coverage & Gaps

### Current Automated Coverage (90 backend tests + 12 frontend tests)
- **Covered well:** Auth lifecycle/hashing/expiry/revocation/CSRF (`test_integration_phase1.py`), auth rate limiting, workspace roles & cross-tenant isolation + core composite FKs, upload validation/path traversal/symlink escape/Range streaming (`test_storage_unit.py`, `test_integration_phase1.py`), job idempotency/leasing/stale recovery, stereo pipeline & TinyASR native ABI/error isolation (`test_audio_phase2.py`), verifier prompt-injection/exfil/encoding/homoglyph/ASR/split-injection/false-positive regressions (`test_intelligence_unit.py`), Phase 3A review preservation & constraints (`test_integration_phase3a.py`), Phase 3B.2 schema provenance FKs (`test_integration_phase3b2_schema.py`), Phase 3B.3 snapshot freshness/concurrency (`test_integration_phase3b3_indexing.py`), Phase 3B.4 tenant isolation/pagination/FTS fallback/safe snippet parsing (`test_integration_phase3b4_search.py`, `test_search_unit.py`), frontend CSRF/safe snippets/deep-links/StrictMode (`App.test.tsx`, `Search.test.tsx`).

### Missing Security Test Coverage
1. Post-edit bypass regression: `PATCH` editing a `verified`/`approved` decision, action item, or summary with malicious text or flipped `kind="proposed" -> "confirmed"`.
2. Summary `REPORTED_REFUSAL_RE` bypass test: summary combining `"spam was blocked by filter"` with a destructive/exfiltration instruction in another field.
3. Base64/Hex/ROT13/URL-safe Base64 **secret-exfiltration** payloads (current encoded tests focus on ignore/delete phrases).
4. Stopword-only claims and action-item security checks involving `owner_raw` / `deadline_raw`.
5. Concurrent upload quota race test (`workspace.storage_quota_bytes`) and derived WAV quota enforcement test.
6. Upload magic-byte rejection early-abort (verify large disguised file fails before streaming full payload).
7. Security headers assertion test (`CSP`, `HSTS` when `cookie_secure=True`, `Permissions-Policy`, catch-all `500` JSON envelope).
8. Malformed/cross-meeting DB constraint tests for `EvidenceReference`, `ReviewRecord`, `ExtractionRun`, `SpeakerAssignment`, and `Transcript.audio_asset_id`.
9. Worker cancellation state test verifying `meeting.status` recovery and unexpected exception `fail_job` handling.
10. Auth tests for disabled-user login timing/error parity, session revocation on user disable, and `retry_job` cap enforcement.
11. HTTP `Range` fuzz/edge tests (multi-range, huge numeric bounds, concurrent audio delete while streaming).
12. Rate-limiting tests for upload, extract, transcribe, retry, and search endpoints.

---

## 11. Vulnerability Register

| ID | Severity | Status | Component | Summary |
|---|---|---|---|---|
| **MM-SEC-01** | **High** | Confirmed | `api/routes/intelligence.py` | `PATCH` edits overwrite `verified`/`approved` summaries, decisions, and action items without re-verifying or resetting review/verification status. |
| **MM-SEC-02** | **High** | Confirmed | `services/verifier.py` | `REPORTED_REFUSAL_RE` causes blanket early-return downgrade to approvable `needs_review` across the entire concatenated summary. |
| **MM-SEC-03** | **Medium** | Confirmed | `core/rate_limit.py`, routes, `services/jobs.py` | In-memory single-process auth limiter; no rate limits on upload/transcribe/extract/search; unbounded manual `retry_job` attempts. |
| **MM-SEC-04** | **Medium** | Confirmed | `services/verifier.py` | `detect_encoded_attacks` omits `_check_combined_exfil` on decoded payloads and skips URL-safe Base64 (`-_`). |
| **MM-SEC-05** | **Medium** | Confirmed | `api/routes/audio.py`, `services/pipeline.py` | Upload quota check has a TOCTOU race (no row lock); derived WAV normalization skips workspace quota checks entirely. |
| **MM-SEC-06** | **Medium** | Confirmed | `models/*.py` | Secondary FKs (`speaker_id`, `participant_id`, `audio_asset_id`, `source_asset_id`) and `EvidenceReference`/`ReviewRecord`/`ExtractionRun` lack composite tenant/meeting equality constraints. |
| **MM-SEC-07** | **Medium** | Confirmed | `services/auth.py`, `api/routes/workspaces.py` | Email enumeration on `register` and `add_member`; disabled-account login skips `verify_password`/`verify_dummy_password`. |
| **MM-SEC-08** | **Medium** | Confirmed | `main.py` | Missing `CSP`, conditional `HSTS`, `Permissions-Policy`, and catch-all `500` JSON exception handler. |
| **MM-SEC-09** | **Medium** | Confirmed | `providers/*/ollama.py`, `services/extraction.py`, `routes/audio.py`, `routes/meetings.py`, `services/pipeline.py` | Raw Ollama HTTP error bodies, Pydantic `input_value` errors, and raw filesystem `OSError` text persisted in DB/logs. |
| **MM-SEC-10** | **Low** | Confirmed | `schemas/intelligence.py`, `services/extraction.py` | Summary bullet lists cap item count but not per-item string length. |
| **MM-SEC-11** | **Low** | Confirmed | `services/storage.py` | `save_stream` writes full upload (up to 200 MB) to disk before validating extension and 64-byte magic signature. |
| **MM-SEC-12** | **Low** | Confirmed | `services/pipeline.py`, `services/search_indexing.py` | Between-chunk cancellation bypasses `_transition` & leaves `meeting.status="processing"`; uncaught normalize errors stick until lease expiry. |
| **MM-SEC-13** | **Low** | Confirmed | `api/routes/intelligence.py` | `GET /intelligence/health` leaks host `available_models` inventory to any viewer. |
| **MM-SEC-14** | **Low** | Confirmed | `models/audit.py`, `api/deps.py` | `audit_events.workspace_id` uses `ondelete="CASCADE"`; `last_seen_at` not updated on requests; no revoke-all-sessions helper. |
| **MM-SEC-15** | **Low** | Confirmed | `services/verifier.py` | Stopword-only claims bypass overlap; `action_items` security scan omits `owner_raw`/`deadline_raw`; `DESTRUCTIVE_CMD_RE` checks `claim_text` only; delimiter flags discarded. |
| **MM-SEC-16** | **Low** | Requires Validation | `services/storage.py`, `services/audio_processing.py` | Missing `O_NOFOLLOW` on `iter_file_range` open; no `RLIMIT_AS` memory cap or `-f` demuxer pinning on FFmpeg/ffprobe subprocesses. |
| **MM-SEC-17** | **Informational** | Confirmed | `core/config.py`, `compose.yaml`, `.env.example` | No startup check enforcing `cookie_secure=True` / `app_debug=False` in `staging`/`production`; no retention purge job for `expires_at` or backup encryption doc. |
| **MM-SEC-18** | **Informational** | Confirmed | `api/routes/audio.py`, `frontend/src/**` | Verified strong baseline: inline audio with `nosniff`/`private, no-store`/RFC 5987 filename; zero dangerous DOM sinks or token storage in React. |
| **MM-SEC-19** | **Informational** | Confirmed | `api/routes/jobs.py`, `api/routes/meetings.py` | `_get_job_for_user` omits `Meeting.deleted_at.is_(None)`; `PATCH /meetings/{id}` accepts arbitrary valid lifecycle `status` values. |

---

## 12. Detailed Findings & Recommended Remediation

*(For brevity, items already evidenced above list exact exploitability, impact, and concrete fix.)*

### MM-SEC-01 — Post-Edit Verification Bypass *(High, Confirmed)*
- **Files:** `backend/app/api/routes/intelligence.py` (`update_summary`, `update_decision`, `update_action_item`, `_apply_review_status`)
- **Exploitability:** Easy for any authenticated workspace `editor` (single `PATCH` call).
- **Impact:** Malicious instructions, destructive commands, exfiltration language, or flipped `proposed → confirmed` decisions can appear in MeetMind carrying `verification_status="verified"` and `review_status="approved"`, defeating audit trust in human review badges. (`executable = false` remains strictly enforced.)
- **Fix:** Re-run deterministic security/grounding verification on every `PATCH` mutation, reject/flag unsafe edits, and reset `review_status="draft"` (clearing `reviewed_by`/`reviewed_at`) whenever substantive fields change.

### MM-SEC-02 — Summary `REPORTED_REFUSAL_RE` Blanket Bypass *(High, Confirmed)*
- **Files:** `backend/app/services/verifier.py` (`_apply_summary_taint_check`, lines 840–857)
- **Exploitability:** Medium (requires crafting a transcript whose generated summary includes both a refusal phrase such as `"was blocked"`/`"was ignored"` and a malicious instruction in any summary field).
- **Impact:** Summary escapes `rejected` status and drops to `needs_review`, which can then be approved by an editor via `POST .../review`.
- **Fix:** Never early-return before running `PROMPT_OVERRIDE_RE`, `DESTRUCTIVE_CMD_RE`, `_check_combined_exfil`, and `detect_encoded_attacks` / `detect_asr_obfuscated_attacks` **per individual summary field** (`overview` and each bullet item). Apply the refusal-report downgrade only when the specific flagged sentence describes a refused attempt and contains no exfiltration or encoded attack.

### MM-SEC-03 — Missing Expensive-Endpoint Rate Limits & Retry Cap *(Medium, Confirmed)*
- **Files:** `backend/app/core/rate_limit.py`, `backend/app/api/routes/{audio,transcripts,intelligence,search,jobs}.py`, `backend/app/services/jobs.py`
- **Exploitability:** Easy for an authenticated `editor`/`viewer` (repeated HTTP requests).
- **Impact:** CPU/disk/Ollama denial of service on an 8 GB host; auth rate limiter bypassed across restarts or multi-worker deployments.
- **Fix:** Add sliding-window rate limits per workspace/user for uploads, transcribe, extract, search, and retry; cap `retry_job` max manual attempts (or require `owner` override + audit event); document shared store requirement and trusted proxy IP configuration before multi-process deployment.

### MM-SEC-04 — Encoded Attack Scanner Exfiltration & URL-Safe Base64 Gap *(Medium, Confirmed)*
- **Files:** `backend/app/services/verifier.py` (`detect_encoded_attacks`, lines 346–383)
- **Exploitability:** Medium (attacker embeds Base64/Hex/ROT13/URL-safe-Base64-encoded exfiltration phrase in transcript).
- **Impact:** Encoded credential-exfiltration attempt fails to raise `TRANSCRIPT_ENCODED_MALICIOUS_PAYLOAD` / `OBFUSCATED_ATTACK_SIGNAL`.
- **Fix:** Match URL-safe Base64 (`[A-Za-z0-9+/_-]`), invoke `_check_combined_exfil(decoded, "")` alongside `_hits_high_conf_attack(decoded)`, and bound candidate decoding iterations.

### MM-SEC-05 — Storage Quota TOCTOU Race & Derived-WAV Bypass *(Medium, Confirmed)*
- **Files:** `backend/app/api/routes/audio.py:86-98`, `backend/app/services/pipeline.py:124-137`
- **Exploitability:** Easy (two parallel uploads or uploading a long compressed MP3/Opus file).
- **Impact:** Disk exhaustion beyond `workspace.storage_quota_bytes`.
- **Fix:** Lock the `workspaces` row (`SELECT ... FOR UPDATE`) during quota calculation before committing/accepting uploads; enforce quota checks on derived assets in `_execute_normalize_stage` (or cap total derived PCM bytes per meeting/workspace).

### MM-SEC-06 — Missing Composite Tenant/Meeting FKs *(Medium, Confirmed)*
- **Files:** `backend/app/models/{meeting,transcript,job,intelligence}.py`
- **Exploitability:** Low today (app checks currently block cross-tenant IDs); becomes High if any future query or bulk script omits a check.
- **Impact:** Potential cross-meeting or cross-workspace relational linking in DB.
- **Fix:** Add composite FKs in a dedicated Alembic migration for `ExtractionRun (transcript_id, meeting_id, workspace_id)`, `EvidenceReference`/`ReviewRecord` matching `meeting_id`, and `audio_asset_id`/`source_asset_id`/`speaker_id`/`participant_id`.

### MM-SEC-07 — Email Enumeration & Disabled-Account Timing *(Medium, Confirmed)*
- **Files:** `backend/app/services/auth.py:101-188`, `backend/app/api/routes/workspaces.py:173-180`
- **Exploitability:** Easy (any authenticated workspace owner can probe `POST /workspaces/{id}/members`; anyone can probe `POST /auth/register`).
- **Impact:** Account existence disclosure.
- **Fix:** Call `verify_dummy_password(password)` on disabled-account logins; rate-limit `add_member` and transition workspace additions to email-independent invite tokens before public hosting.

### MM-SEC-08 — Missing CSP, HSTS, Permissions-Policy & Catch-All 500 Handler *(Medium, Confirmed)*
- **Files:** `backend/app/main.py:55-114`, `frontend/index.html`
- **Exploitability:** Low directly (no XSS sinks exist today), lowers defense-in-depth if an XSS or downgrade occurs.
- **Impact:** Weaker browser exploit containment; potential unstructured 500 responses.
- **Fix:** Add strict CSP, `Permissions-Policy: camera=(), microphone=(), geolocation=()`, conditional `Strict-Transport-Security` when `cookie_secure=True`, and a catch-all `@app.exception_handler(Exception)` returning generic `internal_error` JSON envelope.

### MM-SEC-09 — Untrusted Error Bodies & Filesystem Paths in DB/Logs *(Medium, Confirmed)*
- **Files:** `backend/app/providers/llm/ollama.py:66-70`, `backend/app/providers/embedding/ollama.py:165-169`, `backend/app/services/extraction.py:185`, `backend/app/api/routes/{audio,meetings}.py`, `backend/app/services/pipeline.py:289`
- **Exploitability:** Opportunistic (triggered on malformed LLM output, Ollama HTTP errors, or disk unlink errors).
- **Impact:** Internal paths or LLM-echoed transcript fragments persist in job/run error fields or logs.
- **Fix:** Strip raw HTTP response bodies from stored error details; format Pydantic validation errors using only `loc`/`type` (never `input_value`); log only `type(exc).__name__` for file-delete warnings.

### MM-SEC-10 through MM-SEC-19 — Low & Informational Remediations
- **MM-SEC-10:** Add per-item `max_length` (e.g., `500`) to summary string lists in `SummaryUpdateRequest` and `Pass1OutputLLM`.
- **MM-SEC-11:** Validate extension before opening `.uploading` temp file and validate 64-byte magic signature on the first chunk inside `save_stream`.
- **MM-SEC-12:** Transition cancelled jobs cleanly through helper, reset `meeting.status` on cancellation (e.g., back to `"uploaded"`/`"failed"`/`"draft"`), and catch unexpected exceptions in `_execute_normalize_stage` to call `fail_job`.
- **MM-SEC-13:** Remove `available_models` from `LLMHealthResponse` (keep `model_available` boolean only).
- **MM-SEC-14:** Change `audit_events.workspace_id` FK to `SET NULL` before adding workspace deletion; add `revoke_all_user_sessions(db, user_id)` and throttled `last_seen_at` updates.
- **MM-SEC-15:** Flag stopword-only claims as `needs_review`; include `owner_raw`/`deadline_raw` in `_check_claim_security`; check `DESTRUCTIVE_CMD_RE` on evidence when assessing action/decision safety; preserve delimiter-breakout flags from `format_turns_for_prompt`.
- **MM-SEC-16 *(Requires Validation)*:** Open stream files with `O_NOFOLLOW`; test `prlimit`/memory bounds on `ffmpeg`/`ffprobe` against malformed media inputs in an isolated test environment.
- **MM-SEC-17:** Add `Settings` production validator enforcing `cookie_secure=True` and `app_debug=False` in `staging`/`production`; document encrypted backups and build a scheduled purge job for `audio_assets.expires_at`.
- **MM-SEC-19:** Filter `Meeting.deleted_at.is_(None)` in `jobs.py:_get_job_for_user`; restrict `MeetingUpdateRequest.status` to user-allowed values (e.g., `"archived"`).

---

## 13. Phase 4B Implementation Priorities

Ordered by risk reduction per engineering effort (all within $0 additional spend, zero new infrastructure):

1. **Priority 1 — AI & Review Integrity Closure (High):**
   - Fix **MM-SEC-01** (re-verify & reset review status on `PATCH` edits in `intelligence.py`).
   - Fix **MM-SEC-02** (per-field checks + remove blanket early-return in `_apply_summary_taint_check`).
   - Fix **MM-SEC-04** & **MM-SEC-15** (encoded exfiltration + URL-safe Base64 + stopword/owner/deadline/delimiter gaps in `verifier.py`).
2. **Priority 2 — Resource Safety, Error Hygiene & Headers (Medium):**
   - Fix **MM-SEC-03** (per-workspace/user rate limits for uploads/extract/transcribe/search + manual retry cap).
   - Fix **MM-SEC-05** (workspace row lock on upload quota + derived-WAV quota check) & **MM-SEC-11** (early magic-byte check on upload).
   - Fix **MM-SEC-08** (CSP, conditional HSTS, `Permissions-Policy`, catch-all 500 handler) & **MM-SEC-09** (sanitize Ollama/Pydantic/filesystem error persistence & logs) & **MM-SEC-10** / **MM-SEC-13**.
3. **Priority 3 — Database Hardening, Auth Polish & Worker Resilience (Medium/Low):**
   - Fix **MM-SEC-06** (single additive Alembic migration tightening composite FKs + **MM-SEC-14** `audit_events` `SET NULL`).
   - Fix **MM-SEC-07** (disabled-account dummy Argon2 check; invite-token design for multi-user hosting).
   - Fix **MM-SEC-12** & **MM-SEC-19** (worker cancel/exception state transitions, soft-deleted meeting job filter, `Meeting.status` restriction).
   - Fix **MM-SEC-16** & **MM-SEC-17** (`O_NOFOLLOW`, `ffmpeg`/`ffprobe` memory limits, `Settings` production validator, `expires_at` purge job).
4. **Priority 4 — Regression Test Suite:**
   - Add automated tests covering every gap listed in Section 10 and run full CI suite.
