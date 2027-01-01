# ADR 0004: Phase 3A AI Meeting Intelligence, Turn-ID Verification & Human Review

- **Status:** Accepted (Phase 3A implementation)
- **Date:** 2027-01-01
- **Scope:** Phase 3A — Local Ollama Provider, Two-Pass Extraction, Deterministic Verifier, Relational Evidence Schema, Human Review Workflow
- **Extends:** [ADR 0001](0001-initial-architecture.md), [ADR 0002](0002-phase1-core-domain-auth.md), [ADR 0003](0003-phase2-audio-tinyasr.md)

## Decisions

### 1. Local Ollama Provider (`qwen2.5:1.5b`, Sequential, `keep_alive: 0`)

- MeetMind talks directly to local Ollama (`OLLAMA_BASE_URL`, default `http://127.0.0.1:11434`) using Python stdlib `urllib.request` — zero cloud SDKs and zero external LLM dependencies.
- Structured JSON generation enforces schema-constrained output (`format` JSON schema), `temperature=0.0`, `repeat_penalty=1.15`, `num_ctx=3072`, and `keep_alive: 0`.
- An explicit unload request (`keep_alive: 0`) runs in `finally` after each extraction job to keep memory safe on 8 GB CPU-only hosts.
- All outputs are validated with Pydantic v2 (`extra="forbid"`). Malformed JSON, truncated responses (`done_reason == "length"`), timeouts, and connection errors fail cleanly without crashing the worker or API.

### 2. Two-Pass Extraction with Turn-ID Evidence Citations

- Adopts the benchmark-validated `2P_v3_zeroshot` two-pass design:
  - **Pass 1:** Meeting summary (`overview`, `discussion_topics`, `key_takeaways`, `unresolved_questions`, `key_outcomes`), `confirmed_decisions`, and `proposed_decisions` (explicitly permitting `[]`).
  - **Pass 2:** Action items only (zero-shot, `"NONE"` sentinel schema for `owner`/`deadline`). Pass 2 never reads Pass 1 output.
- Replaces free-form quote copying with **`evidence_turn_ids: list[int]`**, eliminating the multi-turn quote-stitching false rejections observed in Milestone 0B.6. The backend resolves exact verbatim `raw_text` snapshots deterministically from PostgreSQL `transcript_segments`.
- Long transcripts are chunked into bounded windows (`EXTRACTION_CHUNK_MAX_CHARS`, default `2400` chars) with deterministic aggregation and cross-pass verification.

### 3. Deterministic Security & Evidence Verifier (Zero LLM Calls)

- Ports all Milestone 0B.2–0B.5.1 defenses into `app/services/verifier.py`: delimiter sanitization, Unicode confusable/invisible stripping, Base64/Hex/ROT13 scanning, ASR phonetic skeleton scanning, multi-turn split-injection detection, combined claim+evidence exfiltration checks, inflected prompt-injection/destructive action checks, nuanced summary taint propagation (distinguishing benign security discussions, descriptive refusal reports escalated to `needs_review`, and tainted endorsing summaries marked `rejected`), speculative/negated decision checks, bidirectional owner/assignment checks, word-boundary deadline checks, and lossless cross-pass deduplication.
- The verifier does **not** guarantee perfect semantic truth; it is a deterministic containment and review-escalation layer.

### 4. Relationally Enforceable Exclusive-Arc Evidence & Review Schema

- Fulfilling ADR 0002, **no** unenforced polymorphic `target_type`/`target_id` columns are used.
- `evidence_references` and `review_records` use three separate nullable composite tenant FK columns (`summary_id`, `decision_id`, `action_item_id`) referencing `(id, workspace_id)` with PostgreSQL `CHECK (num_nonnulls(summary_id, decision_id, action_item_id) = 1)`.
- `action_items.executable` is locked at the database layer via `CHECK (executable = false)`.
- Rerunning extraction creates a new immutable `extraction_runs` history record and never overwrites or deletes previously human-approved, human-rejected, or human-edited items.
