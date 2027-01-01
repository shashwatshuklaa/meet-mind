# MeetMind — Technical Architecture Blueprint (Phase 0 Final)

- **Milestone:** 0B.7 — Final Architecture & Technical Readiness Review
- **Date:** 2027-01-01
- **Status:** Proposed for Phase 1 approval (architecture & planning only — **no production implementation yet**)
- **Baseline Foundation:** [ADR 0001](../adr/0001-initial-architecture.md) (Milestone 0A, commit `9f4a081`)
- **Supporting Research (preserved unchanged):**
  - [0b-local-ai-feasibility.md](../benchmarks/0b-local-ai-feasibility.md)
  - [0b1-tinyasr-integration-reliability.md](../benchmarks/0b1-tinyasr-integration-reliability.md)
  - [0b2-ai-reliability-safety.md](../benchmarks/0b2-ai-reliability-safety.md)
  - [0b3-verifier-hardening-regression.md](../benchmarks/0b3-verifier-hardening-regression.md)
  - [0b4-extraction-quality-adversarial-robustness.md](../benchmarks/0b4-extraction-quality-adversarial-robustness.md)
  - [0b5-two-pass-extraction-quality.md](../benchmarks/0b5-two-pass-extraction-quality.md)
  - [0b5-1-two-pass-security-closure.md](../benchmarks/0b5-1-two-pass-security-closure.md)
  - [0b6-real-world-audio-validation.md](../benchmarks/0b6-real-world-audio-validation.md)

> [!IMPORTANT]
> Benchmark PoC scripts in scratch directories are **research prototypes, not production code**. This blueprint converts verified Phase 0 evidence into a production-ready modular-monolith design while keeping every unresolved limitation explicit.

---

## 1. High-Level System Architecture

MeetMind retains the **modular monolith** architecture established in ADR 0001: **no microservices, no Redis/Celery/RabbitMQ, and no separate vector database**.

```mermaid
flowchart LR
  UI["React 19 + TS Frontend\n(editorial workspace,\naudio + transcript review)"] -->|HTTPS / REST + cookies| API["FastAPI Backend\n(AuthN/AuthZ, upload,\nCRUD, hybrid search)"]
  API --> DB[("PostgreSQL 16 + pgvector\n(relational + FTS tsvector\n+ vector(768) + job queue)")]
  API --> FS["Local Audio Store\n(UUID keys, outside web root,\nmode 0700)"]
  DB <-->|FOR UPDATE SKIP LOCKED| W["Single Sequential AI Worker\n(1 AI stage at a time)"]
  W --> FS
  W --> FF["FFmpeg 7.x\n(probe, stereo check,\n16kHz mono + dynaudnorm)"]
  FF --> ASR["TinyASR C API v10\n(subprocess ctypes wrapper,\nApache-2.0, ~352–395 MiB)"]
  W --> OL["Ollama 0.40+ (127.0.0.1)\nqwen2.5:1.5b (2-pass + keep_alive=0)\nnomic-embed-text (batch=16 + keep_alive=0)"]
  W --> VER["Deterministic Verifier\n(pure Python, zero LLM calls,\nturn-ID evidence resolution)"]
```

### Component Responsibilities

