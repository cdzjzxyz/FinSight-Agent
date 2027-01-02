"""
FinSight-Agent FastAPI Application.

Endpoints:
- GET  /                    : Built-in interactive Financial Research SSE Console
- GET  /api/health          : Service health, DB/Redis/Chroma/LLM mode diagnostics
- GET  /api/companies       : Covered A-share companies and 2022-2025 metrics
- POST /api/chat            : Full structured LangGraph Agent response
- POST /api/chat/stream     : True SSE streaming (plan -> trace -> sql -> citations -> token -> done)
- GET  /api/memory/{user_id}: List persistent Mem0-inspired user preferences
- POST /api/memory/{user_id}: Upsert a user preference fact
- DELETE /api/memory/{user_id}/{fact_id}: Delete a memory fact
- GET  /api/eval/summary    : Latest 60-question 3-round benchmark report
"""

from __future__ import annotations

import asyncio
from datetime import datetime
import json
import threading
import time
from functools import lru_cache
from pathlib import Path
from typing import Any, AsyncGenerator, Literal

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from app.agent.graph import FinSightAgentOrchestrator
from app.config import BASE_DIR, get_settings
from app.ingest.service import CompanyIngestManager
from app.llm.client import LLMClient
from app.schemas import ChatRequest, ChatResponse
from app.sql.text_to_sql import register_dynamic_company

