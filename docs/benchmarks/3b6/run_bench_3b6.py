#!/usr/bin/env python3
"""Reproducible Phase 3B.6 benchmark harness for MeetMind historical search.

Evaluates:
1. Real AMI Meeting Corpus indexing throughput & retrieval quality
   (PostgreSQL FTS vs. semantic vector vs. hybrid RRF, 19 positive + 2 negative queries).
2. Stage-by-stage latency (cold/warm embedding, FTS SQL, vector SQL, RRF, full API).
3. Sequential memory stability, peak ``llama-server`` RSS (10 ms sampler), and model unloading.
4. Correctness checks (re-index reuse, stale-chunk FTS/semantic rules, fallback, tenant isolation).
5. Separate synthetic multilingual probe (en/es/it/pt/hi).
6. Separate synthetic scale & EXPLAIN ANALYZE benchmark (100 / 1,000 / 5,000 chunks).

All created workspaces and benchmark users are deleted in ``finally`` so existing
database records are never modified.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import sessionmaker

REPO_ROOT = Path(__file__).resolve().parents[3]
BACKEND_DIR = REPO_ROOT / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.api.deps import reset_auth_rate_limiters  # noqa: E402
from app.core.config import get_settings  # noqa: E402
from app.db.session import dispose_engine  # noqa: E402
from app.main import create_app  # noqa: E402
from app.models.meeting import Meeting  # noqa: E402
from app.models.search import (  # noqa: E402
    CONFIGURED_EMBEDDING_DIM,
    SearchChunkSegment,
    TranscriptSearchChunk,
)
from app.models.transcript import Speaker, SpeakerAssignment, Transcript, TranscriptSegment  # noqa: E402
from app.models.workspace import Workspace  # noqa: E402
from app.providers.embedding import OllamaEmbeddingProvider  # noqa: E402
from app.services.jobs import acquire_next_job  # noqa: E402
from app.services.search import (  # noqa: E402
    _fetch_lexical_candidates,
    _fetch_semantic_candidates,
    execute_workspace_search,
    fuse_rrf_rankings,
)
from app.services.search_indexing import (  # noqa: E402
    enqueue_transcript_embed_job,
    execute_embed_stage,
)

# Manually labeled ground-truth queries grounded strictly in inspected AMI XML chunks
# (ES2004a, IS1009a, TS3003a; CC BY 4.0). Do not derive relevance from system outputs.
AMI_QUERIES: list[dict[str, Any]] = [
    # Exact keyword queries (5 queries, 11 labels)
    {
        "id": "Q01",
        "cat": "exact",
        "q": "battery status display",
        "rel": ["TS3003a:172", "TS3003a:175"],
    },
    {"id": "Q02", "cat": "exact", "q": "waterproof", "rel": ["TS3003a:166", "TS3003a:170"]},
    {
        "id": "Q03",
        "cat": "exact",
        "q": "white board favourite animal",
        "rel": ["ES2004a:19", "TS3003a:32", "TS3003a:36"],
    },
    {
        "id": "Q04",
        "cat": "exact",
        "q": "twenty five Euros selling price",
        "rel": ["ES2004a:96", "IS1009a:56", "TS3003a:114"],
    },
    {
        "id": "Q05",
        "cat": "exact",
        "q": "large print button older generation",
        "rel": ["ES2004a:186"],
    },
    # Paraphrased queries (4 queries, 16 labels)
    {
        "id": "Q06",
        "cat": "paraphrase",
        "q": "find a misplaced remote control using sound or blinking",
        "rel": [
            "IS1009a:97",
            "IS1009a:104",
            "IS1009a:106",
            "IS1009a:114",
            "IS1009a:116",
            "IS1009a:117",
        ],
    },
    {
        "id": "Q07",
        "cat": "paraphrase",
        "q": "resist dropping damage and liquid spills",
        "rel": ["TS3003a:161", "TS3003a:164", "TS3003a:166", "TS3003a:170"],
    },
    {
        "id": "Q08",
        "cat": "paraphrase",
        "q": "LCD screen option for menu navigation",
        "rel": ["ES2004a:158", "ES2004a:161", "ES2004a:184"],
    },
    {
        "id": "Q09",
        "cat": "paraphrase",
        "q": "lightweight molded plastic shell instead of metal",
        "rel": ["ES2004a:204", "ES2004a:215", "ES2004a:219"],
    },
    # Conceptual queries (3 queries, 10 labels)
    {
        "id": "Q10",
        "cat": "conceptual",
        "q": "difficulty for elderly grandparents using phone menus",
        "rel": ["ES2004a:164", "ES2004a:171", "ES2004a:181", "ES2004a:186"],
    },
    {
        "id": "Q11",
        "cat": "conceptual",
        "q": "device controlling multiple household appliances",
        "rel": ["IS1009a:73", "IS1009a:77"],
    },
    {
        "id": "Q12",
        "cat": "conceptual",
        "q": "component cost increasing manufacturing expense",
        "rel": ["ES2004a:184", "ES2004a:197", "TS3003a:155", "TS3003a:175"],
    },
    # Decision queries derived from AMI abssumm.xml <decisions> (3 queries, 9 labels)
    {
        "id": "Q13",
        "cat": "decision",
        "q": "selling price and fifty million euro profit aim",
        "rel": ["ES2004a:96", "ES2004a:117", "IS1009a:56", "TS3003a:114"],
    },
    {
        "id": "Q14",
        "cat": "decision",
        "q": "light sensor activating locator signal when hidden",
        "rel": ["IS1009a:117", "IS1009a:125"],
    },
    {
        "id": "Q15",
        "cat": "decision",
        "q": "production cost twelve fifty euro half selling price",
        "rel": ["ES2004a:114", "ES2004a:117", "TS3003a:114"],
    },
    # Action queries derived from AMI abssumm.xml <actions> (2 queries, 6 labels)
    {
        "id": "Q16",
        "cat": "action",
        "q": "working design and functional design next meeting",
        "rel": ["IS1009a:140", "IS1009a:144", "IS1009a:145", "IS1009a:146"],
    },
    {
        "id": "Q17",
        "cat": "action",
        "q": "put meeting minutes in the project folder",
        "rel": ["TS3003a:170", "TS3003a:186"],
    },
    # Speaker-specific queries (2 queries, 3 labels)
    {
        "id": "Q18",
        "cat": "speaker",
        "q": "battery level indicator cost",
        "rel": ["TS3003a:172", "TS3003a:175"],
        "speaker": ("TS3003a", "Speaker D"),
    },
    {
        "id": "Q19",
        "cat": "speaker",
        "q": "how to sell remote controls",
        "rel": ["IS1009a:9"],
        "speaker": ("IS1009a", "Speaker D"),
    },
    # Negative / out-of-domain queries (2 queries, 0 labels)
    {
        "id": "Q20",
        "cat": "negative",
        "q": "Kubernetes cluster autoscaling configuration",
        "rel": [],
    },
    {"id": "Q21", "cat": "negative", "q": "quarterly payroll tax withholding deadline", "rel": []},
]


def _pct(vals: list[float], p: float) -> float:
    if not vals:
        return 0.0
    ordered = sorted(vals)
    idx = min(len(ordered) - 1, max(0, math.ceil(p / 100.0 * len(ordered)) - 1))
    return round(ordered[idx], 2)


def _stats(vals: list[float]) -> dict[str, float]:
    if not vals:
        return {"min": 0.0, "p50": 0.0, "p95": 0.0, "max": 0.0, "mean": 0.0}
    return {
        "min": round(min(vals), 2),
        "p50": _pct(vals, 50),
        "p95": _pct(vals, 95),
        "max": round(max(vals), 2),
        "mean": round(sum(vals) / len(vals), 2),
    }


def _proc_rss_mib(pattern: str) -> float | None:
    try:
        out = subprocess.check_output(["pgrep", "-f", pattern], text=True).strip().splitlines()
    except (FileNotFoundError, subprocess.CalledProcessError):
        return None
    total_kb = 0
    for pid in out:
        try:
            for line in Path(f"/proc/{pid}/status").read_text(encoding="utf-8").splitlines():
                if line.startswith("VmRSS:"):
                    total_kb += int(line.split()[1])
        except OSError:
            pass
    return round(total_kb / 1024.0, 2) if total_kb else None


def _self_rss_mib() -> dict[str, float]:
    res: dict[str, float] = {}
    for line in Path("/proc/self/status").read_text(encoding="utf-8").splitlines():
        if line.startswith(("VmRSS:", "VmHWM:")):
            key, val = line.split(":", 1)
            res[key] = round(int(val.split()[0]) / 1024.0, 2)
    return res


def _sys_mem_avail_mib() -> float:
    for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
        if line.startswith("MemAvailable:"):
            return round(int(line.split()[1]) / 1024.0, 2)
    return 0.0


def _docker_db_mem(container_name: str | None) -> str:
    if not container_name:
        return "disabled"
    try:
        return subprocess.check_output(
            [
                "docker",
                "stats",
                "--no-stream",
                container_name,
                "--format",
                "{{.MemUsage}} ({{.MemPerc}})",
            ],
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
    except (FileNotFoundError, subprocess.CalledProcessError):
        return "unavailable"


def _ollama_ps() -> str:
    try:
        return subprocess.check_output(
            ["ollama", "ps"], text=True, stderr=subprocess.DEVNULL
        ).strip()
    except (FileNotFoundError, subprocess.CalledProcessError):
        return "unavailable"


def _retrieval_metrics(returned: list[str], relevant: set[str]) -> dict[str, float]:
    if not relevant:
        return {
            "recall_5": 0.0,
            "recall_10": 0.0,
            "precision_5": 0.0,
            "mrr": 0.0,
            "ndcg_10": 0.0,
            "zero_result": 1.0 if len(returned) == 0 else 0.0,
        }
    top5 = returned[:5]
    top10 = returned[:10]
    hits5 = sum(1 for r in top5 if r in relevant)
    hits10 = sum(1 for r in top10 if r in relevant)
    mrr = 0.0
    for idx, r in enumerate(top10, start=1):
        if r in relevant:
            mrr = 1.0 / idx
            break
    dcg = sum(1.0 / math.log2(idx + 1) for idx, r in enumerate(top10, start=1) if r in relevant)
    ideal_k = min(len(relevant), 10)
    idcg = sum(1.0 / math.log2(idx + 1) for idx in range(1, ideal_k + 1))
    return {
        "recall_5": hits5 / len(relevant),
        "recall_10": hits10 / len(relevant),
        "precision_5": hits5 / 5.0,
        "mrr": mrr,
        "ndcg_10": dcg / idcg if idcg > 0 else 0.0,
        "zero_result": 1.0 if len(returned) == 0 else 0.0,
    }


def _agg_metrics(rows: list[dict[str, float]]) -> dict[str, float]:
    if not rows:
        return {}
    keys = ["recall_5", "recall_10", "precision_5", "mrr", "ndcg_10", "zero_result"]
    return {k: round(sum(r[k] for r in rows) / len(rows), 4) for k in keys}


def _synth_vec(seed: int, dim: int = CONFIGURED_EMBEDDING_DIM) -> list[float]:
    raw: list[float] = []
    block = 0
    while len(raw) < dim:
        h = hashlib.sha256(f"bench-{seed}-{block}".encode()).digest()
        for byte in h:
            raw.append((byte - 127.5) / 127.5)
            if len(raw) == dim:
                break
        block += 1
    norm = math.sqrt(sum(v * v for v in raw))
    return [v / norm for v in raw]


def _sample_live_batch16_peak_rss(provider: OllamaEmbeddingProvider) -> dict[str, Any]:
    peak_kb = 0
    stop = False

    def sampler() -> None:
        nonlocal peak_kb
        while not stop:
            try:
                pids = subprocess.check_output(
                    ["pgrep", "-f", "llama-server"], text=True, stderr=subprocess.DEVNULL
                ).split()
                for pid in pids:
                    for line in (
                        Path(f"/proc/{pid}/status").read_text(encoding="utf-8").splitlines()
                    ):
                        if line.startswith(("VmRSS:", "VmHWM:")):
                            val = int(line.split()[1])
                            if val > peak_kb:
                                peak_kb = val
            except (FileNotFoundError, subprocess.CalledProcessError, OSError):
                pass
            time.sleep(0.01)

    thread = threading.Thread(target=sampler, daemon=True)
    thread.start()
    try:
        passages = [
            (
                f"Meeting transcript sentence number {i} discussing cursor pagination, "
                "backups, and security reviews."
            )
            for i in range(16)
        ]
        batch_res = provider.embed_documents(passages)
        _ = provider.embed_query("cursor pagination")
    finally:
        stop = True
        thread.join(timeout=1.0)
    return {
        "batch_size": 16,
        "wall_seconds": batch_res.elapsed_seconds,
        "prompt_tokens": batch_res.prompt_tokens,
        "load_duration_ms": batch_res.load_duration_ms,
        "total_duration_ms": batch_res.total_duration_ms,
        "peak_llama_server_rss_mib": round(peak_kb / 1024.0, 2) if peak_kb else None,
        "ollama_ps_after": _ollama_ps(),
    }


def _run_benchmark(
    *,
    corpus_path: Path,
    output_path: Path,
    db_container: str | None,
    scales: tuple[int, ...],
) -> None:
    db_url = os.environ.get("BENCH_DATABASE_URL") or os.environ.get("DATABASE_URL")
    if not db_url or not db_url.startswith("postgresql+psycopg://"):
        raise SystemExit(
            "Set DATABASE_URL (or BENCH_DATABASE_URL) using the postgresql+psycopg:// scheme."
        )
    if not corpus_path.exists():
        raise SystemExit(f"AMI corpus JSON not found at {corpus_path}. Run parse_ami.py first.")

    ami_corpus = json.loads(corpus_path.read_text(encoding="utf-8"))

    with tempfile.TemporaryDirectory(prefix="meetmind-bench-3b6-") as tmp_storage:
        os.environ["DATABASE_URL"] = db_url
        os.environ["STORAGE_DIR"] = tmp_storage
        os.environ["CORS_ORIGINS"] = "http://127.0.0.1:5173,http://testserver"
        get_settings.cache_clear()
        dispose_engine()
        reset_auth_rate_limiters()
        settings = get_settings()

        provider = OllamaEmbeddingProvider(
            base_url=settings.ollama_base_url,
            model=settings.ollama_embed_model,
            embedding_dim=settings.ollama_embed_dim,
            batch_size=settings.ollama_embed_batch_size,
            num_ctx=settings.ollama_embed_num_ctx,
            timeout_seconds=settings.ollama_embed_timeout_seconds,
            query_timeout_seconds=30,
            query_keep_alive=settings.ollama_embed_query_keep_alive,
        )
        health = provider.check_health()
        if not (health.reachable and health.model_available):
            raise SystemExit(
                f"Ollama embedding model '{settings.ollama_embed_model}' is unavailable: "
                f"{health.detail}"
            )

        engine = create_engine(db_url, future=True)
        factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
        app = create_app()
        created_ws: list[uuid.UUID] = []
        created_emails: list[str] = []

        results: dict[str, Any] = {
            "timestamp": datetime.now(UTC).isoformat(),
            "environment": {
                "ollama_embed_model": settings.ollama_embed_model,
                "embedding_dim": settings.ollama_embed_dim,
                "embedding_version": settings.embedding_version,
                "batch_size": settings.ollama_embed_batch_size,
                "fts_config": settings.search_fts_config,
                "rrf_k": settings.search_rrf_k,
                "keep_alive_query": settings.ollama_embed_query_keep_alive,
            },
            "pre_run_memory": {
                "ollama_serve_rss_mib": _proc_rss_mib("ollama serve"),
                "llama_server_rss_mib": _proc_rss_mib("llama-server"),
                "docker_db": _docker_db_mem(db_container),
                "python_self": _self_rss_mib(),
                "sys_mem_available_mib": _sys_mem_avail_mib(),
                "ollama_ps": _ollama_ps(),
            },
        }

        try:
            # PART A: Real AMI Corpus Indexing & Retrieval Quality Benchmark
            email = f"bench3b6-{uuid.uuid4().hex[:8]}@example.com"
            created_emails.append(email)
            with TestClient(app) as client:
                reg = client.post(
                    "/api/v1/auth/register",
                    json={
                        "email": email,
                        "password": f"Bench!{uuid.uuid4().hex}",
                        "display_name": "Bench Runner",
                    },
                )
                assert reg.status_code == 201, reg.text
                csrf = {"X-CSRF-Token": reg.json()["csrf_token"]}
                ws_id = uuid.UUID(client.get("/api/v1/workspaces").json()[0]["id"])
                created_ws.append(ws_id)

                ws_other_id = uuid.UUID(
                    client.post(
                        "/api/v1/workspaces",
                        json={"name": "Empty Isolation WS"},
                        headers=csrf,
                    ).json()["id"]
                )
                created_ws.append(ws_other_id)

                speaker_ids: dict[tuple[str, str], uuid.UUID] = {}
                chunk_key_by_id: dict[uuid.UUID, str] = {}
                tx_by_code: dict[str, uuid.UUID] = {}
                mtg_by_code: dict[str, uuid.UUID] = {}

                with factory() as db:
                    for code, data in ami_corpus.items():
                        mtg = Meeting(
                            workspace_id=ws_id,
                            title=f"AMI {code}",
                            recorded_at=datetime(2027, 1, 5, 10, 0, tzinfo=UTC),
                            status="ready",
                        )
                        db.add(mtg)
                        db.flush()
                        mtg_by_code[code] = mtg.id

                        sp_map: dict[str, Speaker] = {}
                        for lbl in ("Speaker A", "Speaker B", "Speaker C", "Speaker D"):
                            sp = Speaker(workspace_id=ws_id, meeting_id=mtg.id, label=lbl)
                            db.add(sp)
                            db.flush()
                            sp_map[lbl] = sp
                            speaker_ids[(code, lbl)] = sp.id

                        tx = Transcript(
                            workspace_id=ws_id,
                            meeting_id=mtg.id,
                            version=1,
                            is_active=True,
                        )
                        db.add(tx)
                        db.flush()
                        tx_by_code[code] = tx.id

                        for idx, turn in enumerate(data["turns"]):
                            seg = TranscriptSegment(
                                workspace_id=ws_id,
                                transcript_id=tx.id,
                                segment_index=idx,
                                start_ms=turn["start_ms"],
                                end_ms=turn["end_ms"],
                                raw_text=turn["text"],
                                display_text=turn["text"],
                            )
                            db.add(seg)
                            db.flush()
                            db.add(
                                SpeakerAssignment(
                                    workspace_id=ws_id,
                                    segment_id=seg.id,
                                    speaker_id=sp_map[turn["speaker_label"]].id,
                                    source="manual",
                                )
                            )
                        enqueue_transcript_embed_job(
                            db,
                            workspace_id=ws_id,
                            meeting_id=mtg.id,
                            transcript_id=tx.id,
                            embedding_model=settings.ollama_embed_model,
                            embedding_version=settings.embedding_version,
                        )
                    db.commit()

                indexing_stats: list[dict[str, Any]] = []
                for code in ami_corpus:
                    with factory() as db:
                        job = acquire_next_job(db, worker_id="bench-3b6", stage="embed")
                        assert job is not None
                        jid = job.id
                        db.commit()
                    t0 = time.monotonic()
                    st, detail = execute_embed_stage(
                        factory, job_id=jid, worker_id="bench-3b6", settings=settings
                    )
                    wall = round(time.monotonic() - t0, 4)
                    entry = {
                        "meeting_code": code,
                        "status": st,
                        "chunk_count": detail["chunk_count"],
                        "embedded_count": detail["embedded_count"],
                        "reused_count": detail["reused_count"],
                        "prompt_tokens": detail["prompt_tokens"],
                        "elapsed_seconds": detail["elapsed_seconds"],
                        "wall_seconds": wall,
                        "chunks_per_sec": round(detail["embedded_count"] / max(0.001, wall), 2),
                        "tokens_per_sec": round(detail["prompt_tokens"] / max(0.001, wall), 2),
                    }
                    indexing_stats.append(entry)
                    print(f"AMI INDEX {code}: {entry['chunk_count']} chunks in {wall}s")

                results["ami_indexing"] = indexing_stats
                results["post_index_ollama_ps"] = _ollama_ps()

                with factory() as db:
                    for code, tx_id in tx_by_code.items():
                        rows = db.execute(
                            select(
                                TranscriptSearchChunk.id,
                                TranscriptSearchChunk.chunk_index,
                            ).where(TranscriptSearchChunk.transcript_id == tx_id)
                        ).all()
                        for cid, cidx in rows:
                            chunk_key_by_id[cid] = f"{code}:{cidx}"

                per_query: list[dict[str, Any]] = []
                by_cat: dict[str, dict[str, list[dict[str, float]]]] = defaultdict(
                    lambda: {"fts": [], "semantic": [], "hybrid": []}
                )
                pos_rows: dict[str, list[dict[str, float]]] = {
                    "fts": [],
                    "semantic": [],
                    "hybrid": [],
                }
                neg_rows: dict[str, list[dict[str, float]]] = {
                    "fts": [],
                    "semantic": [],
                    "hybrid": [],
                }

                lat_embed: list[float] = []
                lat_fts: list[float] = []
                lat_vec: list[float] = []
                lat_rrf: list[float] = []
                lat_api: list[float] = []
                mem_samples: list[dict[str, Any]] = []

                for q_idx, qdef in enumerate(AMI_QUERIES):
                    sp_id = speaker_ids[qdef["speaker"]] if "speaker" in qdef else None
                    rel = set(qdef["rel"])

                    t_e0 = time.monotonic()
                    q_res = provider.embed_query(qdef["q"])
                    e_ms = round((time.monotonic() - t_e0) * 1000.0, 2)
                    lat_embed.append(e_ms)

                    with factory() as db:
                        t_f0 = time.monotonic()
                        lex_cands = _fetch_lexical_candidates(
                            db,
                            workspace_id=ws_id,
                            query=qdef["q"],
                            fts_config=settings.search_fts_config,
                            embedding_version=settings.embedding_version,
                            meeting_id=None,
                            speaker_id=sp_id,
                            date_from=None,
                            date_to=None,
                            candidate_limit=40,
                        )
                        f_ms = round((time.monotonic() - t_f0) * 1000.0, 2)
                        lat_fts.append(f_ms)

                        t_v0 = time.monotonic()
                        sem_cands = _fetch_semantic_candidates(
                            db,
                            workspace_id=ws_id,
                            query_vector=q_res.vector,
                            embedding_version=settings.embedding_version,
                            embedding_dim=settings.ollama_embed_dim,
                            meeting_id=None,
                            speaker_id=sp_id,
                            date_from=None,
                            date_to=None,
                            candidate_limit=40,
                        )
                        v_ms = round((time.monotonic() - t_v0) * 1000.0, 2)
                        lat_vec.append(v_ms)

                        t_r0 = time.monotonic()
                        fused = fuse_rrf_rankings(lex_cands, sem_cands, k=settings.search_rrf_k)
                        r_ms = round((time.monotonic() - t_r0) * 1000.0, 2)
                        lat_rrf.append(r_ms)

                    payload: dict[str, Any] = {"query": qdef["q"], "limit": 10}
                    if sp_id is not None:
                        payload["speaker_id"] = str(sp_id)
                    t_a0 = time.monotonic()
                    api_resp = client.post(
                        f"/api/v1/workspaces/{ws_id}/search", json=payload, headers=csrf
                    )
                    a_ms = round((time.monotonic() - t_a0) * 1000.0, 2)
                    assert api_resp.status_code == 200
                    lat_api.append(a_ms)

                    fts_keys = [chunk_key_by_id[c.chunk_id] for c in lex_cands[:10]]
                    sem_keys = [chunk_key_by_id[c.chunk_id] for c in sem_cands[:10]]
                    hyb_keys = [chunk_key_by_id[c.chunk_id] for c in fused[:10]]

                    m_fts = _retrieval_metrics(fts_keys, rel)
                    m_sem = _retrieval_metrics(sem_keys, rel)
                    m_hyb = _retrieval_metrics(hyb_keys, rel)

                    by_cat[qdef["cat"]]["fts"].append(m_fts)
                    by_cat[qdef["cat"]]["semantic"].append(m_sem)
                    by_cat[qdef["cat"]]["hybrid"].append(m_hyb)
                    if rel:
                        pos_rows["fts"].append(m_fts)
                        pos_rows["semantic"].append(m_sem)
                        pos_rows["hybrid"].append(m_hyb)
                    else:
                        neg_rows["fts"].append(m_fts)
                        neg_rows["semantic"].append(m_sem)
                        neg_rows["hybrid"].append(m_hyb)

                    per_query.append(
                        {
                            "id": qdef["id"],
                            "cat": qdef["cat"],
                            "query": qdef["q"],
                            "relevant": sorted(rel),
                            "fts_top5": fts_keys[:5],
                            "sem_top5": sem_keys[:5],
                            "hyb_top5": hyb_keys[:5],
                            "fts_top10": fts_keys,
                            "sem_top10": sem_keys,
                            "hyb_top10": hyb_keys,
                            "fts": m_fts,
                            "semantic": m_sem,
                            "hybrid": m_hyb,
                            "embed_ms": e_ms,
                            "fts_ms": f_ms,
                            "vec_ms": v_ms,
                            "rrf_ms": r_ms,
                            "api_ms": a_ms,
                        }
                    )

                    if q_idx in (0, 4, 9, 14, 20):
                        mem_samples.append(
                            {
                                "after_query": q_idx + 1,
                                "ollama_serve_rss_mib": _proc_rss_mib("ollama serve"),
                                "llama_server_rss_mib": _proc_rss_mib("llama-server"),
                                "docker_db": _docker_db_mem(db_container),
                                "python_self": _self_rss_mib(),
                                "sys_mem_available_mib": _sys_mem_avail_mib(),
                            }
                        )

                results["retrieval_metrics"] = {
                    "positive_query_count": len(pos_rows["hybrid"]),
                    "negative_query_count": len(neg_rows["hybrid"]),
                    "total_chunks": len(chunk_key_by_id),
                    "total_relevant_labels": sum(len(q["rel"]) for q in AMI_QUERIES),
                    "aggregate_positive": {
                        mode: _agg_metrics(pos_rows[mode]) for mode in ("fts", "semantic", "hybrid")
                    },
                    "negative_zero_result_rate": {
                        mode: _agg_metrics(neg_rows[mode])["zero_result"]
                        for mode in ("fts", "semantic", "hybrid")
                    },
                    "by_category": {
                        cat: {
                            mode: _agg_metrics(vals[mode]) for mode in ("fts", "semantic", "hybrid")
                        }
                        for cat, vals in by_cat.items()
                    },
                    "per_query": per_query,
                }
                results["latency_ms"] = {
                    "cold_query_embed": lat_embed[0],
                    "query_embed_all": _stats(lat_embed),
                    "query_embed_after_first": _stats(lat_embed[1:]),
                    "fts_sql": _stats(lat_fts),
                    "vector_sql": _stats(lat_vec),
                    "rrf_fusion": _stats(lat_rrf),
                    "full_api_all": _stats(lat_api),
                    "full_api_after_first": _stats(lat_api[1:]),
                }
                results["memory_over_21_queries"] = mem_samples
                results["post_queries_ollama_ps"] = _ollama_ps()

                lim50_ms: list[float] = []
                for qtext in (
                    "cursor pagination",
                    "waterproof remote",
                    "battery display",
                    "whiteboard animal",
                    "project budget",
                ):
                    t0 = time.monotonic()
                    r50 = client.post(
                        f"/api/v1/workspaces/{ws_id}/search",
                        json={"query": qtext, "limit": 50},
                        headers=csrf,
                    )
                    assert r50.status_code == 200
                    lim50_ms.append(round((time.monotonic() - t0) * 1000.0, 2))
                results["limit_50_api_ms"] = _stats(lim50_ms)

                # PART B: Re-index Reuse, Stale-Index, Fallback & Tenant Isolation
                with factory() as db:
                    enqueue_transcript_embed_job(
                        db,
                        workspace_id=ws_id,
                        meeting_id=mtg_by_code["IS1009a"],
                        transcript_id=tx_by_code["IS1009a"],
                        embedding_model=settings.ollama_embed_model,
                        embedding_version=settings.embedding_version,
                    )
                    db.commit()
                with factory() as db:
                    rj = acquire_next_job(db, worker_id="bench-reuse", stage="embed")
                    assert rj is not None
                    rjid = rj.id
                    db.commit()
                _, rdetail = execute_embed_stage(
                    factory, job_id=rjid, worker_id="bench-reuse", settings=settings
                )

                with factory() as db:
                    stale_row = db.execute(
                        select(TranscriptSearchChunk).where(
                            TranscriptSearchChunk.transcript_id == tx_by_code["TS3003a"],
                            TranscriptSearchChunk.chunk_index == 166,
                        )
                    ).scalar_one()
                    stale_id = stale_row.id
                    stale_row.embedding_stale = True
                    stale_row.embedding = None
                    db.commit()
                stale_resp = client.post(
                    f"/api/v1/workspaces/{ws_id}/search",
                    json={"query": "waterproof", "limit": 10},
                    headers=csrf,
                ).json()
                stale_item = next(
                    (i for i in stale_resp["items"] if i["chunk_id"] == str(stale_id)), None
                )

                dead_provider = OllamaEmbeddingProvider(
                    base_url="http://127.0.0.1:19999", query_timeout_seconds=2
                )
                with factory() as db:
                    fb_res = execute_workspace_search(
                        db,
                        workspace_id=ws_id,
                        query="waterproof",
                        settings=settings,
                        embedding_provider=dead_provider,
                    )

                iso_resp = client.post(
                    f"/api/v1/workspaces/{ws_other_id}/search",
                    json={"query": "cursor pagination"},
                    headers=csrf,
                ).json()

                results["correctness_checks"] = {
                    "reindex_reuse": {
                        "reused_count": rdetail["reused_count"],
                        "embedded_count": rdetail["embedded_count"],
                    },
                    "stale_chunk_in_fts": bool(
                        stale_item
                        and stale_item["match_type"] == "lexical"
                        and stale_item["embedding_stale"] is True
                    ),
                    "stale_chunk_excluded_from_semantic": bool(
                        stale_item and stale_item["scores"]["semantic_rank"] is None
                    ),
                    "fts_fallback_mode": fb_res.effective_mode,
                    "fts_fallback_reason": fb_res.degraded_reason,
                    "fts_fallback_hits": len(fb_res.items),
                    "cross_workspace_hits": len(iso_resp["items"]),
                }

            # Live peak llama-server RSS probe during batch-16 + query embedding
            results["live_batch16_rss_probe"] = _sample_live_batch16_peak_rss(provider)

            # PART C: Separate Synthetic Multilingual Probe
            ml_docs = {
                "en": "We agreed to postpone the database migration until Friday morning.",
                "es": (
                    "Acordamos posponer la migración de la base de datos hasta el viernes "
                    "por la mañana."
                ),
                "it": (
                    "Abbiamo concordato di rinviare la migrazione del database a venerdì mattina."
                ),
                "pt": (
                    "Concordamos em adiar a migração do banco de dados para sexta-feira de manhã."
                ),
                "hi": "हमने डेटाबेस माइग्रेशन को शुक्रवार सुबह तक स्थगित करने पर सहमति जताई।",
            }
            ml_vecs = dict(
                zip(
                    ml_docs.keys(),
                    provider.embed_documents(list(ml_docs.values())).vectors,
                    strict=True,
                )
            )
            ml_probe: dict[str, Any] = {}
            for lang, qtext in (
                ("en", "database migration Friday"),
                ("es", "migración viernes"),
                ("hi", "डेटाबेस माइग्रेशन शुक्रवार"),
            ):
                qv = provider.embed_query(qtext).vector
                sims = {
                    doc_lang: round(
                        sum(a * b for a, b in zip(qv, dv, strict=True))
                        / (math.sqrt(sum(a * a for a in qv)) * math.sqrt(sum(b * b for b in dv))),
                        4,
                    )
                    for doc_lang, dv in ml_vecs.items()
                }
                with factory() as db:
                    en_match = bool(
                        db.execute(
                            text(
                                "SELECT to_tsvector('english', :d) "
                                "@@ websearch_to_tsquery('english', :q)"
                            ),
                            {"d": ml_docs[lang], "q": qtext},
                        ).scalar()
                    )
                    simple_match = bool(
                        db.execute(
                            text(
                                "SELECT to_tsvector('simple', :d) "
                                "@@ websearch_to_tsquery('simple', :q)"
                            ),
                            {"d": ml_docs[lang], "q": qtext},
                        ).scalar()
                    )
                ml_probe[lang] = {
                    "query": qtext,
                    "fts_english_match_own": en_match,
                    "fts_simple_match_own": simple_match,
                    "cosine_similarities": sims,
                    "top1_semantic_lang": max(sims, key=lambda k: sims[k]),
                }
            results["synthetic_multilingual_probe"] = ml_probe
            results["post_ml_ollama_ps"] = _ollama_ps()

            # PART D: Synthetic Scale & EXPLAIN ANALYZE Benchmarks
            scale_results: list[dict[str, Any]] = []
            vocab = [
                "cursor pagination",
                "backup restore",
                "database migration",
                "security audit",
                "speaker diarization",
                "deployment checklist",
                "budget approval",
                "mobile layout",
                "release deadline",
                "latency benchmark",
                "credential rotation",
                "onboarding notes",
            ]
            for target_total in scales:
                with factory() as db:
                    ws_s = Workspace(
                        name=f"Scale {target_total}",
                        slug=f"scale-{target_total}-{uuid.uuid4().hex[:6]}",
                    )
                    ws_minor = Workspace(
                        name=f"Minor {target_total}",
                        slug=f"minor-{target_total}-{uuid.uuid4().hex[:6]}",
                    )
                    db.add_all([ws_s, ws_minor])
                    db.flush()
                    created_ws.extend([ws_s.id, ws_minor.id])

                    mtg_s = Meeting(workspace_id=ws_s.id, title=f"Scale Meeting {target_total}")
                    mtg_m = Meeting(workspace_id=ws_minor.id, title="Minority Tenant Meeting")
                    db.add_all([mtg_s, mtg_m])
                    db.flush()
                    tx_s = Transcript(
                        workspace_id=ws_s.id, meeting_id=mtg_s.id, version=1, is_active=True
                    )
                    tx_m = Transcript(
                        workspace_id=ws_minor.id, meeting_id=mtg_m.id, version=1, is_active=True
                    )
                    db.add_all([tx_s, tx_m])
                    db.flush()

                    minor_count = min(50, max(5, target_total // 20))
                    main_count = target_total - minor_count
                    for owner_ws, owner_mtg, owner_tx, cnt in (
                        (ws_s.id, mtg_s.id, tx_s.id, main_count),
                        (ws_minor.id, mtg_m.id, tx_m.id, minor_count),
                    ):
                        for i in range(cnt):
                            topic = vocab[i % len(vocab)]
                            txt = (
                                f"Synthetic segment {i} discussing {topic} "
                                "and quarterly engineering priorities."
                            )
                            seg_id = uuid.uuid4()
                            chk_id = uuid.uuid4()
                            db.add(
                                TranscriptSegment(
                                    id=seg_id,
                                    workspace_id=owner_ws,
                                    transcript_id=owner_tx,
                                    segment_index=i,
                                    start_ms=i * 1000,
                                    end_ms=i * 1000 + 800,
                                    raw_text=txt,
                                    display_text=txt,
                                )
                            )
                            db.flush()
                            db.add(
                                TranscriptSearchChunk(
                                    id=chk_id,
                                    workspace_id=owner_ws,
                                    meeting_id=owner_mtg,
                                    transcript_id=owner_tx,
                                    primary_segment_id=seg_id,
                                    chunk_index=i,
                                    start_ms=i * 1000,
                                    end_ms=i * 1000 + 800,
                                    content=txt,
                                    content_hash=hashlib.sha256(
                                        f"{owner_tx}:{i}".encode()
                                    ).hexdigest(),
                                    embedding_model="synthetic-bench",
                                    embedding_version="synth-v1",
                                    embedding_dim=CONFIGURED_EMBEDDING_DIM,
                                    embedding=_synth_vec(i if owner_ws == ws_s.id else 100_000 + i),
                                    embedding_stale=False,
                                )
                            )
                            db.flush()
                            db.add(
                                SearchChunkSegment(
                                    chunk_id=chk_id,
                                    segment_id=seg_id,
                                    transcript_id=owner_tx,
                                    workspace_id=owner_ws,
                                    segment_order=0,
                                )
                            )
                            if (i + 1) % 250 == 0:
                                db.commit()
                        db.commit()

                    db.execute(text("ANALYZE transcript_search_chunks"))
                    db.commit()

                    sizes = dict(
                        db.execute(
                            text(
                                """
                                SELECT 'table_total',
                                       pg_size_pretty(pg_total_relation_size('transcript_search_chunks'))
                                UNION ALL
                                SELECT 'table_heap',
                                       pg_size_pretty(pg_relation_size('transcript_search_chunks'))
                                UNION ALL
                                SELECT 'fts_gin',
                                       pg_size_pretty(pg_relation_size('ix_search_chunks_fts_gin'))
                                UNION ALL
                                SELECT 'hnsw_idx',
                                       pg_size_pretty(pg_relation_size('ix_search_chunks_embedding_hnsw'))
                                """
                            )
                        ).all()
                    )

                    qvec = _synth_vec(42)
                    fts_times: list[float] = []
                    vec_times: list[float] = []
                    minor_times: list[float] = []
                    minor_res = []
                    for _ in range(15):
                        t0 = time.monotonic()
                        _fetch_lexical_candidates(
                            db,
                            workspace_id=ws_s.id,
                            query="cursor pagination",
                            fts_config="english",
                            embedding_version="synth-v1",
                            meeting_id=None,
                            speaker_id=None,
                            date_from=None,
                            date_to=None,
                            candidate_limit=40,
                        )
                        fts_times.append((time.monotonic() - t0) * 1000.0)

                        t0 = time.monotonic()
                        _fetch_semantic_candidates(
                            db,
                            workspace_id=ws_s.id,
                            query_vector=qvec,
                            embedding_version="synth-v1",
                            embedding_dim=CONFIGURED_EMBEDDING_DIM,
                            meeting_id=None,
                            speaker_id=None,
                            date_from=None,
                            date_to=None,
                            candidate_limit=40,
                        )
                        vec_times.append((time.monotonic() - t0) * 1000.0)

                        t0 = time.monotonic()
                        minor_res = _fetch_semantic_candidates(
                            db,
                            workspace_id=ws_minor.id,
                            query_vector=qvec,
                            embedding_version="synth-v1",
                            embedding_dim=CONFIGURED_EMBEDDING_DIM,
                            meeting_id=None,
                            speaker_id=None,
                            date_from=None,
                            date_to=None,
                            candidate_limit=40,
                        )
                        minor_times.append((time.monotonic() - t0) * 1000.0)

                    vec_lit = "[" + ",".join(f"{v:.6f}" for v in qvec) + "]"
                    exp_fts = "\n".join(
                        r[0]
                        for r in db.execute(
                            text(
                                """
                                EXPLAIN (ANALYZE, BUFFERS)
                                SELECT id FROM transcript_search_chunks
                                WHERE workspace_id = :ws
                                  AND search_vector @@ websearch_to_tsquery(
                                      'english', 'cursor pagination'
                                  )
                                LIMIT 40
                                """
                            ),
                            {"ws": ws_s.id},
                        ).all()
                    )
                    db.execute(text("SET LOCAL hnsw.iterative_scan = strict_order"))
                    exp_hnsw = "\n".join(
                        r[0]
                        for r in db.execute(
                            text(
                                f"""
                                EXPLAIN (ANALYZE, BUFFERS)
                                SELECT id FROM transcript_search_chunks
                                WHERE workspace_id = :ws
                                  AND embedding_stale = false AND embedding IS NOT NULL
                                ORDER BY embedding <=> CAST(
                                    :qv AS vector({CONFIGURED_EMBEDDING_DIM})
                                ) ASC
                                LIMIT 40
                                """
                            ),
                            {"ws": ws_minor.id, "qv": vec_lit},
                        ).all()
                    )
                    # Redact literal 768-float vector from saved EXPLAIN plan to keep JSON compact.
                    if "Order By:" in exp_hnsw:
                        exp_hnsw = (
                            exp_hnsw.split("Order By:", 1)[0]
                            + "Order By: (embedding <=> <768-d vector>)"
                        )
                    elif "Sort Key:" in exp_hnsw:
                        lines = []
                        for ln in exp_hnsw.splitlines():
                            if "Sort Key:" in ln:
                                lines.append("        Sort Key: ((embedding <=> <768-d vector>))")
                            else:
                                lines.append(ln)
                        exp_hnsw = "\n".join(lines)
                    db.rollback()

                    scale_results.append(
                        {
                            "target_total_chunks": target_total,
                            "minor_tenant_chunks": minor_count,
                            "minor_returned_count": len(minor_res),
                            "sizes": sizes,
                            "docker_db_mem": _docker_db_mem(db_container),
                            "fts_ms": _stats(fts_times),
                            "vec_main_ms": _stats(vec_times),
                            "vec_minor_ms": _stats(minor_times),
                            "explain_fts": exp_fts,
                            "explain_hnsw_minor": exp_hnsw,
                        }
                    )
                    print(
                        f"SCALE {target_total}: vec_p50={_pct(vec_times, 50)}ms "
                        f"minor_p50={_pct(minor_times, 50)}ms "
                        f"mem={scale_results[-1]['docker_db_mem']}"
                    )

                    ws_obj = db.get(Workspace, ws_s.id)
                    wm_obj = db.get(Workspace, ws_minor.id)
                    if ws_obj:
                        db.delete(ws_obj)
                    if wm_obj:
                        db.delete(wm_obj)
                    db.commit()
                    created_ws = [w for w in created_ws if w not in (ws_s.id, ws_minor.id)]

            results["synthetic_scale"] = scale_results
        finally:
            with factory() as db:
                for wid in created_ws:
                    obj = db.get(Workspace, wid)
                    if obj is not None:
                        db.delete(obj)
                db.commit()
            with factory() as db:
                for em in created_emails:
                    db.execute(text("DELETE FROM users WHERE email = :em"), {"em": em})
                db.commit()
            engine.dispose()
            dispose_engine()
            get_settings.cache_clear()

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(results, indent=2), encoding="utf-8")
    print(f"BENCH_DONE -> {output_path}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Run MeetMind Phase 3B.6 search benchmark.")
    parser.add_argument(
        "--corpus",
        type=Path,
        required=True,
        help="Path to ami_corpus.json generated by parse_ami.py.",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=Path(__file__).resolve().parent / "results" / "bench_3b6_results.json",
        help="Path to write raw benchmark JSON results.",
    )
    parser.add_argument(
        "--db-container",
        type=str,
        default="meetmind-db",
        help="Docker container name for PostgreSQL memory sampling (empty to disable).",
    )
    parser.add_argument(
        "--scales",
        nargs="+",
        type=int,
        default=[100, 1000, 5000],
        help="Synthetic scale chunk counts (default: 100 1000 5000).",
    )
    args = parser.parse_args()
    _run_benchmark(
        corpus_path=args.corpus.expanduser().resolve(),
        output_path=args.output.expanduser().resolve(),
        db_container=args.db_container.strip() or None,
        scales=tuple(args.scales),
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