| # | Component | Responsibility | Key Constraint / Design Choice |
|---|---|---|---|
| 1 | **React 19 + TypeScript frontend** | Editorial workspace (deep charcoal chrome, warm ivory surfaces), upload UI, synced audio player, editable transcript, speaker relabeling, draft review (`Approve / Edit / Dismiss`), overlap & verification badges, search. | Zero remote CDN font dependency; displays `ai_draft` banners and hides/redacts `SUMMARY_TAINTED` text by default. |
| 2 | **FastAPI backend** | AuthN/AuthZ, workspace scoping, multipart audio streaming upload, REST APIs (`/api/v1/*`), hybrid search, audit logging, job enqueueing/cancellation. | Never runs FFmpeg, TinyASR, or Ollama on request threads; strict Pydantic v2 validation (`extra="forbid"`). |
| 3 | **PostgreSQL 16 + `pgvector`** | Single store for relational records, durable job queue, full-text search (`tsvector` + GIN), and `vector(768)` HNSW embeddings. | `mem_limit: 512m`, conservative tuning from `compose.yaml` (`shared_buffers=128MB`, `max_connections=25`). |
| 4 | **AuthN & AuthZ** | Local user accounts (Argon2id password hashing), `HttpOnly; SameSite=Lax` signed/opaque DB sessions (or short-lived JWT + revocable refresh), RBAC per workspace (`owner`, `editor`, `viewer`). | Every query strictly scoped by `workspace_id`; single-user local mode still enforces auth cleanly. |
| 5 | **Meeting & participant mgmt** | Create/edit/archive/delete meetings, manage expected participants (also feeds TinyASR `context` biasing in v10!), meeting date/timezone/language metadata. | Soft-delete or immediate hard-delete purging audio files + embeddings + derived records. |
| 6 | **Audio upload & storage** | Streamed upload to server-generated UUID path under `STORAGE_DIR` (outside static web root), SHA-256 checksum, magic-byte/FFprobe validation, quota enforcement. | Never trust client filename, extension, or `Content-Type`; reject path traversal and corrupt/non-audio files. |
| 7 | **FFmpeg preprocessing** | Probes container/streams, detects dual-channel stereo speaker separation, converts to `16 kHz pcm_s16le` WAV with **`dynaudnorm=f=150:g=15:p=0.90`** (measured `-3.0 to -3.4 pts` WER improvement in `~0.2 s` in 0B.6!). | Timeout-bounded subprocess (`shell=False`, strict argv list, `-protocol_whitelist file`). |
| 8 | **TinyASR transcription** | Official Apache-2.0 `dkaraush/tinyasr` C API v10 (`libtinyasr.so`) invoked via `ctypes` **inside an isolated worker subprocess** (`threads=2`, word timestamps + Silero VAD v6.3). | Subprocess crash isolation; single language code per call (v10 API rule); optional `tinyasr_file_set_context` biasing w/ meeting title + attendee names. **No GPL PyPI wrapper.** |
| 9 | **Speaker assignment & correction** | MVP: manual speaker labels + editable participant mapping + pause/piece-based turn breaks + **`overlap` badge** where confidence is ambiguous (or separate L/R labels for split stereo). | Original ASR output retained immutably; corrections stored as versioned user edits. Auto-diarization (`sherpa-onnx`) deferred post-MVP. |
| 10 | **Durable background worker** | Single-process Python worker polling `processing_jobs` via `SELECT ... FOR UPDATE SKIP LOCKED` with lease expiry, heartbeat, retry/backoff, cancellation checks, and startup crash recovery. | **One AI stage at a time** across the entire host to guarantee 8 GB RAM safety. |
| 11 | **Two-pass LLM extraction** | Sequential Ollama `qwen2.5:1.5b` (`2P_v3_zeroshot`, `temperature=0.0`, **`repeat_penalty=1.15`**, `num_ctx=3072`, **~60–75 s overlapping chunks**): Pass 1 (summary, decisions, proposals, contradictions, open questions) and Pass 2 (action items with `"NONE"` sentinel schema). | **Turn-ID citation contract** (`evidence_turn_ids: list[int]`) replaces free-form quote copying; Pass 2 never reads Pass 1 output; **`keep_alive: 0`** immediately after extraction stage! |
| 12 | **Deterministic verification** | Production port of `verifier_0b5_1` (zero LLM calls, pure stdlib, ~5–20 ms/chunk): delimiter sanitization, turn-ID resolution, Unicode confusable folding, Base64/Hex/ROT13 scanning, split-turn detection, exfiltration (incl. combined text+quote), destructive command blocking, owner/deadline word-boundary checks, `PD`/`CD` boundary rules, summary taint propagation, conservative lossless cross-pass dedup. | All outputs default to `approval_state = "draft_pending_human_approval"`, `executable = False`, `auto_executable_actions = 0`. |
| 13 | **Human approval & editing** | Review workflow (`Approve`, `Edit`, `Dismiss`, `Convert Decision↔Action`, `Assign Owner`, `Set Deadline`) tied to clickable timestamped audio playback and highlighted transcript turns. | Tainted summaries (`SUMMARY_TAINTED`) collapsed/redacted behind an explicit warning toggle; rejected security items remain visible only in an audit panel. |
| 14 | **Semantic & FTS search** | `nomic-embed-text:latest` (`768`-dim, `batch=16`, `search_document:` / `search_query:` prefixes, `keep_alive: 0`) + PostgreSQL `tsvector` FTS fused via **Reciprocal Rank Fusion (RRF)** inside a single SQL query. | Do **not** rely on fixed cosine threshold (0B measured `0.37–0.65` unrelated floor!). Workspace-scoped before ranking. |
| 15 | **Monitoring, logging & errors** | Structured JSON logs with `request_id` / `job_id` / `meeting_id` correlation (never logging raw audio bytes, secrets, or full transcripts by default), per-stage latency/RSS metrics, explicit failure codes, and `/api/v1/health/{live,ready}` + worker heartbeat check. | Redact credentials/tokens; surface actionable user-friendly messages on failure (e.g., quiet mic, corrupt audio, Ollama unreachable). |

