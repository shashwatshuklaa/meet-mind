# Phase 3B.6 — Real Ollama Performance, Recall & Memory Validation

- **Date:** 2027-01-01
- **Scope:** Benchmarking & validation milestone only (zero production feature changes, zero schema changes, zero `keep_alive` changes, zero commits/pushes)
- **System Evaluated:** MeetMind Phase 3B (`nomic-embed-text:latest` via Ollama `/api/embed` + PostgreSQL 16.16 `tsvector` GIN + `pgvector 1.0.0` HNSW + RRF `k=60`)
- **Prior Reports Referenced:** [0b-local-ai-feasibility.md](0b-local-ai-feasibility.md), [0b6-real-world-audio-validation.md](0b6-real-world-audio-validation.md)
- **Preserved Benchmark Artifacts:** [docs/benchmarks/3b6/](3b6/README.md) (`parse_ami.py`, `run_bench_3b6.py`, `verify_report_metrics.py`, `results/bench_3b6_results.json`)

---

## 1. Executive Summary

- **Hybrid RRF substantially outperforms PostgreSQL FTS on real multi-speaker meetings** (594 chunks from 3 real AMI Meeting Corpus recordings, 19 positive + 2 negative manually labeled queries):
  - **Recall@5:** FTS `34.2%` → Semantic `77.6%` → **Hybrid `78.5%`** (`+44.3 pts` over FTS)
  - **Recall@10:** FTS `34.2%` → Semantic `87.3%` → **Hybrid `87.3%`** (`+53.1 pts` over FTS)
  - **Precision@5:** FTS `17.9%` → Semantic `39.0%` → **Hybrid `40.0%`** (`2.24×` FTS)
  - **MRR:** FTS `0.500` → Semantic `0.920` → **Hybrid `0.920`**
  - **nDCG@10:** FTS `0.373` → Semantic `0.822` → **Hybrid `0.833`**
  - **Positive-query zero-result rate:** FTS `47.4%` → Semantic & Hybrid **`0.0%`**
- **Known trade-off on negative (no-answer) queries:** Because semantic retrieval intentionally omits a fixed cosine similarity threshold (Phase 0B found unrelated cosines of `0.37–0.65`), FTS returned `0` results on `2/2` (`100%`) out-of-domain queries while semantic and hybrid returned lowest-distance unrelated chunks (`0%` zero-result rate).
- **Single dominant latency bottleneck:** With production `keep_alive: 0`, **query embedding accounts for `93.5%` of median API latency** (`271.85 ms` p50 embed out of `290.88 ms` p50 total API), driven by `~258 ms` model reload per standalone query. PostgreSQL FTS (`3.39 ms` p50), vector search (`3.83 ms` p50), and RRF fusion (`0.24 ms` p50) total under `8 ms`.
- **Memory & cleanup are rock solid on CPU-only hardware:** Peak `llama-server` RSS during active batch-16 embedding was **`293.45 MiB`**. Immediately after inference, `ollama ps` was empty, `ollama serve` stabilized at `40.55–43.56 MiB`, and Python process RSS stayed flat (`105.78 → 106.00 MiB` across 21 queries).
- **Database scale fits comfortably inside `mem_limit: 512m` through 5,000+ chunks:** At 5,000 synthetic chunks (`21 MB` HNSW, `1,664 kB` GIN, `56 MB` total relation size), PostgreSQL container memory reached **`114.9 MiB / 512 MiB (22.45%)`** with `vec_p50 = 12.52 ms` and minority-tenant (`50` chunks) `vec_p50 = 2.01 ms` (planner automatically chose exact index scan + sort over HNSW!).

> [!IMPORTANT]
> **Target hardware disclaimer:** All measurements ran on an **Intel Core 7 240H (16 threads, 15 GiB RAM, `~4.8 GiB` available)**. The conservative deployment target (**Intel Core i5 240H, 8 GB RAM, no dedicated GPU**) was **not** benchmarked directly. CPU inference latency and memory pressure on that target remain **unmeasured**.

---

## 2. Hardware & Software Environment

