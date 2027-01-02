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