---

## 2. Processing Lifecycle & Failure Handling

```mermaid
stateDiagram-v2
  [*] --> uploaded: Upload validated & checksummed
  uploaded --> normalizing: Worker claims lease
  normalizing --> transcribing: 16kHz WAV (+ dynaudnorm) ready
  transcribing --> awaiting_speakers: TinyASR words & turns stored
  awaiting_speakers --> extracting: User confirms/skips speakers (or auto-proceed)
  extracting --> verifying: P1 + P2 JSON parsed (per 60–75s chunk)
  verifying --> in_review: All fields verified & deduped
  in_review --> published: User approves/publishes report
  normalizing --> failed: FFmpeg error / timeout
  transcribing --> failed: TinyASR crash / bad audio
  extracting --> failed: Ollama down / repeated JSON failure
  failed --> normalizing: Manual retry (from last checkpoint)
  failed --> transcribing: Resume checkpoint
  failed --> extracting: Resume checkpoint
  uploaded --> cancelled: User cancels
  normalizing --> cancelled: User cancels
  transcribing --> cancelled: User cancels
  extracting --> cancelled: User cancels
```

### Operational Guarantees

- **Job States:** `queued`, `leased`, `running`, `awaiting_user` (optional pause before extraction for manual speaker relabeling), `completed`, `partial_completed` (e.g., 10/12 chunks extracted, 2 failed cleanly with warning), `failed`, `cancelled`.
- **Stage Checkpointing & Partial Completion:** Each completed stage persists immutable artifacts (`normalized_audio_path`, `transcript_id`, per-chunk `extraction_runs` row). If chunk 9 of 12 fails, chunks 1–8 and 10–12 remain intact and reviewable, marked `partial_completed` with an explicit retry button for failed chunks only.
- **Worker Leasing & Crash Recovery:** Each job stores `lease_owner`, `lease_expires_at` (e.g., `now() + 120s`), and `heartbeat_at` (updated every 15–30 s). On worker startup, any job stuck in `leased`/`running` with an expired lease is reclaimed cleanly (checking existing stage checkpoints so completed work is skipped!).
- **Retry Behavior & Backoff:** Transient errors (Ollama temporarily busy/restarting, DB connection blip) retry up to `max_attempts=3` with exponential backoff (`15 s`, `60 s`, `180 s`). Permanent errors (corrupt audio, unsupported codec, exceeding duration/size cap, repeated invalid JSON after 2 bounded retries) transition straight to `failed` with structured `error_code` and `error_detail`.
- **Idempotency:** Uploads deduplicate per workspace via `(workspace_id, sha256_checksum)` if desired (or unique `idempotency_key` header). Re-running extraction creates a new versioned `extraction_run_id` rather than overwriting user-approved edits!
- **Cancellation:** API sets `cancel_requested_at = now()` on the job row; worker checks cancellation between stages and between extraction chunks, terminates active FFmpeg/TinyASR subprocesses cleanly, and triggers Ollama `keep_alive: 0` unload.

---

## 3. Explicit Resolution of Phase 0 Research Findings