| Component | Measured Value | Target Deployment Spec |
|---|---|---|
| CPU | `Intel(R) Core(TM) 7 240H` (`10` cores / `16` threads) | Intel Core i5 240H *(unmeasured)* |
| Physical / Available RAM | `15 GiB` total / `~5.5–5.7 GiB` available during preserved run (`4.0 GiB` swap) | `8 GB` RAM *(unmeasured)* |
| Dedicated GPU | None used (`CPU-only` Ollama execution) | None |
| OS / Kernel | `Debian GNU/Linux 13 (trixie)`, kernel `7.3.8+deb13-amd64` | Debian 13 |
| Python | `3.13.5` | Python 3.13 |
| Ollama | `0.40.26` | Local Ollama |
| Embedding Model | `nomic-embed-text:latest` (`0a109f422b47`, `274 MB` on disk, `768` dims) | Same |
| Other Local Models | `qwen2.5:1.5b` (`986 MB`), `qwen2.5-coder:3b` (`1.9 GB`, unused) | `qwen2.5:1.5b` |
| PostgreSQL / pgvector | `PostgreSQL 16.16` (Debian) + `pgvector 1.0.0` | Same |
| Docker DB Limit | `meetmind-db`: `mem_limit: 512m` (pre-run `95.59 MiB`, `18.67%`) | `512m` |
| PostgreSQL Config | `shared_buffers=128MB`, `work_mem=4MB`, `maintenance_work_mem=64MB`, `effective_cache_size=384MB`, `max_connections=25` | Same |
| Search Config | `EMBEDDING_VERSION=nomic-embed-text-v1.5-d768-v1`, `batch_size=16`, `fts_config=english`, `rrf_k=60`, `keep_alive=0` | Same |
| Background Load | Existing desktop workload consuming `~9.3 GiB` of `15 GiB` pre-run | Conservative desktop |

---

## 3. Dataset Description

### Real Meeting Corpus (Retrieval Quality, Latency & Memory)
Reused the **AMI Meeting Corpus** (`CC BY 4.0`, University of Edinburgh CSTR) XML word-level transcripts and speaker segments extracted during [Phase 0B.6](0b6-real-world-audio-validation.md):

| Meeting ID | Source Turns | MeetMind Chunks | Unique Chunks Embedded | Deduplicated Intra-Meeting | Prompt Tokens | Indexing Wall (s) | Throughput |
|---|---:|---:|---:|---:|---:|---:|---|
| `ES2004a` (Edinburgh, UK) | 260 | 228 | 172 | 56 (`24.6%`) | 4,500 | `7.1438 s` | `24.08 ch/s`, `629.92 tok/s` |
| `IS1009a` (Idiap, CH) | 195 | 173 | 133 | 40 (`23.1%`) | 3,311 | `5.6585 s` | `23.50 ch/s`, `585.14 tok/s` |
| `TS3003a` (TNO, NL) | 243 | 193 | 153 | 40 (`20.7%`) | 4,176 | `6.5733 s` | `23.28 ch/s`, `635.30 tok/s` |
| **Total** | **698** | **594** | **458** | **136 (`22.9%`)** | **11,987** | **`19.3756 s`** | **`23.64 ch/s`, `618.67 tok/s`** |

*(Chunked via production `build_search_chunks` with `target_chars=800`, `max_chars=1200`, `pause_threshold_ms=3000`. Note: ground-truth XML transcripts were used rather than TinyASR outputs to isolate search retrieval quality from ASR deletion errors.)*

### Synthetic Scale Dataset (Separate from AMI Metrics)
Generated deterministically via SHA-256 unit vectors (`768` dims) and 12 rotating engineering vocabulary topics at **`100`**, **`1,000`**, and **`5,000`** chunks (including a minority tenant of `5` / `50` / `50` chunks inside the shared table). Clearly kept separate from real AMI recall results.

---

## 4. Evaluation Methodology

