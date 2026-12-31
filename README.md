# MeetMind

MeetMind is a local-first AI Meeting Intelligence System designed to run on CPU-only hardware with 8 GB RAM and zero paid infrastructure.

This repository currently establishes **Milestone 0A (Project Foundation)** — repository layout, database infrastructure, FastAPI backend shell with health endpoints, editorial React + TypeScript frontend shell, linting, tests, and documentation. Meeting ingestion, transcription, diarization, summarization, search, and analytics are deferred to later milestones.

## Architecture

MeetMind uses a **modular monolith** layout:

```text
MeetMind/
├── backend/              # FastAPI API, SQLAlchemy 2.x, psycopg 3, Alembic, pgvector
├── frontend/             # React 19, TypeScript, Vite, Lucide icons, editorial CSS tokens
├── docs/                 # Architecture decision records (ADRs)
│   └── adr/
│       └── 0001-initial-architecture.md
├── infra/                # Infrastructure notes and future container assets
├── storage/              # Local runtime audio/artifact directory (gitignored)
├── .github/workflows/    # CI workflow definitions
├── compose.yaml          # PostgreSQL + pgvector service (conservative 8 GB tuning)
├── .env.example          # Environment variable template (placeholders only)
└── .gitignore
```

See [`docs/adr/0001-initial-architecture.md`](docs/adr/0001-initial-architecture.md) for architectural rationale and boundaries between established decisions and future milestones.

## Prerequisites

- Debian 13 (or compatible Linux environment)
- Docker & Docker Compose
- Python 3.13 and [`uv`](https://docs.astral.sh/uv/)
- Node.js 22 and npm
- *(Future milestones)* FFmpeg and Ollama (already expected on the target host)

## Environment Configuration

Copy the template to a local `.env` file and set a strong local password for PostgreSQL:

```bash
cp .env.example .env
```

Update `POSTGRES_PASSWORD` and the matching password inside `DATABASE_URL` in `.env`. Never commit `.env` to Git.

| Variable | Purpose |
| --- | --- |
| `APP_NAME`, `APP_ENV`, `APP_DEBUG`, `LOG_LEVEL` | Backend runtime metadata and logging |
| `API_HOST`, `API_PORT` | Backend bind address (defaults to `127.0.0.1:8000`) |
| `CORS_ORIGINS` | Explicit comma-separated frontend origins (wildcards rejected) |
| `POSTGRES_HOST`, `POSTGRES_PORT`, `POSTGRES_DB`, `POSTGRES_USER`, `POSTGRES_PASSWORD` | PostgreSQL container and connection settings |
| `DATABASE_URL` | SQLAlchemy URL using the `postgresql+psycopg://` driver |
| `STORAGE_DIR` | Local path for future audio storage |
| `VITE_API_BASE_URL` | Public backend base URL read by the Vite frontend |

## Database Startup (PostgreSQL + pgvector)

Validate and start PostgreSQL bound strictly to `127.0.0.1`:

```bash
docker compose config
docker compose up -d db
docker compose ps
```

Enable the `pgvector` extension via Alembic:

```bash
cd backend
uv run alembic upgrade head
```

To stop the container while keeping the persistent volume:

```bash
docker compose down
```

## Backend Startup

Install dependencies into an isolated project `.venv`:

```bash
cd backend
uv sync --python /usr/bin/python3.13
```

Run the API server (bound to localhost by default):

```bash
uv run uvicorn app.main:app --host 127.0.0.1 --port 8000 --reload
```

Available health endpoints:

- `GET /api/v1/health/live` — Process liveness check (`200 OK`).
- `GET /api/v1/health/ready` — Database connectivity and `pgvector` status (`200 OK` when connected, `503 Service Unavailable` when unreachable).

## Frontend Startup

```bash
cd frontend
npm install
npm run dev
```

Open `http://127.0.0.1:5173` in a browser. The editorial shell displays live readiness status fetched from the backend API.

## Testing, Linting & Build Commands

### Backend

```bash
cd backend
uv run pytest
uv run ruff check .
uv run ruff format --check .
```

### Frontend

```bash
cd frontend
npm test
npm run typecheck
npm run lint
npm run build
```

### Docker Compose Validation

```bash
docker compose --env-file .env.example config
```
