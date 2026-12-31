# ADR 0001: Initial Architecture Foundation

- **Status:** Accepted
- **Date:** 2026-12-31
- **Scope:** Milestone 0A (Project Foundation)

## Context

MeetMind is a local-first AI Meeting Intelligence System targeting Debian 13 systems with an Intel CPU, 8 GB RAM, no dedicated GPU, and a strict **$0 additional infrastructure budget**. The system must remain simple to operate locally, protect private meeting audio and transcripts, and establish clean boundaries before introducing speech transcription, speaker attribution, LLM summarization, and semantic retrieval.

## Established Decisions (Implemented in Milestone 0A)

### 1. Modular Monolith Architecture

We will build MeetMind as a single repository with clear module boundaries (`backend/`, `frontend/`, `docs/`, `infra/`, `storage/`) rather than microservices.

- **Rationale:** Microservices add network overhead, extra container RAM consumption, and operational complexity with no benefit on a single-host 8 GB RAM budget.
- **Boundary:** The backend separates typed configuration (`app/core/config.py`), logging (`app/core/logging.py`), database connectivity (`app/db/session.py`), and versioned API routes (`app/api/routes/`).

### 2. PostgreSQL + pgvector as the Unified Data Store

We will use PostgreSQL 16 with the `pgvector` extension (`pgvector/pgvector:pg16`) as the sole database engine, managed via SQLAlchemy 2.x, `psycopg` 3, and Alembic.

- **Rationale:** One database handles relational data, full-text search, and vector embeddings without running a second memory-hungry vector database service.
- **Resource Tuning:** Docker Compose caps container memory at `512m` and configures conservative PostgreSQL parameters (`shared_buffers=128MB`, `work_mem=4MB`, `maintenance_work_mem=64MB`, `effective_cache_size=384MB`, `max_connections=25`).
- **Schema Scope:** Milestone 0A enables only the `vector` extension via Alembic migration `20261231_0001`. Meeting tables are intentionally deferred until data modeling and pipeline spikes complete.

### 3. Local-First, $0 Budget Posture

- Services bind to `127.0.0.1` by default.
- CORS origins must be explicit (wildcards are rejected by configuration validation).
- Frontend typography uses local/system font stacks with no runtime reliance on remote font CDNs.
- No paid SaaS, cloud storage, or external AI APIs are required.

### 4. Editorial Visual Direction (Granola-Inspired)

The frontend uses React 19, TypeScript, Vite, Lucide React, and custom CSS design tokens encoding deep charcoal chrome, warm ivory/cream content surfaces, refined serif headings, clean sans-serif body typography, muted amber and beige accents, hairline borders, minimal shadows, and `prefers-reduced-motion` support.

## Architectural Direction Deferred to Later Milestones

The following decisions guide future design but are **not implemented** in Milestone 0A:

### 5. Local-First AI Direction

Future milestones will evaluate and integrate local CPU-only inference using TinyASR (transcription) and Ollama (`qwen2.5:1.5b` for structured extraction/summarization and `nomic-embed-text` for embeddings). Final integration methods and accuracy/latency trade-offs require a dedicated benchmark spike.

### 6. Provider Interface Separation

When AI capabilities are introduced, each concern will sit behind a replaceable interface/protocol:

- **Transcription provider** (e.g., TinyASR wrapper or sidecar)
- **Diarization / speaker attribution provider** (TinyASR does not include built-in diarization)
- **LLM provider** (e.g., Ollama `qwen2.5:1.5b`)
- **Embedding provider** (e.g., Ollama `nomic-embed-text`)

This isolates vendor/model churn and makes testing with deterministic fakes straightforward.

### 7. Serialized AI Processing for 8 GB RAM Safety

Future ingestion jobs will run asynchronously via a durable background worker executing stages **sequentially** (audio normalization → transcription → speaker attribution → summarization/extraction → chunk embedding) rather than concurrently on API request threads. Combined with conservative Ollama keep-alive settings, serialization prevents simultaneous model residency from exhausting 8 GB RAM.

## Consequences

- **Positive:** Minimal baseline RAM footprint, fast local onboarding, clean separation between live infrastructure foundation and unvalidated AI choices.
- **Trade-off:** CPU-only processing latency will require asynchronous job UX and careful memory profiling in subsequent milestones.