- **Indexing:** Ran real `execute_embed_stage()` jobs sequentially with `OllamaEmbeddingProvider` and `keep_alive: 0`.
- **Query comparison:** Evaluated every query with:
  1. **FTS only:** `_fetch_lexical_candidates()` (`websearch_to_tsquery` + `ts_rank_cd`).
  2. **Semantic only:** `_fetch_semantic_candidates()` (`pgvector` `<=>` cosine distance, `hnsw.iterative_scan = strict_order`, no cosine threshold).
  3. **Hybrid RRF:** `fuse_rrf_rankings(lex, sem, k=60)`.
- **Metrics:** Binary relevance `Recall@5`, `Recall@10`, `Precision@5`, `MRR`, `nDCG@10`, and `Zero-result rate` (reported separately for positive vs. negative queries).
- **Latency:** Timed query embedding, FTS SQL, vector SQL, RRF fusion, and full FastAPI `TestClient` `POST /search` separately across all 21 queries (`limit=10`), plus 5 runs at `limit=50`.
- **Small sample caution:** 19 positive queries and 2 negative queries (`55` total positive relevance labels) provide directional engineering signal, **not** statistical significance.

---

## 5. Relevance-Label Methodology

All relevance labels were created **manually before running retrieval** by inspecting source AMI XML chunk text (`ami_corpus.json`) and official AMI human-authored `<abstract>`, `<decisions>`, and `<actions>` summaries (`abssumm.xml`). **No returned system results were used to define relevance.**

- `exact` (5 queries, 11 labels): `Q01–Q05`
- `paraphrase` (4 queries, 16 labels): `Q06–Q09`
- `conceptual` (3 queries, 10 labels): `Q10–Q12`
- `decision` (3 queries, 9 labels): `Q13–Q15`
- `action` (2 queries, 6 labels): `Q16–Q17`
- `speaker` (2 queries with real `speaker_id` filter, 3 labels): `Q18–Q19`
- `negative` (2 out-of-domain queries, 0 labels): `Q20–Q21`

*(Note: total relevant chunk labels across `Q01–Q19` = `55` labels — some chunks are legitimately relevant to both an exact/conceptual query and a decision query.)*

---

## 6. Retrieval Quality: FTS vs. Semantic vs. Hybrid RRF

### Aggregate Metrics (19 Positive Queries, 594 Real AMI Chunks)

| System | Recall@5 | Recall@10 | Precision@5 | MRR | nDCG@10 | Zero-Result (Pos) | Zero-Result (Neg, n=2) |
|---|---:|---:|---:|---:|---:|---:|---:|
| **PostgreSQL FTS (`english`)** | `0.3421` | `0.3421` | `0.1789` | `0.5000` | `0.3734` | `0.4737` | **`1.0000`** |
| **Semantic (`nomic-embed-text`)** | `0.7763` | **`0.8728`** | `0.3895` | **`0.9198`** | `0.8217` | **`0.0000`** | `0.0000` |
| **Hybrid RRF (`k=60`)** | **`0.7851`** | **`0.8728`** | **`0.4000`** | **`0.9198`** | **`0.8330`** | **`0.0000`** | `0.0000` |

### Category Breakdown