app = FastAPI(
    title="FinSight-Agent API",
    description="A股财报深度解析与多 Agent 智能投研服务（LangGraph + Read-Only Text-to-SQL + Hybrid RAG + MCP）",
    version="1.0.0",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

STATIC_DIR = Path(__file__).resolve().parent / "static"
STATIC_INDEX = STATIC_DIR / "index.html"
LATEST_BENCHMARK = BASE_DIR / "eval" / "results" / "latest_benchmark.json"

app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


_ORCH_LOCK = threading.Lock()
_ORCH_INSTANCE: FinSightAgentOrchestrator | None = None


def get_orchestrator() -> FinSightAgentOrchestrator:
    global _ORCH_INSTANCE
    if _ORCH_INSTANCE is not None:
        return _ORCH_INSTANCE
    with _ORCH_LOCK:
        if _ORCH_INSTANCE is not None:
            return _ORCH_INSTANCE
        orch = FinSightAgentOrchestrator()
        orch.retriever.ensure_ready()
        comp_res = orch.sql_engine.executor.execute_readonly(
            "SELECT stock_code, company_name FROM companies LIMIT 200"
        )
        if comp_res.success:
            for row in comp_res.rows:
                register_dynamic_company(str(row.get("stock_code", "")), str(row.get("company_name", "")))
        _ORCH_INSTANCE = orch
        return _ORCH_INSTANCE


def _clear_orchestrator_cache() -> None:
    global _ORCH_INSTANCE
    with _ORCH_LOCK:
        _ORCH_INSTANCE = None


get_orchestrator.cache_clear = _clear_orchestrator_cache  # type: ignore[attr-defined]


@lru_cache(maxsize=1)
def get_ingest_manager() -> CompanyIngestManager:
    def _rebuild_rag(_company: dict[str, str]) -> dict[str, Any]:
        orch = get_orchestrator()
        info = orch.retriever.build_indexes(force_rebuild=True)
        return info

    return CompanyIngestManager(on_indexed=_rebuild_rag)


class CompanyIngestRequest(BaseModel):
    stock_code: str = Field(..., min_length=6, max_length=6, description="6位A股代码，例如 601318")
    years: list[int] = Field(
        default_factory=lambda: [datetime.now().year - 2, datetime.now().year - 1],
        description="需要拉取年报摘要 PDF 的财年列表（动态默认为最近两个财年）",
    )


class MemoryUpsertRequest(BaseModel):
    category: Literal["watchlist", "metric_preference", "risk_profile", "general"] = "general"
    content: str = Field(..., min_length=2, max_length=300)
    slot_key: str | None = None


class SQLSandboxRequest(BaseModel):
    sql: str = Field(..., min_length=1, max_length=2000)


class LLMConfigRequest(BaseModel):
    api_key: str = Field(default="")
    base_url: str = Field(default="https://api.deepseek.com")
    model: str = Field(default="deepseek-chat")


def _sse_event(event: str, data: Any) -> str:
    payload = json.dumps(data, ensure_ascii=False)
    return f"event: {event}\ndata: {payload}\n\n"


@app.get("/", include_in_schema=False)
def serve_console():
    if STATIC_INDEX.exists():
        return FileResponse(STATIC_INDEX)
    return {"service": "FinSight-Agent", "docs": "/docs"}


@app.get("/api/health")
def health() -> dict[str, Any]:
    settings = get_settings()
    orch = get_orchestrator()
    db_check = orch.sql_engine.executor.execute_readonly(
        "SELECT COUNT(*) AS cnt, MIN(fiscal_year) AS min_year, MAX(fiscal_year) AS max_year "
        "FROM financial_annual_metrics LIMIT 1"
    )
    comp_check = orch.sql_engine.executor.execute_readonly(
        "SELECT COUNT(*) AS cnt FROM companies LIMIT 1"
    )
    pdf_dir = Path(settings.pdf_dir)
    pdf_count = len(list(pdf_dir.glob("*.pdf"))) if pdf_dir.exists() else 0
    row = db_check.rows[0] if db_check.success and db_check.rows else {}
    return {
        "status": "ok" if db_check.success else "degraded",
        "llm_mode": "live_llm" if orch.llm.is_live else "grounded_local",
        "llm_model": settings.llm_model if orch.llm.is_live else "grounded-local-engine",
        "database_dialect": orch.sql_engine.executor.engine.dialect.name,
        "company_count": comp_check.rows[0]["cnt"] if comp_check.success and comp_check.rows else 0,
        "financial_rows": row.get("cnt", 0),
        "min_year": row.get("min_year"),
        "max_year": row.get("max_year"),
        "pdf_count": pdf_count,
        "rag_chunks_v2": len(orch.retriever._v2_chunks),
        "embedding_backend": orch.retriever.embedder_v2.backend_name,
        "session_cache_backend": orch.session_store.backend,
    }


@app.get("/api/companies")
def list_companies() -> dict[str, Any]:
    from sqlalchemy import text

    orch = get_orchestrator()
    engine = orch.sql_engine.executor.engine
    with engine.connect() as conn:
        comp_rows = [
            dict(r._mapping)
            for r in conn.execute(
                text(
                    "SELECT stock_code, company_name, full_name, exchange, industry, headquarters "
                    "FROM companies ORDER BY stock_code LIMIT 200"
                )
            )
        ]
        met_rows = [
            dict(r._mapping)
            for r in conn.execute(
                text(
                    "SELECT stock_code, company_name, fiscal_year, revenue_yi, revenue_yoy_pct, "
                    "net_profit_yi, net_profit_yoy_pct, gross_margin_pct, roe_pct, rd_expense_yi, "
                    "rd_ratio_pct, operating_cashflow_yi, debt_ratio_pct "
                    "FROM financial_annual_metrics ORDER BY stock_code, fiscal_year LIMIT 1000"
                )
            )
        ]
    return {
        "companies": comp_rows,
        "metrics": met_rows,
    }


@app.post("/api/companies/ingest", status_code=202)
def ingest_company(body: CompanyIngestRequest) -> dict[str, Any]:
    """Queue asynchronous CNINFO PDF + AkShare metrics ingestion for any A-share stock."""
    mgr = get_ingest_manager()
    try:
        job = mgr.submit(body.stock_code, years=body.years, run_async=True)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return job.to_dict()


@app.get("/api/companies/ingest")
def list_ingest_jobs() -> dict[str, Any]:
    mgr = get_ingest_manager()
    return {"jobs": mgr.list_recent()}


@app.get("/api/companies/ingest/{job_id}")
def get_ingest_job(job_id: str) -> dict[str, Any]:
    mgr = get_ingest_manager()
    job = mgr.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Ingest job not found")
    return job.to_dict()


@app.get("/api/market/search")
def search_a_share_stocks(q: str = Query(..., min_length=1, max_length=32), limit: int = Query(8, ge=1, le=20)) -> dict[str, Any]:
    """Instant autocomplete search across all 6,000+ A-share stocks by code or Chinese short name."""
    orch = get_orchestrator()
    items = orch.market_client.search_stocks(q, limit=limit)
    return {"query": q, "items": items}


@app.get("/api/market/quotes")
def batch_live_quotes(codes: str = Query(default="")) -> dict[str, Any]:
    """Fetch batch live quotes for specified stock codes, or all covered DB companies when omitted."""
    orch = get_orchestrator()
    if codes.strip():
        code_list = [c.strip() for c in codes.split(",") if c.strip()]
    else:
        comp_rows, _ = orch.sql_engine.get_covered_metadata()
        code_list = [str(r["stock_code"]) for r in comp_rows if r.get("stock_code")]
    quotes = orch.market_client.fetch_batch_quotes(code_list)
    return {"quotes": quotes}


@app.get("/api/market/snapshot/{stock_code}")
def get_live_market_snapshot(stock_code: str) -> dict[str, Any]:
    """Fetch live quote, multi-year audited financials, and latest CNINFO announcements for any A-share stock."""
    clean = stock_code.strip()
    if len(clean) != 6 or not clean.isdigit():
        raise HTTPException(status_code=400, detail="请输入 6 位数字 A 股代码（例如 601012）")
    orch = get_orchestrator()
    return orch.market_client.get_snapshot(clean)


@app.get("/api/market/overview")
def get_market_overview() -> dict[str, Any]:
    """Live full-market A-share indices, advance/decline breadth, and Eastmoney sector heat."""
    orch = get_orchestrator()
    return orch.market_client.fetch_market_overview()


@app.get("/api/market/leaderboard")
def get_market_leaderboard(
    sort: Literal["amount", "gainers", "losers", "turnover"] = Query("amount"),
    limit: int = Query(20, ge=5, le=40),
) -> dict[str, Any]:
    """Live full-market A-share leaderboard (turnover amount, gainers, losers, turnover ratio)."""
    orch = get_orchestrator()
    items = orch.market_client.fetch_leaderboard(sort=sort, limit=limit)
    return {"sort": sort, "items": items}


@app.get("/api/market/kline/{stock_code}")
def get_stock_kline(
    stock_code: str,
    days: int = Query(120, ge=30, le=250),
) -> dict[str, Any]:
    """Forward-adjusted daily OHLCV K-line with MA5/MA10/MA20/MA60 for any A-share stock."""
    clean = stock_code.strip()
    if len(clean) != 6 or not clean.isdigit():
        raise HTTPException(status_code=400, detail="请输入 6 位数字 A 股代码")
    orch = get_orchestrator()
    return orch.market_client.fetch_kline(clean, days=days)


@app.get("/api/market/announcements")
def get_global_announcements(
    keyword: str = Query(default="", max_length=32),
    category: str = Query(default="", max_length=16),
    page_size: int = Query(25, ge=5, le=40),
) -> dict[str, Any]:
    """Live market-wide A-share official announcements feed."""
    orch = get_orchestrator()
    items = orch.market_client.fetch_global_announcements(
        keyword=keyword, category=category, page_size=page_size
    )
    return {"items": items}


@app.get("/api/sql/schema")
def get_sql_schema() -> dict[str, Any]:
    """Inspect live SQL database tables, columns, row counts, and dynamic query context."""
    from sqlalchemy import inspect, text

    orch = get_orchestrator()
    engine = orch.sql_engine.executor.engine
    insp = inspect(engine)
    tables: list[dict[str, Any]] = []
    with engine.connect() as conn:
        for tname in sorted(insp.get_table_names()):
            if tname.startswith("sqlite_"):
                continue
            cols = [
                {"name": c["name"], "type": str(c["type"])}
                for c in insp.get_columns(tname)
            ]
            cnt_row = conn.execute(text(f'SELECT COUNT(*) FROM "{tname}"')).scalar()
            tables.append({"table": tname, "row_count": int(cnt_row or 0), "columns": cols})
        yr_row = conn.execute(
            text("SELECT MIN(fiscal_year), MAX(fiscal_year) FROM financial_annual_metrics")
        ).fetchone()
    return {
        "dialect": engine.dialect.name,
        "tables": tables,
        "min_year": yr_row[0] if yr_row else None,
        "max_year": yr_row[1] if yr_row else None,
    }


@app.post("/api/chat", response_model=ChatResponse)
def chat(req: ChatRequest) -> ChatResponse:
    orch = get_orchestrator()
    return orch.run(req)


@app.post("/api/chat/stream")
async def chat_stream(req: ChatRequest) -> StreamingResponse:
    orch = get_orchestrator()

    async def event_generator() -> AsyncGenerator[str, None]:
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[tuple[str, Any] | None] = asyncio.Queue()
        stream_error: list[BaseException] = []

        def _producer() -> None:
            try:
                for event_name, payload in orch.stream_events(req):
                    loop.call_soon_threadsafe(queue.put_nowait, (event_name, payload))
            except BaseException as exc:  # pragma: no cover - surfaced to SSE consumer
                stream_error.append(exc)
            finally:
                loop.call_soon_threadsafe(queue.put_nowait, None)

        yield _sse_event("status", {"stage": "running", "message": "正在执行记忆召回与任务规划..."})
        worker = loop.run_in_executor(None, _producer)

        try:
            while True:
                item = await queue.get()
                if item is None:
                    break
                event_name, payload = item
                yield _sse_event(event_name, payload)
        finally:
            await worker

        if stream_error:
            yield _sse_event("error", {"message": f"研究链路执行异常：{stream_error[0]}"})
            yield _sse_event(
                "done",
                {
                    "intent": "error",
                    "cache_hit": False,
                    "llm_mode": "live_llm" if orch.llm.is_live else "grounded_local",
                    "steps_used": 0,
                    "ttft_ms": 0.0,
                    "total_latency_ms": 0.0,
                    "total_prompt_tokens": 0,
                    "total_completion_tokens": 0,
                    "recalled_memories": [],
                },
            )

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@app.get("/api/memory/{user_id}")
def get_memory(user_id: str) -> dict[str, Any]:
    orch = get_orchestrator()
    facts = [f.model_dump() for f in orch.memory_store.list_facts(user_id)]
    return {"user_id": user_id, "facts": facts}


@app.post("/api/memory/{user_id}")
def upsert_memory(user_id: str, body: MemoryUpsertRequest) -> dict[str, Any]:
    orch = get_orchestrator()
    fact = orch.memory_store.upsert_fact(
        user_id=user_id,
        category=body.category,
        content=body.content,
        slot_key=body.slot_key,
    )
    return {"status": "ok", "fact": fact.model_dump()}


@app.delete("/api/memory/{user_id}/{fact_id}")
def delete_memory(user_id: str, fact_id: str) -> dict[str, Any]:
    orch = get_orchestrator()
    deleted = orch.memory_store.delete_fact(user_id, fact_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Memory fact not found")
    return {"status": "deleted", "fact_id": fact_id}


class EvalRunRequest(BaseModel):
    suite: Literal["regression", "smoke"] = Field(default="regression")
    engine: Literal["grounded_local", "live_llm"] = Field(default="grounded_local")


_EVAL_LOCK = threading.Lock()
_EVAL_JOBS: dict[str, dict[str, Any]] = {}
_EVAL_LATEST_JOB_ID: str | None = None


@app.get("/api/eval/summary")
def eval_summary() -> dict[str, Any]:
    if not LATEST_BENCHMARK.exists():
        return {"status": "not_run", "message": "点击「重新测评」生成基准报告。"}
    return json.loads(LATEST_BENCHMARK.read_text(encoding="utf-8"))


@app.post("/api/eval/run", status_code=202)
def start_eval_run(body: EvalRunRequest) -> dict[str, Any]:
    """Start an asynchronous re-evaluation benchmark job (non-blocking)."""
    global _EVAL_LATEST_JOB_ID
    from uuid import uuid4
    from eval.run_eval import run_benchmark

    orch = get_orchestrator()
    if body.engine == "live_llm" and not orch.llm.is_live:
        raise HTTPException(status_code=400, detail="当前未配置在线大模型 API Key，请先在左下角「模型配置」中填入 Key，或选择「本地证据引擎」。")

    with _EVAL_LOCK:
        if _EVAL_LATEST_JOB_ID and _EVAL_JOBS.get(_EVAL_LATEST_JOB_ID, {}).get("status") == "running":
            raise HTTPException(status_code=409, detail="已有测评任务正在运行中，请等待完成。")
        job_id = f"eval-{uuid4().hex[:8]}"
        job: dict[str, Any] = {
            "job_id": job_id,
            "suite": body.suite,
            "engine": body.engine,
            "status": "running",
            "progress_pct": 1,
            "message": "正在启动测评任务…",
            "started_at": datetime.now().isoformat(timespec="seconds"),
            "finished_at": None,
            "error": None,
        }
        _EVAL_JOBS[job_id] = job
        _EVAL_LATEST_JOB_ID = job_id

    def _progress(pct: int, msg: str) -> None:
        with _EVAL_LOCK:
            j = _EVAL_JOBS.get(job_id)
            if j:
                j["progress_pct"] = pct
                j["message"] = msg

    def _worker() -> None:
        try:
            is_smoke = body.suite == "smoke"
            report = run_benchmark(
                workers=4 if body.engine == "live_llm" else 1,
                suite="regression",
                check_faithfulness=False,
                orchestrator=orch,
                force_local_llm=(body.engine == "grounded_local"),
                max_questions=10 if is_smoke else None,
                progress_cb=_progress,
                save_result=not is_smoke,
            )
            with _EVAL_LOCK:
                j = _EVAL_JOBS[job_id]
                j["status"] = "completed"
                j["progress_pct"] = 100
                j["finished_at"] = datetime.now().isoformat(timespec="seconds")
                j["saved_to_latest"] = not is_smoke
                j["report"] = report if is_smoke else None
                final_acc = report["summary"][-1]["overall_accuracy_pct"] if report.get("summary") else 0
                j["message"] = (
                    f"{'快速冒烟 (10题)' if is_smoke else '全量回归 (60题)'} 完成 · 终轮准确率 {final_acc}%"
                    + ("（冒烟结果仅临时展示，未覆盖 60 题基线）" if is_smoke else "")
                )
        except Exception as exc:
            with _EVAL_LOCK:
                j = _EVAL_JOBS[job_id]
                j["status"] = "failed"
                j["error"] = str(exc)
                j["finished_at"] = datetime.now().isoformat(timespec="seconds")
                j["message"] = f"测评失败：{exc}"

    threading.Thread(target=_worker, daemon=True).start()
    return dict(job)


@app.get("/api/eval/run")
def get_latest_eval_run() -> dict[str, Any]:
    with _EVAL_LOCK:
        if not _EVAL_LATEST_JOB_ID:
            return {"job": None}
        return {"job": dict(_EVAL_JOBS[_EVAL_LATEST_JOB_ID])}


@app.get("/api/eval/run/{job_id}")
def get_eval_run(job_id: str) -> dict[str, Any]:
    with _EVAL_LOCK:
        j = _EVAL_JOBS.get(job_id)
        if not j:
            raise HTTPException(status_code=404, detail="Eval job not found")
        return dict(j)


@app.get("/api/eval/dataset")
def eval_dataset() -> dict[str, Any]:
    ds_path = BASE_DIR / "eval" / "eval_dataset_60.json"
    if not ds_path.exists():
        return {"items": []}
    return {"items": json.loads(ds_path.read_text(encoding="utf-8"))}


@app.post("/api/sql/execute")
def execute_sql_sandbox(body: SQLSandboxRequest) -> dict[str, Any]:
    """Interactive Read-Only SQL AST Guardrail Sandbox endpoint."""
    orch = get_orchestrator()
    res = orch.sql_engine.executor.execute_readonly(body.sql)
    return res.model_dump()


@app.post("/api/settings/llm")
def update_llm_runtime(body: LLMConfigRequest) -> dict[str, Any]:
    """Configure OpenAI-compatible Live LLM at runtime without restarting the server."""
    settings = get_settings()
    settings.llm_api_key = body.api_key.strip()
    if body.base_url.strip():
        settings.llm_base_url = body.base_url.strip()
    if body.model.strip():
        settings.llm_model = body.model.strip()
    orch = get_orchestrator()
    new_client = LLMClient(settings)
    orch.llm = new_client
    orch.sql_engine.llm = new_client
    return {
        "status": "ok",
        "llm_mode": "live_llm" if new_client.is_live else "grounded_local",
        "llm_model": settings.llm_model if new_client.is_live else "grounded-local-engine",
        "llm_base_url": settings.llm_base_url,
    }


@app.get("/api/pdfs")
def list_pdfs() -> dict[str, Any]:
    """List official CNINFO annual report PDFs with page counts and parsed chunk counts."""
    import fitz  # pymupdf

    settings = get_settings()
    orch = get_orchestrator()
    pdf_dir = Path(settings.pdf_dir)
    manifest_path = BASE_DIR / "data" / "corpus_manifest.json"
    manifest_map: dict[str, dict[str, Any]] = {}
    if manifest_path.exists():
        for item in json.loads(manifest_path.read_text(encoding="utf-8")).get("pdfs", []):
            manifest_map[item["file_name"]] = item

    docs: list[dict[str, Any]] = []
    for pdf_path in sorted(pdf_dir.glob("*.pdf")):
        meta = manifest_map.get(pdf_path.name, {})
        parts = pdf_path.stem.split("_")
        stock_code = meta.get("stock_code") or (parts[0] if len(parts) >= 3 else "000000")
        company = meta.get("company_name") or (parts[1] if len(parts) >= 3 else pdf_path.stem)
        fiscal_year = int(meta.get("fiscal_year") or (parts[2][:4] if len(parts) >= 3 else 2025))
        with fitz.open(pdf_path) as doc:
            page_count = len(doc)
        doc_chunks = [c for c in orch.retriever._v2_chunks if c.source_file == pdf_path.name]
        docs.append(
            {
                "file_name": pdf_path.name,
                "stock_code": stock_code,
                "company": company,
                "fiscal_year": fiscal_year,
                "page_count": page_count,
                "size_kb": round(pdf_path.stat().st_size / 1024, 1),
                "total_chunks": len(doc_chunks),
                "table_chunks": sum(1 for c in doc_chunks if c.chunk_type == "table"),
                "source_url": meta.get("source_url", ""),
            }
        )
    return {"pdfs": docs}


@app.get("/api/pdfs/chunks")
def get_pdf_page_chunks(
    company: str = Query(...),
    fiscal_year: int = Query(...),
    page_num: int = Query(..., ge=1),
) -> dict[str, Any]:
    """Return all pdfplumber-parsed Markdown/text chunks for a specific official PDF page."""
    orch = get_orchestrator()
    matched = [
        c.model_dump()
        for c in orch.retriever._v2_chunks
        if c.company == company and c.fiscal_year == fiscal_year and c.page_num == page_num
    ]
    return {"company": company, "fiscal_year": fiscal_year, "page_num": page_num, "chunks": matched}


@app.get("/api/pdfs/render")
def render_pdf_page_png(
    company: str = Query(...),
    fiscal_year: int = Query(...),
    page_num: int = Query(..., ge=1),
) -> Response:
    """Render an exact official CNINFO annual report PDF page as a crisp PNG for visual citation verification."""
    import fitz  # pymupdf

    settings = get_settings()
    pdf_dir = Path(settings.pdf_dir)
    target_pdf: Path | None = None
    for p in pdf_dir.glob("*.pdf"):
        if company in p.name and str(fiscal_year) in p.name:
            target_pdf = p
            break
    if target_pdf is None:
        raise HTTPException(status_code=404, detail=f"PDF not found for {company} {fiscal_year}")

    with fitz.open(target_pdf) as doc:
        if page_num < 1 or page_num > len(doc):
            raise HTTPException(status_code=400, detail=f"Page {page_num} out of range (1..{len(doc)})")
        page = doc[page_num - 1]
        pix = page.get_pixmap(matrix=fitz.Matrix(1.6, 1.6), alpha=False)
        img_bytes = pix.tobytes("png")
    return Response(
        content=img_bytes,
        media_type="image/png",
        headers={"Cache-Control": "public, max-age=3600"},
    )