| Research Finding (Evidence) | Status in Architecture | Concrete Architectural Handling (Honest!) |
|---|---|---|
| **TinyASR real-world WER (`28–32%` headset, `39–43%` distant, filler-stripped, 0B.6)** | **Mitigated, NOT solved** | Add FFmpeg `dynaudnorm` (`-3.0 to -3.4 pts` WER in `0.2 s`), optional `context` biasing w/ meeting title + attendee names, editable transcript UI linked to audio playback, and honest accuracy notice. |
| **Negation survival (`52.4–64.3%`, 0B.6)** | **Partially mitigated, NOT solved** | Flag quiet/distant audio warnings; show original audio timestamps next to every decision/action so reviewers verify negation directly by listening. Never trust extracted polarity blindly. |
| **Overlapping speech (`32.9–45.8%` overlap recall; `3.7–12.1%` words, 0B.6)** | **Mitigated in UX, NOT solved in ASR** | Support stereo split when channels hold separate speakers; flag overlap segments in UX (`"Multiple speakers / possible dropped words"`). Full overlap separation requires future multi-channel/diarization tech. |
| **Stereo-channel preservation (0B.6)** | **Designed** | FFprobe inspects channels + measures RMS/cross-correlation; if independent L/R speakers detected, transcribe each channel separately and merge chronologically with `Speaker Left` / `Speaker Right`. Downmix only when correlated or mono. |
| **60–75 s extraction chunks (0B.6)** | **Designed** | Chunk speaker-attributed transcripts into **~60–75 s windows (~150–250 words)** with 1-turn overlap at boundaries, keeping prompt size compact and preventing Pass 2 overload. |
| **Turn-ID-based evidence citations (0B.6)** | **Designed (solves quote-stitching rejections!)** | Assign sequential `turn_index` (`0, 1, 2...`) to every transcript segment. LLM outputs `evidence_turn_ids: list[int]` instead of re-typing quotes. Backend resolves exact verbatim quotes/timestamps deterministically from PostgreSQL (`0%` quote-stitching errors, `100%` honest provenance!). |
| **Two-pass JSON truncation (0B.6: `6/7` failed → `7/7` valid)** | **Mitigated** | Set `repeat_penalty=1.15`, `num_ctx=3072`, `num_predict_p1=1280`, `num_predict_p2=1024`, ~60–75 s chunks, plus 1 bounded retry on JSON/Pydantic failure before marking chunk `failed`. |
| **Prompt-injection containment (0B.2–0B.6)** | **Mitigated for tested classes, NOT universally solved** | Delimiter neutralization + untrusted-data framing + zero tool execution + full `verifier_0b5_1` (encoding/homoglyph/ASR/split-turn/combined-exfil/summary-taint). Untested attack classes (multi-layer encodings, novel metaphors, non-Cyrillic/Greek homoglyphs) remain open risks mitigated by `executable=False` + human review. |
| **Human-review requirement (0B.2–0B.6)** | **Enforced structurally** | `approval_state = "draft_pending_human_approval"`, `executable = False`, `human_review_required = True`, `auto_executable_actions = 0`. Tainted summaries collapsed behind warning. |
| **Ollama `keep_alive: 0` (0B, 0B.6)** | **Required** | Send `keep_alive: 0` immediately after extraction completes (or cancels/fails) and again after `nomic-embed-text` batching so models never overlap on 8 GB hosts. |
| **Memory growth across repeated inference (0B.6: `1,187.8 → 1,662.1 MiB`, `+474 MiB`)** | **Mitigated** | Unload (`keep_alive: 0`) between meetings (and optionally every *N* chunks if RSS exceeds a configured threshold), plus monitor runner RSS in worker telemetry. |
| **Unvalidated older Core i5 hardware (0B–0B.6)** | **UNRESOLVED (open risk)** | All measurements ran on Core 7 240H (`avx_vnni`). Must run a short baseline check on target Core i5 hardware before publishing latency SLAs. |

---

## 4. Data Architecture (PostgreSQL 16 + `pgvector`)

Minimal, normalized schema avoiding unnecessary tables. **No migrations executed in Phase 0.**

