# Phase 3B.6 Benchmark Harness

Reproducible evaluation harness for MeetMind historical meeting search (`nomic-embed-text:latest` + PostgreSQL 16 `tsvector` GIN + `pgvector 1.0.0` HNSW + RRF `k=60`).

## Contents

- `parse_ami.py` — parses AMI Meeting Corpus XML `words/` and `segments/` annotations into MeetMind chunk JSON (`build_search_chunks`).
- `run_bench_3b6.py` — runs real AMI indexing, 21 manually labeled queries (FTS vs. semantic vs. hybrid RRF), stage-by-stage latency, peak `llama-server` RSS sampling, sequential memory stability, correctness checks, separate synthetic multilingual probe, and synthetic scale `EXPLAIN (ANALYZE, BUFFERS)` benchmarks (100 / 1,000 / 5,000 chunks). Cleans up all disposable benchmark users and workspaces in `finally`.
- `verify_report_metrics.py` — independently recomputes all per-query, category, and aggregate metrics from `results/bench_3b6_results.json`.
- `results/bench_3b6_results.json` — preserved raw output from the documented run.

## Dataset Provenance & Licensing

- **Dataset:** AMI Meeting Corpus (`ES2004a`, `IS1009a`, `TS3003a`), University of Edinburgh CSTR.
- **License:** Creative Commons Attribution 4.0 International (`CC BY 4.0`) — https://groups.inf.ed.ac.uk/ami/corpus/license.shtml
- **Source archive:** https://groups.inf.ed.ac.uk/ami/AMICorpusAnnotations/ami_public_manual_1.6.2.zip
- **Git hygiene:** Keep downloaded ZIP, XML, audio, and generated `ami_corpus.json` **outside** the repository (e.g., `/tmp/meetmind-ami`). Never commit AMI source media or raw transcripts.

## Environment Requirements

- PostgreSQL 16 + `pgvector` running and migrated (`alembic upgrade head`). Default Docker container name: `meetmind-db` (`mem_limit: 512m`).
- Local Ollama running with `nomic-embed-text:latest` pulled (`ollama list`).
- Python 3.13 + backend dependencies installed (`cd backend && uv sync --dev`).
- Standard Unix tools (`curl`, `unzip`, `pgrep`, `docker`) for dataset download and memory sampling.

## Reproduction Commands

```bash
# 1. Download & extract ONLY required AMI XML files outside Git
mkdir -p /tmp/meetmind-ami
curl -fL \
  "https://groups.inf.ed.ac.uk/ami/AMICorpusAnnotations/ami_public_manual_1.6.2.zip" \
  -o /tmp/meetmind-ami/ami_public_manual_1.6.2.zip
unzip -q -o /tmp/meetmind-ami/ami_public_manual_1.6.2.zip \
  "words/ES2004a.*" "words/IS1009a.*" "words/TS3003a.*" \
  "segments/ES2004a.*" "segments/IS1009a.*" "segments/TS3003a.*" \
  "abstractive/ES2004a.*" "abstractive/IS1009a.*" "abstractive/TS3003a.*" \
  -d /tmp/meetmind-ami/annotations

# 2. Parse AMI XML into chunk JSON (stored outside Git)
cd backend
uv run python ../docs/benchmarks/3b6/parse_ami.py \
  --annotations-dir /tmp/meetmind-ami/annotations \
  --output /tmp/meetmind-ami/ami_corpus.json

# 3. Export DATABASE_URL (read from your local .env or container — never commit credentials)
export DATABASE_URL="postgresql+psycopg://<USER>:<PASSWORD>@127.0.0.1:5432/<DB>"

# 4. Run full benchmark (writes raw JSON to docs/benchmarks/3b6/results/bench_3b6_results.json)
uv run python ../docs/benchmarks/3b6/run_bench_3b6.py \
  --corpus /tmp/meetmind-ami/ami_corpus.json \
  --output ../docs/benchmarks/3b6/results/bench_3b6_results.json \
  --db-container meetmind-db

# 5. Independently verify metric calculations inside the raw JSON
uv run python ../docs/benchmarks/3b6/verify_report_metrics.py \
  ../docs/benchmarks/3b6/results/bench_3b6_results.json
```

## Expected Output Files

- `/tmp/meetmind-ami/ami_corpus.json` (generated outside Git; contains AMI transcript chunks).
- `docs/benchmarks/3b6/results/bench_3b6_results.json` (safe to commit; contains aggregate/per-query metrics, latency stats, memory samples, SQL `EXPLAIN` plans, and the 5-sentence synthetic multilingual probe — zero credentials, personal paths, or AMI transcript text).

## Safety & Cleanup

- The runner creates uniquely named disposable workspaces/users and deletes them inside `finally`, leaving existing database rows untouched.
- Temporary audio storage uses `tempfile.TemporaryDirectory()` and is automatically removed on exit.
- Production `keep_alive: 0` behavior is preserved unchanged; `ollama ps` is recorded after indexing, queries, live RSS sampling, and multilingual probing.
