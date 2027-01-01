# ADR 0002: Phase 1 Core Domain, Authentication & Deferred Evidence Schema

- **Status:** Accepted (Phase 1 implementation)
- **Date:** 2027-01-01
- **Scope:** Phase 1 — Core Domain, Authentication & Vertical Slice
- **Extends:** [ADR 0001](0001-initial-architecture.md) and [MeetMind Technical Blueprint](../architecture/meetmind-technical-blueprint.md)

## Decisions

### 1. Opaque Revocable Database Sessions + Session-Bound CSRF

- Passwords are hashed with **Argon2id** (`argon2-cffi`, `time_cost=2`, `memory_cost=65536`, `parallelism=1`), with a precomputed dummy check on unknown emails to reduce user-enumeration timing signals.
- Sessions are stored in PostgreSQL (`sessions` table) using the **SHA-256 hex digest** of a 256-bit random opaque token. Raw session tokens are only placed in an `HttpOnly; SameSite=Lax` cookie (`Secure` controlled by `COOKIE_SECURE`, required `true` over HTTPS).
- Logout and revocation immediately set `revoked_at`, invalidating subsequent requests without waiting for TTL expiry.
- Every cookie-authenticated state-changing request (`POST`, `PUT`, `PATCH`, `DELETE`) requires an `X-CSRF-Token` header whose SHA-256 digest matches the active session's stored `csrf_token_hash` (compared with `hmac.compare_digest`). Unauthenticated auth mutations (`/auth/register`, `/auth/login`) validate the `Origin` header against explicit `CORS_ORIGINS` when present.
- Auth rate limiting uses an in-memory sliding-window limiter suitable for single-process local deployment. Multi-process deployments must move rate-limit state to a shared store.

### 2. Multi-Tenant Workspace Isolation & Composite Foreign Keys

- Every workspace resource is scoped to `workspace_id`, verified through the caller's `memberships` row (`owner` > `editor` > `viewer`).
- Non-members receive `404 Not Found` on workspace- and resource-ID lookups to avoid cross-tenant existence disclosure; members with insufficient role receive `403 Forbidden`.
- `meetings` exposes a unique constraint `(id, workspace_id)` referenced by composite foreign keys from `audio_assets` and `processing_jobs`, making cross-workspace row linkage impossible at the database level.

### 3. Secure Local Audio Storage & HTTP Range Playback

- Uploaded audio files are written outside the public web root under `<STORAGE_DIR>/<workspace_uuid>/<asset_uuid>` with `0700` directory and `0600` file permissions.
- Server-side validation checks both the allowlisted extension and file magic bytes (`WAV`, `MP3`, `M4A/MP4`, `OGG`, `FLAC`, `WebM`) plus incremental streaming byte size against `AUDIO_MAX_UPLOAD_BYTES` (and workspace storage quota).
- Canonical path containment (`Path.resolve().is_relative_to(base_dir.resolve())`) blocks path traversal and symlink escapes.
- Internal `storage_key` values and filesystem paths are never returned in API responses.
- Playback streams through an authenticated, workspace-authorized endpoint supporting HTTP `Range` (`206 Partial Content` / `416 Range Not Satisfiable`) with `X-Content-Type-Options: nosniff` and `Cache-Control: private, no-store`.

### 4. Durable PostgreSQL Job Queue Foundation

- `processing_jobs` implements the queue foundation only (no transcription worker or FFmpeg/TinyASR/Ollama integration yet).
- Guarantees: `(workspace_id, idempotency_key)` uniqueness, explicit `ALLOWED_JOB_TRANSITIONS` state machine, atomic lease acquisition via `SELECT ... FOR UPDATE SKIP LOCKED`, owner-checked heartbeats, retry backoff metadata (`available_at`, `attempt`, `max_attempts`), and stale-lease recovery.

### 5. Evidence-Reference Schema Correction (Explicitly Deferred)

The Phase 0 technical blueprint sketched an `evidence_references` table with polymorphic `target_type` / `target_id` columns. Because those columns cannot carry PostgreSQL foreign-key constraints, **no `evidence_references` table is created in Phase 1** (AI extraction is out of scope for Phase 1).

When AI extraction is implemented in Phase 3, evidence references must use a **relationally enforceable** design — specifically:
- Either dedicated join tables (`decision_evidence`, `action_item_evidence`, `summary_evidence`), **or**
- Separate nullable FK columns (`decision_id`, `action_item_id`, `extraction_run_id`) with an exclusive-arc `CHECK` constraint enforcing `num_nonnulls(decision_id, action_item_id, extraction_run_id) = 1`.

Either design eliminates dangling references via PostgreSQL `ON DELETE CASCADE` constraints.