| Entity (`table`) | Purpose & Key Columns | Key Relationships |
|---|---|---|
| `users` | AuthN identity (`id`, `email` unique, `password_hash`, `display_name`, `created_at`, `disabled_at`). | 1:N `memberships`, `sessions` |
| `workspaces` | Tenant isolation boundary (`id`, `name`, `slug`, `storage_quota_bytes`, `created_at`). | 1:N `memberships`, `meetings` |
| `memberships` | RBAC binding (`workspace_id`, `user_id`, `role`: `owner\|editor\|viewer`). PK `(workspace_id, user_id)`. | Links `users` ↔ `workspaces` |
| `meetings` | Meeting metadata (`id`, `workspace_id`, `title`, `language`, `recorded_at`, `duration_s`, `status`, `created_by`, `deleted_at`). | 1:N `participants`, `audio_assets`, `transcripts`, `speakers`, `extraction_runs`, `processing_jobs` |
| `participants` | Expected attendees (`id`, `meeting_id`, `display_name`, `role_label`). Feeds TinyASR context biasing & UI owner dropdowns. | N:1 `meetings`; optional 1:1 `speakers` |
| `audio_assets` | Original & normalized audio (`id`, `meeting_id`, `kind`: `original\|normalized_mono\|normalized_ch0\|normalized_ch1`, `storage_key`, `sha256`, `mime_type`, `sample_rate`, `channels`, `rms_dbfs`, `size_bytes`, `expires_at`). | N:1 `meetings` |
| `transcripts` | Versioned transcript (`id`, `meeting_id`, `version`, `source`: `tinyasr\|user_edited`, `language`, `model_version`, `is_active`, `created_by`). Immutable ASR v1 preserved! | N:1 `meetings`; 1:N `transcript_segments` |
| `transcript_segments` | Ordered turn/chunk unit (`id`, `transcript_id`, `turn_index`, `start_ms`, `end_ms`, `raw_text`, `display_text`, `is_overlap`, `channel`, `embedding vector(768)` nullable, `search_vector tsvector` generated). Indexed: `(transcript_id, turn_index)`, HNSW `vector_cosine_ops`, GIN `search_vector`. | N:1 `transcripts`; 1:N `speaker_assignments`, `evidence_references` |
| `speakers` | Detected/manual speaker labels (`id`, `meeting_id`, `label`, `participant_id` nullable, `color_token`). | N:1 `meetings`, optional N:1 `participants` |
| `speaker_assignments` | Assigns a speaker to a segment (`id`, `segment_id`, `speaker_id`, `source`: `auto_channel\|manual`, `assigned_by`, `assigned_at`). | Links `transcript_segments` ↔ `speakers` |
| `extraction_runs` | Versioned AI extraction run (`id`, `meeting_id`, `transcript_id`, `chunk_index`, `model_name`, `prompt_version`, `summary_text`, `summary_status`, `summary_flags jsonb`, `contradictions jsonb`, `open_questions jsonb`, `dedup_collapsed jsonb`, `latency_ms`, `peak_rss_mib`, `created_at`). | N:1 `meetings`, `transcripts`; 1:N `decisions`, `action_items` |
| `decisions` | Extracted & edited decisions (`id`, `extraction_run_id`, `meeting_id`, `kind`: `confirmed\|proposed`, `statement`, `verification_status`, `flags jsonb`, `approval_state`, `edited_by`, `deleted_at`). | N:1 `extraction_runs`, `meetings`; 1:N `evidence_references`, `review_records` |
| `action_items` | Extracted & edited action items (`id`, `extraction_run_id`, `meeting_id`, `task`, `owner_participant_id` nullable, `owner_raw_text`, `deadline_raw_text`, `assignment_status`, `verification_status`, `flags jsonb`, `approval_state`, `executable` default `false` CHECK `executable = false`!). | N:1 `extraction_runs`, `meetings`; 1:N `evidence_references`, `review_records` |
| `evidence_references` | Normalized turn-ID provenance (`id`, `target_type`: `decision\|action_item\|summary\|contradiction`, `target_id`, `segment_id`, `quote_snapshot`, `char_start`, `char_end`). | N:1 `transcript_segments` |
| `review_records` | Immutable human approval/edit history (`id`, `workspace_id`, `target_type`, `target_id`, `action`: `approve\|edit\|dismiss\|reopen`, `actor_id`, `previous_state jsonb`, `new_state jsonb`, `created_at`). | N:1 `users`, `workspaces` |
| `processing_jobs` | Durable sequential queue (`id`, `workspace_id`, `meeting_id`, `stage`, `status`, `attempt`, `max_attempts`, `lease_owner`, `lease_expires_at`, `heartbeat_at`, `cancel_requested_at`, `checkpoint jsonb`, `error_code`, `error_detail`, `created_at`, `updated_at`). Partial index on `(status, created_at)`. | N:1 `meetings`, `workspaces` |
| `audit_events` | Security & privacy audit log (`id`, `workspace_id`, `actor_id`, `event_type`, `resource_type`, `resource_id`, `metadata jsonb`, `created_at`). Never stores raw secrets/audio/full transcript text. | N:1 `workspaces` |

*(Optional `sessions` table if using opaque server-side sessions instead of stateless JWTs — recommended for instant logout/revocation!)*

---

## 5. REST API Boundaries (`/api/v1/`)

All endpoints (except `/auth/*` and `/health/*`) require authentication and enforce `workspace_id` membership. Pagination uses cursor/offset (`limit <= 100`, default `25`). Errors return RFC 7807-style JSON: `{"error": {"code": "...", "message": "...", "request_id": "...", "details": [...]}}`.

