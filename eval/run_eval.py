"""
Automated 60-Question 3-Round Benchmark & Bad Case Attribution Runner for FinSight-Agent.

Compares 3 genuine progressive iterations over the exact same 60 real A-share questions:
  Round 1 (v1_pure_vector)          : Naive fixed-char chunking + Pure ChromaDB Vector Search (no SQL, no BM25, no Rerank)
  Round 2 (v2_hybrid_rerank)        : pdfplumber Table-Aware Markdown + BM25/ChromaDB RRF + Rerank (still RAG-only, no SQL)
  Round 3 (v3_langgraph_dual_engine): Full LangGraph Planner + Read-Only Text-to-SQL (with AST Guardrail & Reflection)
                                      + Table-Aware Hybrid RAG + Rerank + Citation Grounding

Usage:
    python -m eval.run_eval
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import re
import statistics
import time
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any

from app.agent.graph import FinSightAgentOrchestrator
from app.config import BASE_DIR
from app.schemas import ChatRequest

DATASET_PATH = BASE_DIR / "eval" / "eval_dataset_60.json"
RESULT_PATH = BASE_DIR / "eval" / "results" / "latest_benchmark.json"

ROUNDS = [
    ("v1_pure_vector", "pure_vector", "Round 1: 朴素切片 + 纯向量检索"),
    ("v2_hybrid_rerank", "hybrid_rag", "Round 2: 表格Markdown + BM25/向量 + Rerank"),
    ("v3_langgraph_dual_engine", "dual_engine", "Round 3: LangGraph 双引擎 (SQL + 混合RAG)"),
]


def _normalize_text(text: str) -> str:
    return re.sub(r"\s+", " ", text).replace("，", ",").strip()


def _check_fact_groups(answer: str, fact_groups: list[list[str]]) -> tuple[bool, list[str]]:
    norm_ans = _normalize_text(answer)
    # Also check comma-stripped numeric matching (e.g., 170360448000 vs 170,360,448,000)
    compact_ans = norm_ans.replace(",", "")
    missing: list[str] = []
    for group in fact_groups:
        hit = False
        for alias in group:
            a_norm = _normalize_text(alias)
            if a_norm in norm_ans or a_norm.replace(",", "") in compact_ans:
                hit = True
                break
        if not hit:
            missing.append("/".join(group))
    return len(missing) == 0, missing


def _check_citation(resp_citations: list[dict[str, Any]], require_page_citation: bool, expected_companies: list[str]) -> bool:
    if not resp_citations:
        return False
    if require_page_citation:
        page_cits = [c for c in resp_citations if c.get("source_type") == "annual_report" and c.get("page_num")]
        if not page_cits:
            return False
        if expected_companies:
            return any(c.get("company") in expected_companies for c in page_cits)
        return True
    # Quantitative SQL or annual report citation is valid
    return any(
        c.get("source_type") == "financial_db"
        or (c.get("source_type") == "annual_report" and (not expected_companies or c.get("company") in expected_companies))
        for c in resp_citations
    )


def _classify_bad_case(item: dict[str, Any], round_key: str, fact_ok: bool, cit_ok: bool, missing: list[str]) -> str:
    cat = item["category"]
    if not cit_ok and fact_ok:
        return "missing_or_wrong_citation"
    if round_key == "v1_pure_vector":
        if cat in {"A_single_metric", "B_compare_rank"}:
            return "rag_cannot_aggregate_or_missing_year"
        return "naive_chunking_table_broken_or_vector_miss"
    if round_key == "v2_hybrid_rerank":
        if cat in {"A_single_metric", "B_compare_rank", "D_hybrid_research"}:
            return "no_sql_engine_for_exact_metric_or_aggregation"
        return "rag_retrieval_or_ranking_miss"
    return f"dual_engine_miss:missing={','.join(missing)}"


def run_benchmark(workers: int = 1) -> dict[str, Any]:
    dataset = json.loads(DATASET_PATH.read_text(encoding="utf-8"))
    orch = FinSightAgentOrchestrator()
    orch.retriever.ensure_ready()

    summary_rows: list[dict[str, Any]] = []
    round_details: dict[str, Any] = {}

    for round_key, mode, label in ROUNDS:
        t_round = time.perf_counter()
        print(f"\n>>> Starting {label} ({len(dataset)} questions, workers={workers})...", flush=True)
        passed = 0
        fact_passed = 0
        cit_passed = 0
        latencies: list[float] = []
        ttfts: list[float] = []
        cat_stats: dict[str, dict[str, int]] = defaultdict(lambda: {"total": 0, "pass": 0, "fact_pass": 0})
        bad_cases: list[dict[str, Any]] = []

        def _eval_one(item: dict[str, Any]) -> tuple[dict[str, Any], Any]:
            req = ChatRequest(
                query=item["query"],
                session_id=f"eval-{round_key}-{item['id']}",
                user_id="eval-runner",
                mode=mode,  # type: ignore[arg-type]
                use_cache=False,
            )
            return item, orch.run(req)

        results_ordered: list[tuple[dict[str, Any], Any]] = []
        if workers > 1:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                fut_map = {pool.submit(_eval_one, item): idx for idx, item in enumerate(dataset)}
                buf: dict[int, tuple[dict[str, Any], Any]] = {}
                done_cnt = 0
                for fut in as_completed(fut_map):
                    idx = fut_map[fut]
                    buf[idx] = fut.result()
                    done_cnt += 1
                    if done_cnt % 15 == 0 or done_cnt == len(dataset):
                        print(f"    [{round_key}] {done_cnt}/{len(dataset)} done ({time.perf_counter() - t_round:.1f}s)", flush=True)
                results_ordered = [buf[i] for i in range(len(dataset))]
        else:
            for done_cnt, item in enumerate(dataset, 1):
                results_ordered.append(_eval_one(item))
                if done_cnt % 15 == 0 or done_cnt == len(dataset):
                    print(f"    [{round_key}] {done_cnt}/{len(dataset)} done ({time.perf_counter() - t_round:.1f}s)", flush=True)

        for item, resp in results_ordered:
            latencies.append(resp.total_latency_ms)
            ttfts.append(resp.ttft_ms)

            fact_ok, missing = _check_fact_groups(resp.answer, item["expected_facts"])
            if item.get("require_refusal"):
                cit_ok = resp.intent == "out_of_scope"
            else:
                cit_ok = _check_citation(
                    [c.model_dump() for c in resp.citations],
                    require_page_citation=item["require_page_citation"],
                    expected_companies=item["expected_companies"],
                )
            is_pass = fact_ok and cit_ok

            cat = item["category"]
            cat_stats[cat]["total"] += 1
            if fact_ok:
                fact_passed += 1
                cat_stats[cat]["fact_pass"] += 1
            if cit_ok:
                cit_passed += 1
            if is_pass:
                passed += 1
                cat_stats[cat]["pass"] += 1
            else:
                bad_cases.append(
                    {
                        "id": item["id"],
                        "category": cat,
                        "query": item["query"],
                        "intent": resp.intent,
                        "fact_ok": fact_ok,
                        "citation_ok": cit_ok,
                        "missing_facts": missing,
                        "attribution": _classify_bad_case(item, round_key, fact_ok, cit_ok, missing),
                    }
                )

        n = len(dataset)
        sorted_lat = sorted(latencies)
        p95_lat = sorted_lat[min(n - 1, int(n * 0.95))]
        row = {
            "round": round_key,
            "label": label,
            "total_questions": n,
            "passed": passed,
            "overall_accuracy_pct": round(passed / n * 100, 2),
            "fact_accuracy_pct": round(fact_passed / n * 100, 2),
            "citation_rate_pct": round(cit_passed / n * 100, 2),
            "avg_latency_ms": round(statistics.mean(latencies), 2),
            "p95_latency_ms": round(p95_lat, 2),
            "avg_ttft_ms": round(statistics.mean(ttfts), 2),
            "round_wall_seconds": round(time.perf_counter() - t_round, 2),
            "by_category": {
                k: {
                    "pass": v["pass"],
                    "total": v["total"],
                    "accuracy_pct": round(v["pass"] / v["total"] * 100, 2),
                }
                for k, v in sorted(cat_stats.items())
            },
        }
        summary_rows.append(row)
        round_details[round_key] = {
            "summary": row,
            "bad_case_count": len(bad_cases),
            "bad_cases": bad_cases,
        }

    report = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "llm_mode": "live_llm" if orch.llm.is_live else "grounded_local",
        "dataset_size": len(dataset),
        "corpus": {
            "companies": 6,
            "official_cninfo_pdfs": 12,
            "audited_financial_years": "2022-2025",
            "v2_rag_chunks": len(orch.retriever._v2_chunks),
        },
        "summary": summary_rows,
        "details": round_details,
    }
    RESULT_PATH.parent.mkdir(parents=True, exist_ok=True)
    RESULT_PATH.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description="FinSight-Agent 60-Question 3-Round Benchmark")
    parser.add_argument("--workers", type=int, default=6, help="Concurrent evaluation workers (default: 6)")
    args = parser.parse_args()
    report = run_benchmark(workers=max(1, args.workers))
    print("\n================ FinSight-Agent 60-Question 3-Round Benchmark ================")
    print(f"Mode: {report['llm_mode']} | Dataset: {report['dataset_size']} questions | PDFs: 12 real CNINFO reports\n")
    for row in report["summary"]:
        print(
            f"[{row['round']}] Acc={row['overall_accuracy_pct']}% ({row['passed']}/{row['total_questions']}) | "
            f"Fact={row['fact_accuracy_pct']}% | Cit={row['citation_rate_pct']}% | "
            f"AvgLat={row['avg_latency_ms']}ms | P95={row['p95_latency_ms']}ms | TTFT={row['avg_ttft_ms']}ms"
        )
        cats = " | ".join(f"{k}:{v['pass']}/{v['total']}({v['accuracy_pct']}%)" for k, v in row["by_category"].items())
        print(f"    {cats}")
    v3_bad = report["details"]["v3_langgraph_dual_engine"]["bad_cases"]
    if v3_bad:
        print(f"\nRound 3 Bad Cases ({len(v3_bad)}):")
        for bc in v3_bad[:10]:
            print(f"  - {bc['id']} ({bc['category']}): {bc['attribution']} | {bc['query']}")
    print(f"\nSaved full benchmark report to: {RESULT_PATH}")


if __name__ == "__main__":
    main()
