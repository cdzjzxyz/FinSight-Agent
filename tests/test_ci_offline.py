"""Self-contained offline CI tests for FinSight-Agent (zero external network dependency)."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.platypus import PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
from reportlab.lib.styles import getSampleStyleSheet

from app.config import Settings
from app.rag.pdf_parser import parse_pdf_table_aware
from app.rag.retriever import FinancialRAGRetriever
from mcp_server.server import (
    compare_companies_metrics,
    get_company_overview,
    manage_research_memory,
    query_financial_sql,
)
from scripts.seed_sqlite_from_init_sql import DEFAULT_SQLITE_PATH, seed_sqlite_from_init_sql


def _build_two_page_financial_pdf(pdf_path: Path) -> None:
    """Create a synthetic 2-page annual report PDF with a cross-page continuation table."""
    styles = getSampleStyleSheet()
    doc = SimpleDocTemplate(str(pdf_path), pagesize=A4)

    grid_style = TableStyle(
        [
            ("GRID", (0, 0), (-1, -1), 0.75, colors.black),
            ("BACKGROUND", (0, 0), (-1, 0), colors.lightgrey),
        ]
    )
    continuation_style = TableStyle(
        [
            ("GRID", (0, 0), (-1, -1), 0.75, colors.black),
        ]
    )

    page1_table = Table(
        [
            ["Metric", "FY2025", "FY2024", "YoY"],
            ["Revenue_Yi", "4237.02", "3620.13", "17.04%"],
            ["NetProfit_Yi", "722.01", "507.45", "42.28%"],
        ],
        colWidths=[130, 90, 90, 80],
    )
    page1_table.setStyle(grid_style)

    # Page 2 starts with numeric continuation rows without repeating the header row
    page2_table = Table(
        [
            ["CashDividend_10", "69.57", "50.28", "38.36%"],
            ["RD_Expense_Yi", "221.47", "186.07", "19.03%"],
        ],
        colWidths=[130, 90, 90, 80],
    )
    page2_table.setStyle(continuation_style)

    story = [
        Paragraph("CATL 2025 Annual Report Summary - Financial Highlights and Shareholder Return.", styles["Normal"]),
        Spacer(1, 12),
        page1_table,
        PageBreak(),
        page2_table,
        Spacer(1, 12),
        Paragraph("Audit opinion: Standard unqualified audit report issued for FY2025.", styles["Normal"]),
    ]
    doc.build(story)


def test_seed_sqlite_from_init_sql_loads_real_dataset(tmp_path: Path):
    db_path = tmp_path / "finsight_ci.db"
    companies, metrics = seed_sqlite_from_init_sql(sqlite_path=db_path)
    assert companies == 6
    assert metrics == 24

    conn = sqlite3.connect(str(db_path))
    try:
        row = conn.execute(
            "SELECT revenue_yi, net_profit_yi FROM financial_annual_metrics "
            "WHERE stock_code = '300750' AND fiscal_year = 2025"
        ).fetchone()
    finally:
        conn.close()
    assert row == (4237.02, 722.01)


def test_mcp_readonly_sql_and_memory_tools_offline():
    if not DEFAULT_SQLITE_PATH.exists():
        seed_sqlite_from_init_sql()

    overview = json.loads(get_company_overview())
    assert overview["success"] is True
    assert overview["row_count"] == 6

    cmp_res = json.loads(compare_companies_metrics(["贵州茅台", "恒瑞医药"], fiscal_year=2025))
    assert cmp_res["success"] is True
    assert cmp_res["row_count"] == 2

    blocked = json.loads(query_financial_sql("DROP TABLE companies"))
    assert blocked["success"] is False
    assert blocked["guardrail_passed"] is False

    mem_res = json.loads(manage_research_memory("list", user_id="ci-offline-user"))
    assert "facts" in mem_res


def test_pdf_table_parser_cross_page_header_and_hybrid_rag(tmp_path: Path):
    pdf_dir = tmp_path / "pdfs"
    pdf_dir.mkdir(parents=True, exist_ok=True)
    pdf_path = pdf_dir / "300750_宁德时代_2025年年度报告摘要.pdf"
    _build_two_page_financial_pdf(pdf_path)

    chunks = parse_pdf_table_aware(pdf_path)
    table_chunks = [c for c in chunks if c.chunk_type == "table"]
    assert len(table_chunks) >= 2

    page2_tables = [c for c in table_chunks if c.page_num == 2]
    assert page2_tables, "Expected continuation table chunk on page 2"
    # Verify Page 1 header row was automatically carried forward onto Page 2
    assert "| Metric | FY2025 | FY2024 | YoY |" in page2_tables[0].content
    assert "69.57" in page2_tables[0].content

    settings = Settings(
        pdf_dir=str(pdf_dir),
        chroma_persist_dir=str(tmp_path / "chroma_ci"),
        memory_db_path=str(tmp_path / "memory_ci.db"),
        llm_api_key="",
        embedding_api_key="",
        rerank_api_key="",
    )
    retriever = FinancialRAGRetriever(settings=settings)
    stats = retriever.build_indexes(pdf_dir=pdf_dir, force_rebuild=True)
    assert stats["pdf_count"] == 1
    assert stats["v2_table_chunks"] >= 2

    hits = retriever.retrieve_hybrid_rerank(
        "CashDividend_10 69.57",
        companies=["宁德时代"],
        years=[2025],
        top_k=3,
    )
    assert hits
    assert any("69.57" in h.chunk.content and h.chunk.page_num == 2 for h in hits)

    # Verify switching embedding backend / mismatched ChromaDB dimension auto-rebuilds instead of crashing
    col_v2 = retriever.client.get_collection("finsight_table_aware_v2")
    assert col_v2.metadata.get("embedding_backend") == retriever.embedder_v2.backend_name
    retriever.client.delete_collection("finsight_table_aware_v2")
    mismatched_col = retriever.client.get_or_create_collection(
        name="finsight_table_aware_v2",
        metadata={"hnsw:space": "cosine", "embedding_backend": "remote:BAAI/bge-m3", "embedding_dim": 1024},
    )
    mismatched_col.upsert(ids=["stale_1"], documents=["stale"], embeddings=[[0.1] * 1024], metadatas=[{"company": "宁德时代"}])

    recovered_hits = retriever.retrieve_hybrid_rerank("CashDividend_10 69.57", companies=["宁德时代"], years=[2025], top_k=3)
    assert recovered_hits
    assert any("69.57" in h.chunk.content for h in recovered_hits)


def test_true_sse_streaming_emits_nodes_and_real_llm_stream_tokens(monkeypatch):
    """Verify /api/chat/stream emits LangGraph node updates live and streams real LLM tokens via stream_chat."""
    from fastapi.testclient import TestClient

    from app.agent.graph import FinSightAgentOrchestrator
    from app.api import main as api_main
    from app.llm.client import LLMCallResult, LLMClient
    from app.schemas import ChatRequest, ResearchPlan

    if not DEFAULT_SQLITE_PATH.exists():
        seed_sqlite_from_init_sql()

    expected_deltas = ["核心结论：", "宁德时代 2025 年", "归母净利润 722.01 亿元。"]
    stream_called = {"count": 0}

    class FakeLiveLLM(LLMClient):
        @property
        def is_live(self) -> bool:
            return True

        def chat_structured(self, messages, schema, max_retries=2):
            return (
                ResearchPlan(
                    intent="sql_only",
                    companies=["宁德时代"],
                    years=[2025],
                    metrics=["net_profit_yi"],
                    sub_tasks=["SQL 精确取数"],
                    need_sql=True,
                    need_rag=False,
                    rationale="精确年度指标查询",
                ),
                10,
                10,
            )

        def chat(self, messages, temperature=None, max_tokens=1600):
            # TextToSQLEngine uses chat() for SQL generation; synthesis must use stream_chat()
            joined = " ".join(m.get("content", "") for m in messages)
            if "生成只读 SQL" in joined or "SQL" in messages[-1].get("content", ""):
                return LLMCallResult(
                    text=(
                        "SELECT company_name, fiscal_year, net_profit_yi "
                        "FROM financial_annual_metrics "
                        "WHERE company_name = '宁德时代' AND fiscal_year = 2025 LIMIT 5"
                    ),
                    prompt_tokens=15,
                    completion_tokens=20,
                    model="fake-live",
                    live=True,
                )
            raise AssertionError("Streaming synthesis must call stream_chat(), not blocking chat()")

        def stream_chat(self, messages, temperature=None, max_tokens=1800):
            stream_called["count"] += 1
            for delta in expected_deltas:
                yield delta

    orch = FinSightAgentOrchestrator(llm_client=FakeLiveLLM())
    events = list(
        orch.stream_events(
            ChatRequest(
                query="宁德时代 2025 年归母净利润是多少亿元？",
                session_id="ci-stream-1",
                user_id="ci-user",
                mode="dual_engine",
                use_cache=False,
            )
        )
    )
    event_names = [name for name, _ in events]
    assert stream_called["count"] == 1
    assert "plan" in event_names
    assert "sql" in event_names
    assert "citations" in event_names
    assert "done" in event_names

    first_token_idx = event_names.index("token")
    assert event_names.index("plan") < first_token_idx
    assert event_names.index("sql") < first_token_idx
    assert event_names.index("citations") < first_token_idx

    token_deltas = [payload["delta"] for name, payload in events if name == "token"]
    assert token_deltas == expected_deltas

    done_payload = dict(events)["done"]
    assert done_payload["llm_mode"] == "live_llm"
    assert done_payload["intent"] == "sql_only"

    # Also verify FastAPI /api/chat/stream SSE framing end-to-end
    monkeypatch.setattr(api_main, "get_orchestrator", lambda: orch)
    client = TestClient(api_main.app)
    with client.stream(
        "POST",
        "/api/chat/stream",
        json={
            "query": "宁德时代 2025 年归母净利润是多少亿元？",
            "session_id": "ci-stream-http",
            "use_cache": False,
        },
    ) as resp:
        assert resp.status_code == 200
        raw_sse = "".join(resp.iter_text())
    assert stream_called["count"] == 2
    assert "event: plan" in raw_sse
    assert "event: sql" in raw_sse
    assert "event: token" in raw_sse
    assert "722.01 亿元" in raw_sse
    assert "event: done" in raw_sse


def test_dynamic_company_and_future_year_support(tmp_path: Path):
    """Verify newly ingested companies (e.g. 五粮液) and future fiscal years (2026-2027) work without hardcoding."""
    from app.agent.graph import FinSightAgentOrchestrator
    from app.memory import long_term_memory
    from app.schemas import ChatRequest
    from app.sql.text_to_sql import COMPANY_ALIASES, extract_years

    orig_aliases = dict(COMPANY_ALIASES)
    orig_known = list(long_term_memory.KNOWN_COMPANIES)
    try:
        db_path = tmp_path / "dynamic_future.db"
        seed_sqlite_from_init_sql(sqlite_path=db_path)
        conn = sqlite3.connect(str(db_path))
        try:
            conn.execute(
                "INSERT INTO companies (stock_code, company_name, full_name, exchange, industry, headquarters) "
                "VALUES ('000858', '五粮液', '宜宾五粮液股份有限公司', 'SZSE', '白酒与食品饮料', '四川宜宾')"
            )
            conn.execute(
                "INSERT INTO financial_annual_metrics (stock_code, company_name, fiscal_year, revenue_yi, net_profit_yi) "
                "VALUES ('000858', '五粮液', 2027, 1088.50, 398.20)"
            )
            conn.execute(
                "INSERT INTO financial_annual_metrics (stock_code, company_name, fiscal_year, revenue_yi, net_profit_yi) "
                "VALUES ('600519', '贵州茅台', 2027, 1950.00, 910.00)"
            )
            conn.commit()
        finally:
            conn.close()

        # Verify year extraction supports future ranges & relative windows
        assert extract_years("2025年到2027年") == [2025, 2026, 2027]
        assert extract_years("近三年", available_years=[2022, 2023, 2024, 2025, 2027]) == [2024, 2025, 2027]

        settings = Settings(
            database_url=f"sqlite:///{db_path.as_posix()}",
            chroma_persist_dir=str(tmp_path / "chroma_dyn"),
            memory_db_path=str(tmp_path / "mem_dyn.db"),
            pdf_dir=str(tmp_path / "pdfs_dyn"),
            llm_api_key="",
        )
        orch = FinSightAgentOrchestrator(settings=settings)

        # 1. Newly ingested company (formerly in UNCOVERED_ENTITY_RE) + 2027 future year must route cleanly to SQL
        r_new = orch.run(ChatRequest(query="五粮液 2027 年营业总收入是多少亿元？", use_cache=False))
        assert r_new.intent == "sql_only"
        assert r_new.sql_result is not None and r_new.sql_result.success
        assert "1088.5" in r_new.answer

        # 2. Cross-company ranking with no explicit year defaults to latest DB year (2027, not hardcoded 2025)
        r_rank = orch.run(ChatRequest(query="营业总收入排名最高的是哪家？", use_cache=False))
        assert r_rank.sql_result is not None and "2027" in r_rank.sql_result.sql
        assert "1950" in r_rank.answer

        # 3. Truly uncovered non-A-share company still triggers anti-hallucination guardrail & lists dynamic DB scope
        r_oos = orch.run(ChatRequest(query="特斯拉 2027 年营收是多少？", use_cache=False))
        assert r_oos.intent == "out_of_scope"
        assert "五粮液（000858）" in r_oos.answer
        assert "2027" in r_oos.answer
    finally:
        COMPANY_ALIASES.clear()
        COMPANY_ALIASES.update(orig_aliases)
        long_term_memory.KNOWN_COMPANIES[:] = orig_known


def test_ingest_manager_uses_settings_database_url_and_live_market_dual_track(tmp_path: Path):
    """Verify CompanyIngestManager honors DATABASE_URL and LangGraph live_market dual-track works offline."""
    from app.agent.graph import FinSightAgentOrchestrator
    from app.ingest.service import resolve_sqlite_db_path
    from app.market.live_tools import (
        LiveAShareMarketClient,
        compute_deterministic_analytics,
        parse_tencent_quote,
    )
    from app.schemas import ChatRequest

    custom_db = tmp_path / "custom_dir" / "live_test.db"
    custom_db.parent.mkdir(parents=True, exist_ok=True)
    seed_sqlite_from_init_sql(sqlite_path=custom_db)
    assert resolve_sqlite_db_path(f"sqlite:///{custom_db.as_posix()}") == custom_db

    # Verify Tencent quote parser + deterministic financial analytics
    sample_raw = (
        'v_sh601012="1~隆基绿能~601012~10.05~9.60~9.60~887392~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0'
        '~20260430150000~0.45~4.69~10.12~9.58~0~0~0~1.17~-12.50~0~0~0~0~761.60~761.60~1.22~0";'
    )
    q = parse_tencent_quote(sample_raw, "601012")
    assert q is not None
    assert q["company_name"] == "隆基绿能"
    assert q["price"] == 10.05
    assert q["total_mkt_cap_yi"] == 761.6

    ana = compute_deterministic_analytics(
        [
            {"fiscal_year": 2023, "revenue_yi": 1294.98, "net_profit_yi": 107.51, "operating_cashflow_yi": 81.17, "cash_to_profit_ratio": 0.75},
            {"fiscal_year": 2024, "revenue_yi": 825.82, "net_profit_yi": -86.18, "operating_cashflow_yi": -30.50, "cash_to_profit_ratio": 0.35},
        ]
    )
    assert ana["latest_year"] == 2024
    assert ana["revenue_cagr_pct"] < 0

    class MockLiveMarketClient(LiveAShareMarketClient):
        def resolve_stocks_in_query(self, query, exclude_names=None, allow_network=True):
            if "隆基绿能" in query or "601012" in query:
                return [{"stock_code": "601012", "company_name": "隆基绿能", "org_id": "gssh0601012", "exchange": "SSE", "cninfo_column": "sse"}]
            return []

        def get_snapshot(self, stock_code, company_name=None, *, include_financials=True, ttl_seconds=300):
            return {
                "stock_code": stock_code,
                "company_name": company_name or "隆基绿能",
                "exchange": "SSE",
                "quote": q,
                "financials": [
                    {"fiscal_year": 2024, "revenue_yi": 825.82, "revenue_yoy_pct": -36.23, "net_profit_yi": -86.18, "net_profit_yoy_pct": -180.16, "gross_margin_pct": 7.44, "roe_pct": -13.1, "operating_cashflow_yi": -30.5, "debt_ratio_pct": 59.8}
                ],
                "analytics": ana,
                "announcements": [{"publish_date": "2026-04-29", "title": "2025年年度报告摘要", "pdf_url": "https://static.cninfo.com.cn/mock.pdf"}],
                "fetched_at": "2026-05-01 10:00:00",
            }

    settings = Settings(
        database_url=f"sqlite:///{custom_db.as_posix()}",
        chroma_persist_dir=str(tmp_path / "chroma_live"),
        memory_db_path=str(tmp_path / "mem_live.db"),
        pdf_dir=str(tmp_path / "pdfs_live"),
        llm_api_key="",
        enable_live_market=True,
    )
    orch = FinSightAgentOrchestrator(settings=settings, market_client=MockLiveMarketClient(settings))
    resp = orch.run(ChatRequest(query="分析 601012 隆基绿能的最新实时行情和财报表现", use_cache=False))
    assert resp.intent == "live_market"
    assert "隆基绿能" in resp.answer and "10.05" in resp.answer and "825.82" in resp.answer
    assert any(c.source_type == "live_market" for c in resp.citations)

    # Also verify local directory search_stocks ranking works offline
    mc = LiveAShareMarketClient(settings)
    mc._populate_directory(
        [
            {"stock_code": "601318", "company_name": "中国平安", "org_id": "gssh0601318", "exchange": "SSE", "cninfo_column": "sse"},
            {"stock_code": "000001", "company_name": "平安银行", "org_id": "gssz0000001", "exchange": "SZSE", "cninfo_column": "szse"},
        ]
    )
    mc._dir_loaded_at = 9999999999.0
    hits = mc.search_stocks("平安", allow_network=False)
    assert len(hits) == 2
    assert hits[0]["stock_code"] == "000001"  # prefix match ranks ahead of substring match
    assert mc.search_stocks("601318", allow_network=False)[0]["company_name"] == "中国平安"

    # Verify announcement classification deprioritizes noisy H-share notices
    from app.market.live_tools import classify_announcement

    assert classify_announcement("2025年年度报告摘要") == "定期报告"
    assert classify_announcement("关于2025年度利润分配预案的公告") == "分红回购"
    assert classify_announcement("2025年业绩预告") == "业绩预告"
    assert classify_announcement("中国平安H股公告") == "H股/海外"

    # Regression: covered company (美的集团 000333) + live market hint must upgrade to triple-engine hybrid_research
    # even if a live LLM planner mistakenly classifies intent="live_market"
    from app.schemas import ResearchPlan

    class MisroutingLLM:
        is_live = True

        def chat_structured(self, messages, schema, max_retries=1):
            return (
                ResearchPlan(
                    intent="live_market",
                    companies=["美的集团"],
                    need_sql=False,
                    need_rag=False,
                    need_live=True,
                ),
                10,
                5,
            )

        def chat(self, messages, temperature=0.1, max_tokens=1000):
            from types import SimpleNamespace

            return SimpleNamespace(text="综合结论", prompt_tokens=10, completion_tokens=10)

    class MockMideaMarket(LiveAShareMarketClient):
        def resolve_stocks_in_query(self, query, exclude_names=None, allow_network=True):
            return []

        def get_snapshot(self, stock_code, company_name=None, *, include_financials=True, ttl_seconds=300):
            return {
                "stock_code": stock_code,
                "company_name": "美的集团",
                "exchange": "SZSE",
                "quote": {"price": 94.12, "change_pct": -1.14, "pe_ttm": 14.84, "pb": 3.41, "total_mkt_cap_yi": 7042.17},
                "financials": [],
                "analytics": {},
                "announcements": [
                    {"publish_date": "2026-12-31", "title": "关于回购公司股份进展情况的公告", "pdf_url": "https://static.cninfo.com.cn/a.pdf"},
                    {"publish_date": "2026-12-31", "title": "2026年第一次临时股东大会决议公告", "pdf_url": "https://static.cninfo.com.cn/b.pdf"},
                ],
                "fetched_at": "2026-12-31 16:14:15",
            }

    class EmptyStubRetriever:
        def ensure_ready(self):
            return None

        def retrieve_hybrid_rerank(self, query, top_k=5, companies=None, years=None):
            return []

    orch_triple = FinSightAgentOrchestrator(
        settings=settings,
        retriever=EmptyStubRetriever(),  # type: ignore[arg-type]
        market_client=MockMideaMarket(settings),
    )
    orch_triple.llm = MisroutingLLM()  # type: ignore[assignment]
    r_triple = orch_triple.run(ChatRequest(query="分析 000333 美的集团 最新实时行情、估值与近四年营收利润", use_cache=False))
    assert r_triple.intent == "hybrid_research"
    assert r_triple.sql_result is not None and r_triple.sql_result.success and r_triple.sql_result.row_count > 0
    assert any(c.source_type == "live_market" for c in r_triple.citations)
    ann_labels = [c.label for c in r_triple.citations if "巨潮公告" in c.label]
    assert len(ann_labels) == 2 and ann_labels[0] != ann_labels[1]