| Domain | Endpoints | AuthZ / Limits / Notes |
|---|---|---|
| **Health** | `GET /health/live`, `GET /health/ready` | Public (existing); ready checks DB + `pgvector` (+ optional worker heartbeat). |
| **Auth** | `POST /auth/register`, `POST /auth/login`, `POST /auth/logout`, `GET /auth/me` | Rate-limited; Argon2id; `HttpOnly; SameSite=Lax` cookie; CSRF protection for cookie-auth mutating calls. |
| **Meetings** | `POST /meetings`, `GET /meetings`, `GET /meetings/{id}`, `PATCH /meetings/{id}`, `DELETE /meetings/{id}` | `viewer` read; `editor`/`owner` write; `owner` hard-delete (purges files + DB + embeddings). |
| **Participants** | `POST /meetings/{id}/participants`, `PATCH /meetings/{id}/participants/{pid}`, `DELETE /meetings/{id}/participants/{pid}` | `editor`+; updates dropdown options and future ASR context biasing. |
| **Audio Upload** | `POST /meetings/{id}/audio` (`multipart/form-data`), `GET /meetings/{id}/audio/{asset_id}` (HTTP `Range` streaming!) | `editor`+; max size default `200 MiB` (configurable), max duration `120 min`, magic-byte + FFprobe check, UUID storage path, enqueues `processing_job`. |
| **Jobs & Status** | `GET /meetings/{id}/jobs`, `GET /jobs/{job_id}`, `POST /jobs/{job_id}/retry`, `POST /jobs/{job_id}/cancel` | `viewer` read; `editor`+ retry/cancel. Reports per-stage progress + `partial_completed` chunk counts. |
| **Transcript** | `GET /meetings/{id}/transcript` (`?version=`), `PATCH /meetings/{id}/transcript/segments/{seg_id}` | `editor`+ edit creates/updates `user_edited` version while keeping original `tinyasr` v1 immutable! |
| **Speakers** | `GET /meetings/{id}/speakers`, `POST /meetings/{id}/speakers`, `PATCH /meetings/{id}/speakers/{sid}`, `PUT /meetings/{id}/segments/{seg_id}/speaker` | `editor`+; supports bulk-relabel (`Speaker A` → `Maya`). |
| **Intelligence** | `POST /meetings/{id}/extract` (re-run), `GET /meetings/{id}/intelligence` (`?run_id=`), `POST /meetings/{id}/publish` | Returns summary (with `summary_status`/`summary_flags`), decisions, action items, evidence spans, contradictions, open questions, `dedup_collapsed`. `publish` requires explicit user confirmation. |
| **Decisions Review** | `PATCH /decisions/{id}`, `POST /decisions/{id}/review` (`approve\|edit\|dismiss\|reopen`) | `editor`+; writes immutable `review_records` row. |
| **Actions Review** | `PATCH /action-items/{id}`, `POST /action-items/{id}/review` (`approve\|edit\|dismiss\|reopen`) | `editor`+; `executable` always server-locked `false`. |
| **Search** | `GET /search?q=...&mode=hybrid\|fts\|semantic&meeting_id=&limit=` | Workspace-scoped RRF fusion (`pgvector` cosine + `tsvector` rank); returns highlighted snippets + `segment_id` + `start_ms`. |

---

## 6. Security, Privacy & Governance Requirements

1. **AuthN & AuthZ:** Argon2id password hashing, constant-time comparisons, revocable DB sessions (`HttpOnly`, `SameSite=Lax`, `Secure` in HTTPS), strict RBAC (`owner`/`editor`/`viewer`), explicit CORS (no wildcards — already enforced in `app/core/config.py`).
2. **Tenant Isolation:** Every non-health query filters explicitly by `workspace_id` derived from verified membership (never from untrusted request body); verify audio `Range` downloads check ownership before opening any file descriptor.
3. **Upload & Storage Safety:** Stream uploads with byte counter, allowlist codecs (`wav, mp3, m4a, ogg, flac, webm`), validate magic bytes + FFprobe stream headers (reject images/executables/zip-bombs/zero-duration/excessive duration), store outside web root as `<storage_dir>/<workspace_id>/<uuid>`, mode `0700`/`0600`, canonicalize paths (`Path.resolve()` prefix check against traversal).
4. **Subprocess Safety:** Always invoke `ffmpeg` / `ffprobe` / TinyASR worker with `shell=False`, explicit argv lists, `-protocol_whitelist file`, memory/time caps, and non-root container/user.
5. **Secret Management:** All secrets via environment / `.env` (`SecretStr`), never logged, never committed, rotation runbook documented.
6. **Prompt-Injection Containment & Evidence Grounding:** Treat all transcripts as untrusted data; sanitize boundary delimiters; run `verifier_0b5_1` on **every** extracted field; resolve evidence via deterministic `turn_ids`; collapse/redact `SUMMARY_TAINTED` text in UI; zero automatic tool/email/webhook/DB-write execution (`CHECK (executable = false)` at DB level!).
7. **Audit Logging, Retention & Deletion:** Log auth events, uploads, deletions, exports, and human approvals in `audit_events`. Configurable audio retention (e.g., auto-purge raw original WAV after *N* days while keeping transcript if user enables it). `DELETE /meetings/{id}` performs complete cascade delete of DB rows, embeddings, audio files, and cached chunks.

