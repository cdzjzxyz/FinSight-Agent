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

from pydantic import BaseModel, Field

from app.agent.graph import FinSightAgentOrchestrator
from app.config import BASE_DIR
from app.schemas import ChatRequest

DATASET_PATH = BASE_DIR / "eval" / "eval_dataset_60.json"
BLIND_DATASET_PATH = BASE_DIR / "eval" / "eval_blind_30.json"
RESULT_PATH = BASE_DIR / "eval" / "results" / "latest_benchmark.json"
BLIND_RESULT_PATH = BASE_DIR / "eval" / "results" / "blind_benchmark.json"


class FaithfulnessVerdict(BaseModel):
    supported: bool = Field(..., description="回答中的所有核心数字与事实主张是否均有检索/SQL证据支撑")
    score: float = Field(..., ge=0.0, le=1.0, description="证据忠实度得分 0.0~1.0")
    unsupported_claims: list[str] = Field(default_factory=list, description="未被证据支撑的数值或事实表述")
    reason: str = Field(default="", description="一句话简评")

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


def _judge_faithfulness(orch: FinSightAgentOrchestrator, query: str, answer: str, resp: Any) -> FaithfulnessVerdict | None:
    """Use LLM-as-a-Judge to verify whether prose claims match actual retrieved SQL/RAG evidence."""
    if not orch.llm.is_live:
        return None
    evidence_blocks: list[str] = []
    if resp.sql_result and resp.sql_result.success:
        evidence_blocks.append(
            "[SQL 查询与数据库返回（表 financial_annual_metrics 覆盖贵州茅台、宁德时代、比亚迪、美的集团、科大讯飞、恒瑞医药 2022–2025 年报；其中 net_profit_yi/net_profit_yoy_pct 为归母净利润口径）]\n"
            f"SQL: {resp.sql_result.sql}\n"
            f"Rows (count={resp.sql_result.row_count}): {json.dumps(resp.sql_result.rows[:25], ensure_ascii=False)}"
        )
    page_chunk_map: dict[tuple[str, int | None, int | None], list[str]] = {}
    for ch in orch.retriever._v2_chunks:
        key = (ch.company, ch.fiscal_year, ch.page_num)
        page_chunk_map.setdefault(key, []).append(ch.content)
    seen_pages: set[tuple[str, int | None, int | None]] = set()
    for idx, cit in enumerate(resp.citations, 1):
        if cit.source_type == "annual_report":
            key = (cit.company, cit.fiscal_year, cit.page_num)
            if key in seen_pages:
                continue
            seen_pages.add(key)
            full_texts = page_chunk_map.get(key)
            body = "\n---\n".join(full_texts) if full_texts else cit.excerpt
            evidence_blocks.append(f"[年报证据{idx} {cit.label}]\n{body[:2600]}")
    if not evidence_blocks:
        evidence_blocks.append("(无检索/SQL 证据上下文)")
    prompt = (
        f"问题：{query}\n\n"
        f"检索与SQL证据：\n" + "\n\n".join(evidence_blocks) + "\n\n"
        f"系统回答：\n{answer[:2500]}\n\n"
        "请逐项核对「系统回答」中的关键财务数值、公司实体、年代、页码结论，是否全部能在「检索与SQL证据」中找到依据（常规四则运算差值/求和若基于证据内数字算得可算作支撑；若包含证据中完全不存在的事实或额外编造数据则 supported=false 并列出 unsupported_claims）。"
    )
    try:
        verdict, _, _ = orch.llm.chat_structured(
            [
                {"role": "system", "content": "你是严谨的金融问答忠实度（Faithfulness）审计裁判，只根据证据判断事实是否被支撑。"},
                {"role": "user", "content": prompt},
            ],
            FaithfulnessVerdict,
            max_retries=1,
        )
        return verdict
    except Exception as exc:
        return FaithfulnessVerdict(supported=False, score=0.0, unsupported_claims=[f"judge_error:{exc}"], reason="裁判调用失败")