| Category (n) | Mode | Recall@5 | Recall@10 | Precision@5 | MRR | nDCG@10 | Zero-Result |
|---|---|---:|---:|---:|---:|---:|---:|
| `exact` (5) | FTS | `0.7667` | `0.7667` | `0.3200` | `0.9000` | `0.7818` | `0.00` |
| | Semantic | `0.9333` | `0.9333` | `0.4000` | `1.0000` | `0.9247` | `0.00` |
| | **Hybrid** | **`0.9333`** | **`0.9333`** | **`0.4000`** | **`1.0000`** | **`0.9247`** | `0.00` |
| `paraphrase` (4) | FTS | `0.0833` | `0.0833` | `0.1000` | `0.2500` | `0.1234` | `0.75` |
| | Semantic | `0.5208` | `0.7292` | `0.3500` | `0.8333` | `0.6738` | `0.00` |
| | **Hybrid** | **`0.5625`** | **`0.7292`** | **`0.4000`** | **`0.8333`** | **`0.6968`** | `0.00` |
| `conceptual` (3) | FTS | `0.0000` | `0.0000` | `0.0000` | `0.0000` | `0.0000` | `1.00` |
| | Semantic | `0.5000` | `0.6667` | `0.2667` | `0.7143` | `0.5539` | `0.00` |
| | **Hybrid** | **`0.5000`** | **`0.6667`** | **`0.2667`** | **`0.7143`** | **`0.5539`** | `0.00` |
| `decision` (3) | FTS | `0.3611` | `0.3611` | `0.2667` | `0.6667` | `0.4337` | `0.33` |
| | Semantic | `1.0000` | `1.0000` | `0.6000` | `1.0000` | `0.9835` | `0.00` |
| | **Hybrid** | **`1.0000`** | **`1.0000`** | **`0.6000`** | **`1.0000`** | **`0.9835`** | `0.00` |
| `action` (2) | FTS | `0.6250` | `0.6250` | `0.3000` | `1.0000` | `0.6952` | `0.00` |
| | Semantic | `0.7500` | `1.0000` | `0.4000` | `1.0000` | `0.8404` | `0.00` |
| | **Hybrid** | **`0.7500`** | **`1.0000`** | **`0.4000`** | **`1.0000`** | **`0.9018`** | `0.00` |
| `speaker` (2) | FTS | `0.0000` | `0.0000` | `0.0000` | `0.0000` | `0.0000` | `1.00` |
| | Semantic | `1.0000` | `1.0000` | `0.3000` | `1.0000` | `1.0000` | `0.00` |
| | **Hybrid** | **`1.0000`** | **`1.0000`** | **`0.3000`** | **`1.0000`** | **`1.0000`** | `0.00` |

### Notable Per-Query Observations & Failures
- **Tokenization mismatch cured by semantics (`Q08`):** AMI spells LCD as `"L_C_D_"`, so FTS returned `0.00` recall for `"LCD screen option for menu navigation"` while hybrid achieved **`1.00` Recall@10, `1.00` MRR**.
- **Hardest paraphrase failure (`Q07`):** `"resist dropping damage and liquid spills"` scored **`0.25` Recall@10, `0.33` MRR** (matched `TS3003a:170` `"Waterproof"`, ranked `"shock proof"` short utterances lower due to tiny 2-word chunk context).
- **Hardest conceptual failure (`Q12`):** `"component cost increasing manufacturing expense"` scored **`0.50` Recall@10, `0.14` MRR** (general finance chunks like `ES2004a:114` outranked component-specific cost chunks `ES2004a:184`/`TS3003a:155`).
- **Action ranking boost (`action` nDCG@10):** Hybrid beat both FTS (`0.6952`) and Semantic alone (`0.8404`), achieving **`0.9018`**.

---

## 7. Latency & Throughput Measurements (ms)

Measured across 21 sequential queries (`limit=10`, production `keep_alive: 0`) against the 594-chunk real AMI corpus:

| Stage | Cold (#1) | Min | p50 (Median) | p95 | Max | Mean | % of Total p50 |
|---|---:|---:|---:|---:|---:|---:|---:|
| Query embedding (`keep_alive: 0`) | `268.86` | `268.79` | **`271.85`** | `276.71` | `277.28` | `272.41` | **`93.5%`** |
| PostgreSQL FTS SQL (`ts_rank_cd` + `ts_headline`) | — | `2.72` | **`3.39`** | `3.94` | `4.71` | `3.46` | `1.2%` |
| `pgvector` Cosine SQL (`<=>`) | — | `2.44` | **`3.83`** | `4.96` | `5.00` | `3.92` | `1.3%` |
| RRF Fusion (Python) | — | `0.17` | **`0.24`** | `0.43` | `0.61` | `0.28` | `0.1%` |
| **Full API (`POST /search`, `limit=10`)** | `295.10` | `283.82` | **`290.88`** | `293.73` | `295.10` | `290.52` | `100%` |
| Full API (`POST /search`, `limit=50`, n=5) | — | `283.67` | **`288.49`** | `292.36` | `292.36` | `288.01` | — |

*(Note: because `keep_alive: 0` unloads the model after every query, query #1 and queries #2–#21 all incur the full `~258 ms` model load cost. The built-in batch-16 live probe recorded `wall_seconds=0.6085 s`, `416` tokens, `load_duration_ms=257.855 ms`, `total_duration_ms=605.3088 ms`.)*

---

## 8. Memory & Resource Measurements

### Live Peak During Active Embedding (10 ms `/proc` sampler)
- **Peak `llama-server` RSS (`batch_size=16`):** **`293.45 MiB`**
- **`ollama ps` immediately after:** empty (unloaded cleanly via `keep_alive: 0`)

### Sequential Stability Over 21 Queries (No Leaks Detected)

| Checkpoint | `ollama serve` RSS | `llama-server` RSS | `meetmind-db` Container | Python `VmRSS` / `VmHWM` | System `MemAvailable` |
|---|---:|---:|---|---:|---:|
| Pre-run | `31.52 MiB` | `null` (not running) | `95.59 MiB / 512 MiB (18.67%)` | `89.03 / 129.87 MiB` | `5,670.90 MiB` |
| After Q1 | `43.56 MiB` | `null` | `104.40 MiB / 512 MiB (20.39%)` | `105.78 / 159.73 MiB` | `5,567.62 MiB` |
| After Q5 | `41.75 MiB` | `null` | `105.30 MiB / 512 MiB (20.57%)` | `105.90 / 159.73 MiB` | `5,558.40 MiB` |
| After Q10 | `41.01 MiB` | `null` | `105.40 MiB / 512 MiB (20.58%)` | `105.96 / 159.73 MiB` | `5,662.41 MiB` |
| After Q15 | `41.03 MiB` | `null` | `105.50 MiB / 512 MiB (20.61%)` | `105.97 / 159.73 MiB` | `5,573.79 MiB` |
| After Q21 | `40.55 MiB` | `null` | `106.80 MiB / 512 MiB (20.85%)` | `106.00 / 159.73 MiB` | `5,642.91 MiB` |

`ollama ps` was confirmed empty after indexing, after all 21 queries, after the batch-16 RSS probe, and after the multilingual probe. Zero retained model memory, zero RSS drift.

---

## 9. Database Scale, Query Plans & Index Behavior (SYNTHETIC Dataset)

*(Distinct from real AMI recall data above; uses SHA-256 normalized 768-d vectors and 12 rotating vocabulary phrases.)*

| Total Chunks (Minority Tenant) | Table Total | Heap | FTS GIN | HNSW Index | PG Container Mem | FTS p50 / p95 | Vector Main p50 / p95 | Vector Minority p50 / p95 | Minority Returned |
|---|---:|---:|---:|---:|---|---:|---:|---:|---:|
| **`100`** (`5`) | `6,720 kB` | `376 kB` | `128 kB` | `2,192 kB` | `102.7 MiB / 512 MiB (20.05%)` | `1.24 / 2.78 ms` | `1.24 / 2.24 ms` | `0.92 / 2.02 ms` | `5 / 5` |
| **`1,000`** (`50`) | `15 MB` | `872 kB` | `320 kB` | `5,792 kB` | `103.9 MiB / 512 MiB (20.29%)` | `2.74 / 3.90 ms` | `3.69 / 4.82 ms` | `1.65 / 3.65 ms` | `40 / 40` |
| **`5,000`** (`50`) | `56 MB` | `3,368 kB` | `1,664 kB` | `21 MB` | **`114.9 MiB / 512 MiB (22.45%)`** | `5.89 / 7.30 ms` | `12.52 / 13.35 ms` | **`2.01 / 2.47 ms`** | **`40 / 40`** |

### Notable `EXPLAIN (ANALYZE, BUFFERS)` Findings at 5,000 Chunks
- **FTS (`cursor pagination`):** PostgreSQL chose **`Bitmap Index Scan on ix_search_chunks_fts_gin`** → `Bitmap Heap Scan` (`Execution Time: 0.096 ms`, `Buffers: shared hit=39`, `418` rows from GIN, `LIMIT 40`). *(At `1,000` chunks it chose `Seq Scan` with `0.176 ms` execution time.)*
- **Minority-tenant vector query (`50` chunks = `1%` of `5,000`):** PostgreSQL automatically bypassed the global HNSW graph and chose **`Index Scan using ix_search_chunks_ws_meeting_version`** → exact cosine `Sort` (`Execution Time: 0.112 ms`, `Buffers: shared hit=156`, `Memory: 28 kB`) — delivering **100% exact recall** with zero approximate HNSW post-filtering loss!
- **Storage extrapolation (Estimate):** At `~11.2 KB/chunk` total (`~4.2 KB/chunk` HNSW; `56 MB / 5,000`), **50,000 chunks** (~150–250 hours of meetings) would require `~560 MB` total relation + index footprint (or `~490 MB` when freshly inserted without prior scale-step bloat), approaching/exceeding `meetmind-db`'s `512m` memory cap.

*(Variance note vs. initial pre-preservation scratch run: retrieval metrics, correctness checks, and synthetic multilingual cosines matched **100% identically**. Minor runtime/planner variance appeared in latency (`full_api p50`: `290.88` vs. `288.80 ms`), Docker PG container memory (`114.9` vs. `135.1 MiB` at 5k), and 5k `table_total` (`56 MB` vs. `49 MB`, with PostgreSQL selecting GIN bitmap scan instead of seq scan due to updated planner statistics/page reuse across sequential scale runs).)*

---

## 10. Multilingual Evaluation (SYNTHETIC Probe)

Because the 3 AMI meetings are **English-only** (though `ES2004a`/`IS1009a` include non-native speakers with Hindi/Tamil/Telugu/Swiss German backgrounds), a separate **5-sentence synthetic probe** tested English, Spanish, Italian, Portuguese, and Hindi:

| Query Lang | Query | FTS `english` Match Own | FTS `simple` Match Own | Own Cosine | Cross-Lingual Range | Semantic Top-1 |
|---|---|---:|---:|---:|---|---|
| `en` | `"database migration Friday"` | `true` | `true` | **`0.7848`** | `0.3651–0.5431` | `en` |
| `es` | `"migración viernes"` | `true` | `true` | **`0.7364`** | `0.4148–0.5814` | `es` |
| `hi` | `"डेटाबेस माइग्रेशन शुक्रवार"` | `true` | `true` | **`0.7624`** | `0.4425–0.5515` | `hi` |

*(Limitation: tiny exact-match synthetic probe — does **not** validate Spanish/Italian/Portuguese/Hindi morphological stemming, synonyms, or cross-lingual English↔Hindi retrieval.)*

---

## 11. Stale-Index, Fallback & Tenant-Isolation Checks

All verified live against the 594-chunk real AMI database:
- **Re-index idempotency (`IS1009a`):** `reused_count = 173`, `embedded_count = 0` (`100%` vector reuse!).
- **Stale chunk (`TS3003a:166`, `"Waterproof"`):** `embedding_stale = true`, `embedding = NULL` → **present in FTS results** (`match_type = "lexical"`, `embedding_stale = true`) and **excluded from semantic ranking** (`semantic_rank = None`).
- **Offline Ollama fallback (`127.0.0.1:19999`):** cleanly returned `effective_mode = "fts_fallback"`, `degraded_reason = "ollama_unreachable"`, `fts_fallback_hits = 2`.
- **Cross-workspace isolation:** searching empty isolated workspace returned **`0` hits**.

---

## 12. Performance Bottleneck Analysis

| Bottleneck | Measured Share / Impact | Status |
|---|---|---|
| **1. Ollama model cold-load per query (`keep_alive: 0`)** | **`~258 ms` per query (`~93.5%` of API time)** | **Measured (dominant)** |
| **2. Single-threaded CPU embedding throughput** | `~23.6 chunks/s` (`~619 tok/s`, ~6–7 s per 15-25 min meeting) | Measured (acceptable offline) |
| **3. PostgreSQL vector search at 5,000 chunks** | `12.52 ms` p50 (main tenant), `2.01 ms` p50 (minority tenant) | Measured (negligible today) |
| **4. PostgreSQL FTS & RRF fusion** | `3.39–5.89 ms` FTS, `0.24 ms` RRF | Measured (negligible) |
| **5. HNSW growth vs `512m` container cap** | `21 MB` at 5k chunks (`~490–560 MB` est. at 50k chunks) | Measured @5k / Estimate @50k |
| **6. Tiny short-turn chunks (`"Shock proof."`)** | Hurt `Q07` paraphrase recall (`0.25`) | Measured quality limit |

---

## 13. Hardware Suitability

- **On benchmark host (Core 7 240H, 15 GiB RAM, CPU-only):** **Strongly suitable.** `~291 ms` end-to-end search latency, `~293 MiB` peak transient Ollama RAM, `~115 MiB` PG RAM at 5k chunks, and zero memory leaks.
- **On conservative target (Core i5 240H, 8 GB RAM, CPU-only):** **Estimated suitable with sequential `keep_alive: 0`, UNVERIFIED on actual hardware.** Total peak during query embedding stays under ~`450–550 MiB` (PG + API + `ollama serve` + `llama-server`), well inside 8 GB even alongside a browser, though per-query load + embed time will likely be slower than `272 ms`.

---

## 14. Evidence-Backed Recommendations (No Production Changes Made)

1. **Keep `keep_alive: 0` as default on 8 GB hosts**, and keep `OLLAMA_EMBED_QUERY_KEEP_ALIVE` configurable (e.g., `"2m"` on ≥16 GB hosts to eliminate the `~260 ms` reload when idle RAM allows).
2. **Consider optional tiny-turn context merging / `SEARCH_CHUNK_OVERLAP_SEGMENTS=1`** in a future tuning pass to help 2-word turns like `"Shock proof."` carry surrounding context (`Q07`).
3. **Evaluate query-time warning or UX hint for low-confidence semantic-only hits** so users searching out-of-domain terms understand semantic mode always returns nearest neighbors (`Q20–Q21`).
4. **Raise `compose.yaml` PG `mem_limit` above `512m`** (e.g., `1g` on ≥16 GB hosts) only when workspace corpora exceed ~25k–30k chunks.
5. **Re-benchmark on actual Core i5 / 8 GB hardware** before publishing target-hardware latency guarantees.

---

## 15. Limitations & Untested Scenarios

- Actual **Core i5 / 8 GB** target hardware was **not** tested.
- **TinyASR-transcribed AMI transcripts** (28–43% real-world WER) were **not** used for the 21-query recall benchmark; ground-truth AMI XML transcripts were used instead to isolate search quality from ASR errors.
- Corpus size for real recall metrics is `3` English meetings (`594` chunks, `19` positive + `2` negative queries) — not statistically significant.
- Scale testing beyond `5,000` chunks (e.g., 25k–100k) and concurrent multi-user search load were **not** run.
- Real multilingual morphological stemming / cross-lingual English↔Hindi retrieval was **not** evaluated beyond the 5-sentence synthetic probe.

---

## 16. Benchmark Artifacts, Dataset Acquisition & Reproduction

### Preserved Artifact Locations (Repository-Relative)

| Artifact | Purpose |
|---|---|
| [docs/benchmarks/3b6/README.md](3b6/README.md) | Standalone harness guide, provenance, and CLI usage |
| [docs/benchmarks/3b6/parse_ami.py](3b6/parse_ami.py) | Portable AMI XML → MeetMind chunk parser (`build_search_chunks`) |
| [docs/benchmarks/3b6/run_bench_3b6.py](3b6/run_bench_3b6.py) | End-to-end benchmark runner (includes 10 ms live RSS sampler & safe `finally` cleanup) |
| [docs/benchmarks/3b6/verify_report_metrics.py](3b6/verify_report_metrics.py) | Independent verifier recomputing all per-query, category, and aggregate metrics |
| [docs/benchmarks/3b6/results/bench_3b6_results.json](3b6/results/bench_3b6_results.json) | Preserved raw JSON output (zero credentials, personal paths, or AMI transcript text) |

### Dataset Provenance & Acquisition (Kept Outside Git)

- **Corpus:** AMI Meeting Corpus (`ES2004a`, `IS1009a`, `TS3003a`), University of Edinburgh CSTR.
- **License:** Creative Commons Attribution 4.0 International (`CC BY 4.0`) — `https://groups.inf.ed.ac.uk/ami/corpus/license.shtml`
- **Source archive:** `https://groups.inf.ed.ac.uk/ami/AMICorpusAnnotations/ami_public_manual_1.6.2.zip`
- Keep downloaded archives, extracted XML, audio, and generated `ami_corpus.json` outside Git (e.g., `/tmp/meetmind-ami`).

### Hardware & Environment Requirements

- **Minimum recommended:** 4+ CPU cores, ≥8 GB RAM (target spec unmeasured; measured on 10c/16t, 15 GiB RAM), Linux with `/proc` for RSS sampling (`pgrep`, `docker`, `curl`, `unzip`).
- PostgreSQL 16 + `pgvector 1.0.0` running and migrated (`alembic upgrade head`); default container name `meetmind-db` (`mem_limit: 512m`).
- Local Ollama running with `nomic-embed-text:latest` pulled.
- Python 3.13 with backend dev dependencies (`cd backend && uv sync --dev`).

### Exact Reproduction Commands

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

# 2. Parse AMI XML annotations into chunk JSON (stored outside Git)
cd backend
uv run python ../docs/benchmarks/3b6/parse_ami.py \
  --annotations-dir /tmp/meetmind-ami/annotations \
  --output /tmp/meetmind-ami/ami_corpus.json

# 3. Export DATABASE_URL securely (never commit or echo credentials)
export DATABASE_URL="postgresql+psycopg://<USER>:<PASSWORD>@127.0.0.1:5432/<DB>"

# 4. Run full Phase 3B.6 benchmark (writes raw JSON; cleans up disposable DB rows on exit)
uv run python ../docs/benchmarks/3b6/run_bench_3b6.py \
  --corpus /tmp/meetmind-ami/ami_corpus.json \
  --output ../docs/benchmarks/3b6/results/bench_3b6_results.json \
  --db-container meetmind-db

# 5. Independently verify metric calculations inside the raw JSON
uv run python ../docs/benchmarks/3b6/verify_report_metrics.py \
  ../docs/benchmarks/3b6/results/bench_3b6_results.json
```

### Expected Output Files

- `/tmp/meetmind-ami/ami_corpus.json` — temporary chunked AMI corpus (outside Git; delete when finished).
- `docs/benchmarks/3b6/results/bench_3b6_results.json` — structured benchmark output containing indexing timings, per-query rankings/metrics, latency stats, peak RSS sample, memory checkpoints, correctness checks, synthetic multilingual probe, and synthetic scale `EXPLAIN` plans (literal 768-d vectors redacted).

### Known Reproducibility Limitations

- **Absolute timing & RAM numbers vary by host load:** Latency (`±2–5 ms`), Docker container RSS (`±20 MiB`), and available RAM depend on host CPU/background workloads and OS page cache.
- **Scale table size & planner choice vary slightly:** Sequential `100 → 1,000 → 5,000` inserts/deletes inside the same table leave PostgreSQL dead-tuple/page variance (`49 MB` vs. `56 MB` at 5k chunks) and can shift the planner between `Seq Scan` and `Bitmap Index Scan` for FTS.
- **External download dependency:** Re-parsing AMI requires downloading the public `ami_public_manual_1.6.2.zip` archive (`CC BY 4.0`) from Edinburgh CSTR; raw XML/media are intentionally excluded from Git.
- **Unvalidated target hardware:** Core i5 240H / 8 GB RAM / CPU-only timings remain unmeasured.
- **Application regression suite not rerun for docs-only changes:** Production backend/frontend files were untouched; the latest recorded Phase 3B.6 baseline remains `142 passed, 2 skipped` (`-m "not ollama"`), `3 passed` (`-m ollama`), and frontend `12 passed (12)`.