---

## 7. Deployment Architecture ($0 Additional Spend)

> [!WARNING]
> **Critical reality check:** Free-tier hosted platforms (Render/Fly/Vercel/Supabase free tiers) **cannot** reliably run local CPU AI inference (`qwen2.5:1.5b` ~1.2–1.6 GiB RAM + TinyASR ~352–395 MiB + `nomic-embed-text` ~297 MiB + CPU time). Do **not** assume free cloud hosts can run MeetMind's AI worker.

| Layer | Local Development / Primary Self-Hosted ($0) | Practical Free-Tier Hybrid Path ($0, Optional) |
|---|---|---|
| **Frontend (React + Vite)** | Local Vite dev (`127.0.0.1:5173`) or static build | Cloudflare Pages / Netlify / GitHub Pages free tier (HTTPS static assets) |
| **Backend (FastAPI)** | Local `uvicorn` (`127.0.0.1:8000`) | Local host (recommended for privacy + audio locality) — *free cloud API tiers sleep & lack disk/RAM for audio* |
| **PostgreSQL 16 + `pgvector`** | Docker Compose (`mem_limit: 512m`, `127.0.0.1:5432`) | Local Docker (recommended) or Neon/Supabase free tier (*watch 500 MB storage cap for embeddings*) |
| **AI Worker (FFmpeg + TinyASR + Ollama)** | **Local Debian 13 CPU-only host** (sequential, `keep_alive: 0`) | **Must run on local machine / self-hosted box** (no free cloud tier sustains 2 GB RAM CPU LLM inference) |
| **Audio Storage** | Local SSD (`./storage`, mode `0700`; ~2 MB/min raw 16 kHz mono WAV → **~120 MB/hr**) | Local SSD only (avoid uploading sensitive private audio to free cloud object stores) |

- **Expected compute budget (Core 7 240H measured; older Core i5 slower — Estimate):**
  - 15-min meeting: `~0.2 s` FFmpeg + `~25 s` TinyASR + `~3.5–5.5 min` 2-pass Qwen (12× 75 s chunks) + `~5 s` embeddings = **~4–6 min async total** (`~1.25–1.62 GiB` peak RAM sequentially).

---

## 8. Implementation Roadmap (Vertical-Slice First)

| Milestone | Objective & Scope | Key Deliverables / Files | Acceptance Criteria & Tests | Key Risks |
|---|---|---|---|---|
| **1. Core Domain, Auth & Vertical Slice** | AuthN/AuthZ, workspace-scoped DB schema + Alembic migration, meetings/participants CRUD, secure audio upload + `Range` playback, durable job queue shell. | `app/models/*`, `alembic/versions/*_core_schema.py`, `app/api/routes/{auth,meetings,audio,jobs}.py`, `app/services/storage.py`, `app/worker/runner.py`, basic React upload/list views. | Users register/login, create meeting, upload WAV (magic-byte validated, path-safe), play audio; cross-tenant tests return 404/403; restart recovers stale leases. | Auth/CSRF bugs, upload validation edge cases. |
| **2. Preprocessing, TinyASR & Speaker UI** | FFmpeg probe + stereo split + `dynaudnorm`, official TinyASR C API v10 subprocess provider (`libtinyasr.so`), immutable transcript v1, manual speaker assignment + overlap badges + transcript editor. | `app/providers/transcription/tinyasr.py`, `app/services/audio.py`, transcript & speaker API routes, synced audio+transcript React editor. | Real audio transcribes end-to-end async; stereo L/R stays separated; crash in TinyASR subprocess fails job cleanly without crashing API; edits preserve v1 ASR. | Build packaging of `libtinyasr.so`, container permissions, PTS jitter. |
| **3. Two-Pass Extraction, Turn-ID Verifier & Review UX** | Ollama provider (`keep_alive: 0`, `repeat_penalty=1.15`, 60–75 s chunks), turn-ID citation schema, production port of `verifier_0b5_1`, lossless dedup, draft review UX (`Approve/Edit/Dismiss`, tainted summary redaction). | `app/providers/llm/ollama.py`, `app/services/extraction.py`, `app/services/verifier.py`, review routes, editorial review panel UI. | Ported **64/64** verifier tests pass + turn-ID citation unit tests; DB CHECK enforces `executable=false`; `ollama ps` empty post-job; AMI sample produces reviewable drafts. | 1.5B extraction noise, RSS creep across chunks, Core i5 latency. |
| **4. Hybrid Search & Privacy Hardening** | `nomic-embed-text` batch=16 chunk embedder (`keep_alive: 0`), `pgvector` HNSW + `tsvector` GIN RRF search, audit log panel, retention & full cascade delete, structured telemetry. | `app/providers/embedding/ollama.py`, `app/services/search.py`, `/api/v1/search`, deletion/retention job, security checklist tests. | Workspace-isolated RRF search returns timestamped hits; `DELETE /meetings/{id}` purges DB + disk + embeddings; no secrets/transcripts leaked in logs. | Search ranking quality on noisy ASR text, HNSW RAM overhead on 8 GB. |
| **5. Hardening & Optional Post-MVP** | Real Core i5 benchmark, end-to-end Playwright tests, optional `sherpa-onnx` diarization spike, optional swappable larger LLM (`qwen2.5:3b`+) for >8 GB users. | Bench report, E2E test suite, packaging docs (`infra/`). | Target Core i5 latency/RAM measured honestly; all CI gates green. | Older CPU throughput, `.onnx` model licensing. |

