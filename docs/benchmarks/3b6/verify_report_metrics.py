#!/usr/bin/env python3
"""Independently verify aggregate & category metrics inside bench_3b6_results.json."""

from __future__ import annotations

import argparse
import json
import math
from collections import defaultdict
from pathlib import Path

MODES = ("fts", "semantic", "hybrid")
METRIC_KEYS = ("recall_5", "recall_10", "precision_5", "mrr", "ndcg_10", "zero_result")


def recompute(returned: list[str], relevant: set[str]) -> dict[str, float]:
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
    mrr = next((1.0 / i for i, r in enumerate(top10, 1) if r in relevant), 0.0)
    dcg = sum(1.0 / math.log2(i + 1) for i, r in enumerate(top10, 1) if r in relevant)
    idcg = sum(1.0 / math.log2(i + 1) for i in range(1, min(len(relevant), 10) + 1))
    return {
        "recall_5": hits5 / len(relevant),
        "recall_10": hits10 / len(relevant),
        "precision_5": hits5 / 5.0,
        "mrr": mrr,
        "ndcg_10": dcg / idcg if idcg > 0 else 0.0,
        "zero_result": 1.0 if len(returned) == 0 else 0.0,
    }


def avg(rows: list[dict[str, float]]) -> dict[str, float]:
    return {k: round(sum(r[k] for r in rows) / len(rows), 4) for k in METRIC_KEYS}


def main() -> int:
    parser = argparse.ArgumentParser(description="Verify bench_3b6_results.json metric math.")
    parser.add_argument(
        "results_json",
        type=Path,
        nargs="?",
        default=Path(__file__).resolve().parent / "results" / "bench_3b6_results.json",
    )
    args = parser.parse_args()
    data = json.loads(args.results_json.read_text(encoding="utf-8"))
    rm = data["retrieval_metrics"]
    per_query = rm["per_query"]

    total_labels = sum(len(q["relevant"]) for q in per_query)
    assert total_labels == rm["total_relevant_labels"], (
        f"Label count mismatch: {total_labels} != {rm['total_relevant_labels']}"
    )

    pos = {m: [] for m in MODES}
    neg = {m: [] for m in MODES}
    by_cat: dict[str, dict[str, list[dict[str, float]]]] = defaultdict(
        lambda: {m: [] for m in MODES}
    )

    for q in per_query:
        rel = set(q["relevant"])
        for mode, top_key in (
            ("fts", "fts_top10"),
            ("semantic", "sem_top10"),
            ("hybrid", "hyb_top10"),
        ):
            # Backward-compatible check if older JSON only stored top5.
            returned = q.get(top_key, q[f"{'hyb' if mode == 'hybrid' else mode[:3]}_top5"])
            m = recompute(returned, rel)
            for k in METRIC_KEYS:
                assert abs(m[k] - q[mode][k]) < 1e-9, (
                    f"{q['id']} {mode}.{k} mismatch: {m[k]} != {q[mode][k]}"
                )
            by_cat[q["cat"]][mode].append(m)
            (pos if rel else neg)[mode].append(m)

    for mode in MODES:
        got = avg(pos[mode])
        exp = rm["aggregate_positive"][mode]
        for k in METRIC_KEYS:
            assert got[k] == exp[k], f"aggregate {mode}.{k}: {got[k]} != {exp[k]}"
        neg_zero = round(sum(r["zero_result"] for r in neg[mode]) / len(neg[mode]), 4)
        assert neg_zero == rm["negative_zero_result_rate"][mode], (
            f"negative zero_result {mode}: {neg_zero} != {rm['negative_zero_result_rate'][mode]}"
        )

    for cat, vals in by_cat.items():
        for mode in MODES:
            got = avg(vals[mode])
            exp = rm["by_category"][cat][mode]
            for k in METRIC_KEYS:
                assert got[k] == exp[k], f"{cat}.{mode}.{k}: {got[k]} != {exp[k]}"

    print(
        f"VERIFIED_OK: {len(pos['hybrid'])} positive + {len(neg['hybrid'])} negative queries, "
        f"{total_labels} labels, all aggregate & category metrics match."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