def run_benchmark(
    workers: int = 1,
    suite: str = "regression",
    check_faithfulness: bool = False,
    *,
    orchestrator: FinSightAgentOrchestrator | None = None,
    force_local_llm: bool = False,
    max_questions: int | None = None,
    progress_cb: Any | None = None,
    save_result: bool = True,
) -> dict[str, Any]:
    from app.config import get_settings
    from app.llm.client import LLMClient
    from app.sql.text_to_sql import TextToSQLEngine

    dataset_path = BLIND_DATASET_PATH if suite == "blind" else DATASET_PATH
    result_path = BLIND_RESULT_PATH if suite == "blind" else RESULT_PATH
    raw_dataset = json.loads(dataset_path.read_text(encoding="utf-8"))
    if max_questions and max_questions > 0:
        # Stratified slice across categories so smoke runs cover all question types
        by_cat: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for it in raw_dataset:
            by_cat[it["category"]].append(it)
        picked: list[dict[str, Any]] = []
        round_idx = 0
        while len(picked) < max_questions:
            added = False
            for cat in sorted(by_cat.keys()):
                if round_idx < len(by_cat[cat]) and len(picked) < max_questions:
                    picked.append(by_cat[cat][round_idx])
                    added = True
            if not added:
                break
            round_idx += 1
        dataset = picked
    else:
        dataset = raw_dataset

    base_orch = orchestrator or FinSightAgentOrchestrator()
    base_orch.retriever.ensure_ready()

    if force_local_llm and base_orch.llm.is_live:
        local_settings = get_settings().model_copy(update={"llm_api_key": ""})
        local_llm = LLMClient(local_settings)
        orch = FinSightAgentOrchestrator(
            settings=local_settings,
            retriever=base_orch.retriever,
            sql_engine=TextToSQLEngine(llm_client=local_llm, executor=base_orch.sql_engine.executor, settings=local_settings),
            memory_store=base_orch.memory_store,
            session_store=base_orch.session_store,
            llm_client=local_llm,
            market_client=base_orch.market_client,
        )
    else:
        orch = base_orch

    rounds_to_run = [ROUNDS[-1]] if suite == "blind" else ROUNDS
    total_steps = max(1, len(rounds_to_run) * len(dataset))
    completed_steps = 0
    summary_rows: list[dict[str, Any]] = []
    round_details: dict[str, Any] = {}

    if progress_cb:
        progress_cb(2, f"准备就绪：共 {len(rounds_to_run)} 轮 × {len(dataset)} 题（{'本地证据引擎' if not orch.llm.is_live else '在线大模型'}）")

    for r_idx, (round_key, mode, label) in enumerate(rounds_to_run, 1):
        t_round = time.perf_counter()
        print(f"\n>>> Starting {label} [{suite}] ({len(dataset)} questions, workers={workers})...", flush=True)
        passed = 0
        fact_passed = 0
        cit_passed = 0
        faith_scores: list[float] = []
        faith_supported = 0
        latencies: list[float] = []
        ttfts: list[float] = []
        cat_stats: dict[str, dict[str, int]] = defaultdict(lambda: {"total": 0, "pass": 0, "fact_pass": 0})
        bad_cases: list[dict[str, Any]] = []

        def _eval_one(item: dict[str, Any]) -> tuple[dict[str, Any], Any, FaithfulnessVerdict | None]:
            req = ChatRequest(
                query=item["query"],
                session_id=f"eval-{suite}-{round_key}-{item['id']}",
                user_id="eval-runner",
                mode=mode,  # type: ignore[arg-type]
                use_cache=False,
            )
            resp = orch.run(req)
            verdict: FaithfulnessVerdict | None = None
            if check_faithfulness and round_key == "v3_langgraph_dual_engine" and not item.get("require_refusal"):
                verdict = _judge_faithfulness(orch, item["query"], resp.answer, resp)
            return item, resp, verdict

        results_ordered: list[tuple[dict[str, Any], Any, FaithfulnessVerdict | None]] = []
        if workers > 1:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                fut_map = {pool.submit(_eval_one, item): idx for idx, item in enumerate(dataset)}
                buf: dict[int, tuple[dict[str, Any], Any, FaithfulnessVerdict | None]] = {}
                done_cnt = 0
                for fut in as_completed(fut_map):
                    idx = fut_map[fut]
                    buf[idx] = fut.result()
                    done_cnt += 1
                    completed_steps += 1
                    if progress_cb and (done_cnt % 2 == 0 or done_cnt == len(dataset)):
                        pct = min(98, int((completed_steps / total_steps) * 95) + 2)
                        progress_cb(pct, f"R{r_idx}/{len(rounds_to_run)} {label}：{done_cnt}/{len(dataset)} 题完成")
                    if done_cnt % 15 == 0 or done_cnt == len(dataset):
                        print(f"    [{round_key}] {done_cnt}/{len(dataset)} done ({time.perf_counter() - t_round:.1f}s)", flush=True)
                results_ordered = [buf[i] for i in range(len(dataset))]
        else:
            for done_cnt, item in enumerate(dataset, 1):
                results_ordered.append(_eval_one(item))
                completed_steps += 1
                if progress_cb and (done_cnt % 2 == 0 or done_cnt == len(dataset)):
                    pct = min(98, int((completed_steps / total_steps) * 95) + 2)
                    progress_cb(pct, f"R{r_idx}/{len(rounds_to_run)} {label}：{done_cnt}/{len(dataset)} 题完成")
                if done_cnt % 15 == 0 or done_cnt == len(dataset):
                    print(f"    [{round_key}] {done_cnt}/{len(dataset)} done ({time.perf_counter() - t_round:.1f}s)", flush=True)

        for item, resp, verdict in results_ordered:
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
            if verdict is not None:
                faith_scores.append(verdict.score)
                if verdict.supported:
                    faith_supported += 1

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
                        "faithfulness": verdict.model_dump() if verdict else None,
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
            "citation_attach_rate_pct": round(cit_passed / n * 100, 2),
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
        if faith_scores:
            row["faithfulness_evaluated"] = len(faith_scores)
            row["faithfulness_supported"] = faith_supported
            row["faithfulness_rate_pct"] = round(faith_supported / len(faith_scores) * 100, 2)
            row["faithfulness_avg_score"] = round(statistics.mean(faith_scores), 3)
        summary_rows.append(row)
        round_details[round_key] = {
            "summary": row,
            "bad_case_count": len(bad_cases),
            "bad_cases": bad_cases,
            "faithfulness_failures": [
                {
                    "id": item["id"],
                    "query": item["query"],
                    "verdict": verdict.model_dump(),
                }
                for item, _, verdict in results_ordered
                if verdict is not None and not verdict.supported
            ],
        }

    comp_rows, avail_years = orch.sql_engine.get_covered_metadata()
    pdf_dir = Path(orch.settings.pdf_dir)
    pdf_count = len(list(pdf_dir.glob("*.pdf"))) if pdf_dir.exists() else 0
    yr_span = f"{avail_years[0]}-{avail_years[-1]}" if len(avail_years) >= 2 else (str(avail_years[0]) if avail_years else "N/A")

    report = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "suite": "smoke" if max_questions else suite,
        "llm_mode": "live_llm" if orch.llm.is_live else "grounded_local",
        "dataset_size": len(dataset),
        "corpus": {
            "companies": len(comp_rows),
            "official_cninfo_pdfs": pdf_count,
            "audited_financial_years": yr_span,
            "v2_rag_chunks": len(orch.retriever._v2_chunks),
        },
        "summary": summary_rows,
        "details": round_details,
    }
    if save_result:
        result_path.parent.mkdir(parents=True, exist_ok=True)
        result_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    if progress_cb:
        final_acc = summary_rows[-1]["overall_accuracy_pct"] if summary_rows else 0
        progress_cb(100, f"测评完成：{len(dataset)} 题 · 终轮准确率 {final_acc}%")
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description="FinSight-Agent Regression & Blind Benchmark Runner")
    parser.add_argument("--workers", type=int, default=6, help="Concurrent evaluation workers (default: 6)")
    parser.add_argument("--suite", choices=["regression", "blind"], default="regression", help="Which dataset to run")
    parser.add_argument("--faithfulness", action="store_true", help="Enable LLM-as-a-Judge faithfulness audit on Round 3")
    args = parser.parse_args()
    out_path = BLIND_RESULT_PATH if args.suite == "blind" else RESULT_PATH
    report = run_benchmark(
        workers=max(1, args.workers),
        suite=args.suite,
        check_faithfulness=args.faithfulness or args.suite == "blind",
    )
    print(f"\n================ FinSight-Agent [{args.suite}] Benchmark ================")
    print(f"Mode: {report['llm_mode']} | Dataset: {report['dataset_size']} questions | PDFs: 12 real CNINFO reports\n")
    for row in report["summary"]:
        faith_str = f" | Faithfulness={row['faithfulness_rate_pct']}%({row['faithfulness_supported']}/{row['faithfulness_evaluated']})" if "faithfulness_rate_pct" in row else ""
        print(
            f"[{row['round']}] Acc={row['overall_accuracy_pct']}% ({row['passed']}/{row['total_questions']}) | "
            f"Fact={row['fact_accuracy_pct']}% | CitAttach={row['citation_attach_rate_pct']}%{faith_str} | "
            f"AvgLat={row['avg_latency_ms']}ms | P95={row['p95_latency_ms']}ms | TTFT={row['avg_ttft_ms']}ms"
        )
        cats = " | ".join(f"{k}:{v['pass']}/{v['total']}({v['accuracy_pct']}%)" for k, v in row["by_category"].items())
        print(f"    {cats}")
    v3_bad = report["details"]["v3_langgraph_dual_engine"]["bad_cases"]
    if v3_bad:
        print(f"\nRound 3 Bad Cases ({len(v3_bad)}):")
        for bc in v3_bad[:15]:
            print(f"  - {bc['id']} ({bc['category']}): {bc['attribution']} | {bc['query']}")
    v3_faith_bad = report["details"]["v3_langgraph_dual_engine"].get("faithfulness_failures", [])
    if v3_faith_bad:
        print(f"\nFaithfulness Unsupported Cases ({len(v3_faith_bad)}):")
        for fb in v3_faith_bad[:10]:
            print(f"  - {fb['id']}: {fb['verdict']['reason']} | claims={fb['verdict']['unsupported_claims']}")
    print(f"\nSaved full benchmark report to: {out_path}")


if __name__ == "__main__":
    main()