---

## 9. Final Phase 0 Readiness Assessment

| Component | Classification | Summary / Blocker Note |
|---|---|---|
| Modular monolith + FastAPI + React 19/TS | **Ready for implementation** | Foundation verified in Milestone 0A (`compose.yaml`, health checks, tokens). |
| PostgreSQL 16 + `pgvector` + FTS + job table | **Ready for implementation** | Single store, `512m` cap, `vector(768)` verified in 0B. |
| `nomic-embed-text:latest` embeddings | **Ready for implementation** | Deterministic, `297 MiB` RSS, `3/3` retrieval in 0B; use RRF not fixed threshold. |
| Deterministic verifier (`verifier_0b5_1`) + turn-ID citations | **Ready for implementation** | `64/64` tests pass; upgrade quote copying → `evidence_turn_ids` in Phase 1. |
| Official TinyASR C API v10 + FFmpeg `dynaudnorm` | **Ready with documented limitations** | Fast (`37–53×` RT), `352–395 MiB`, Apache-2.0; high real-world WER (`28–43%`), overlap drops (`33–46%`), negation loss (`52–64%`). |
| Manual speaker assignment + overlap badge | **Ready with documented limitations** | Covers `86–95%` clean single-speaker words; `3.7–12.1%` overlap remains ambiguous. |
| `qwen2.5:1.5b` two-pass (`2P_v3_zeroshot`) | **Ready with documented limitations** | Draft assistant ONLY; requires `repeat_penalty=1.15`, ~60–75 s chunks, turn-ID citations, `keep_alive: 0`, and mandatory human review. |
| Older Core i5 performance profile | **Requires further research** | Must measure on actual target hardware (only Core 7 240H tested so far). |
| Automated diarization (`sherpa-onnx`) | **Requires further research** | Unbenchmarked; verify individual `.onnx` licenses before adopting post-MVP. |
| Unofficial PyPI `tinyasr==0.2.0` (`GPL-3.0-or-later`) | **Not recommended** | Copyleft exposure, redundant PyAV dep, pre-v10 snapshot. |
| PyTorch `pyannote-audio` / `whisperX` on 8 GB CPU | **Not recommended** | `2–6 GB` RAM + slow CPU execution; unsafe on 8 GB target. |
| Autonomous / auto-executable AI actions | **Not recommended** | Unsafe — raw `qwen2.5:1.5b` failed `100%` of tested prompt injections without verifier. |
| Free-tier cloud hosting for AI inference | **Not recommended** | Free tiers cannot sustain ~1.2–1.6 GiB RAM CPU LLM + ASR workloads. |

### Pre-Phase-1 Blockers / Decisions Needed from User

1. **Approve this blueprint** (modular monolith, PostgreSQL job queue, turn-ID citation contract, `dynaudnorm`, manual speakers for MVP).
2. **Decide `libtinyasr.so` packaging strategy** for local setup/Docker (compile via Cargo in ~12 s vs. reproducible pinned binary).
3. **Confirm auth mode for MVP** (single-user local auto-setup vs. full multi-user workspaces from Milestone 1 Day 1 — schema supports both cleanly!).
4. *(Optional)* Approve testing a stronger local model (`qwen2.5:3b`) later for machines with >8 GB RAM.
