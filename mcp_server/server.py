"""
FinSight-Agent Standard MCP Server (Compatible with MCP SDK v2 MCPServer & FastMCP v1).

Exposes 5 read-only/memory financial research tools over stdio / SSE so any MCP-compliant
client (OpenClaw, Claude Desktop, Cursor, Antigravity, LangChain MCP adapters) can directly
query A-share audited financials and annual report RAG with page citations.

Run via stdio:
    python -m mcp_server.server
"""

from __future__ import annotations

import json
from typing import Any

try:
    from mcp.server.mcpserver import MCPServer as _MCPServerClass  # mcp >= 2.0
except ImportError:  # pragma: no cover
    from mcp.server.fastmcp import FastMCP as _MCPServerClass  # type: ignore

from app.memory.long_term_memory import LongTermMemoryStore
from app.rag.retriever import FinancialRAGRetriever
from app.sql.guardrail import FinancialSQLExecutor
from app.sql.text_to_sql import extract_companies

mcp = _MCPServerClass("FinSight-Agent")

_sql_executor: FinancialSQLExecutor | None = None
_retriever: FinancialRAGRetriever | None = None
_memory_store: LongTermMemoryStore | None = None


def _get_sql() -> FinancialSQLExecutor:
    global _sql_executor
    if _sql_executor is None:
        _sql_executor = FinancialSQLExecutor()
    return _sql_executor


def _get_rag() -> FinancialRAGRetriever:
    global _retriever
    if _retriever is None:
        _retriever = FinancialRAGRetriever()
        _retriever.ensure_ready()
    return _retriever


def _get_mem() -> LongTermMemoryStore:
    global _memory_store
    if _memory_store is None:
        _memory_store = LongTermMemoryStore()
    return _memory_store


@mcp.tool()
def query_financial_sql(sql: str) -> str:
    """
    Execute a strictly validated read-only SELECT SQL query on A-share audited financials (2022-2025).
    Allowed tables: companies, financial_annual_metrics.
    Blocks all DDL/DML/multi-statement queries via sqlparse AST guardrail.
    """
    res = _get_sql().execute_readonly(sql)
    return json.dumps(res.model_dump(), ensure_ascii=False, indent=2)


@mcp.tool()
def search_annual_report(
    query: str,
    company: str = "",
    fiscal_year: int = 0,
    top_k: int = 4,
) -> str:
    """
    Search official CNINFO A-share Annual Report Summaries across all ingested companies & fiscal years
    using table-aware Markdown parsing + BM25 & ChromaDB hybrid retrieval + Rerank. Always returns page citations.
    """
    companies = [company] if company else extract_companies(query)
    years = [fiscal_year] if 2000 <= fiscal_year <= 2099 else None
    hits = _get_rag().retrieve_hybrid_rerank(
        query=query,
        top_k=max(1, min(top_k, 10)),
        companies=companies or None,
        years=years,
    )
    payload = [
        {
            "citation": h.chunk.citation_label(),
            "company": h.chunk.company,
            "stock_code": h.chunk.stock_code,
            "fiscal_year": h.chunk.fiscal_year,
            "page_num": h.chunk.page_num,
            "section": h.chunk.section,
            "chunk_type": h.chunk.chunk_type,
            "rerank_score": h.rerank_score,
            "content": h.chunk.content,
        }
        for h in hits
    ]
    return json.dumps({"query": query, "count": len(payload), "results": payload}, ensure_ascii=False, indent=2)


@mcp.tool()
def compare_companies_metrics(
    companies: list[str],
    fiscal_year: int = 0,
) -> str:
    """
    Compare key audited financial metrics (revenue, net profit, gross margin, ROE, R&D expense & ratio,
    operating cash flow, debt ratio) across multiple A-share companies for any ingested fiscal year
    (defaults to the latest fiscal year available in the database when fiscal_year=0).
    """
    executor = _get_sql()
    if 2000 <= fiscal_year <= 2099:
        valid_year = fiscal_year
    else:
        yr_res = executor.execute_readonly(
            "SELECT MAX(fiscal_year) AS max_year FROM financial_annual_metrics LIMIT 1"
        )
        valid_year = (
            int(yr_res.rows[0]["max_year"])
            if (yr_res.success and yr_res.rows and yr_res.rows[0].get("max_year") is not None)
            else 2025
        )
    clean_companies = [c.replace("'", "") for c in companies if c.strip()]
    where_comp = ""
    if clean_companies:
        in_list = ", ".join(f"'{c}'" for c in clean_companies)
        where_comp = f"AND company_name IN ({in_list})"
    sql = (
        "SELECT company_name, stock_code, fiscal_year, revenue_yi, revenue_yoy_pct, "
        "net_profit_yi, net_profit_yoy_pct, gross_margin_pct, roe_pct, "
        "rd_expense_yi, rd_ratio_pct, operating_cashflow_yi, debt_ratio_pct "
        f"FROM financial_annual_metrics WHERE fiscal_year = {valid_year} {where_comp} "
        "ORDER BY revenue_yi DESC LIMIT 50"
    )
    res = executor.execute_readonly(sql)
    return json.dumps(res.model_dump(), ensure_ascii=False, indent=2)


@mcp.tool()
def get_company_overview(company_name: str = "") -> str:
    """List all dynamically ingested A-share companies and their multi-year financial summary."""
    clean = company_name.replace("'", "").strip()
    if clean:
        sql = (
            "SELECT c.stock_code, c.company_name, c.industry, c.headquarters, "
            "f.fiscal_year, f.revenue_yi, f.net_profit_yi, f.gross_margin_pct, f.roe_pct "
            "FROM companies c JOIN financial_annual_metrics f ON c.stock_code = f.stock_code "
            f"WHERE c.company_name = '{clean}' ORDER BY f.fiscal_year ASC LIMIT 50"
        )
    else:
        sql = "SELECT stock_code, company_name, full_name, exchange, industry, headquarters FROM companies ORDER BY stock_code LIMIT 50"
    res = _get_sql().execute_readonly(sql)
    return json.dumps(res.model_dump(), ensure_ascii=False, indent=2)


@mcp.tool()
def manage_research_memory(
    action: str,
    user_id: str = "default-user",
    query: str = "",
    category: str = "general",
    content: str = "",
) -> str:
    """
    Mem0-inspired persistent investment preference memory.
    action: 'recall' | 'save' | 'list'
    category (for save): 'watchlist' | 'metric_preference' | 'risk_profile' | 'general'
    """
    store = _get_mem()
    if action == "save" and content.strip():
        cat = category if category in {"watchlist", "metric_preference", "risk_profile", "general"} else "general"
        fact = store.upsert_fact(user_id=user_id, category=cat, content=content)  # type: ignore[arg-type]
        return json.dumps({"status": "saved", "fact": fact.model_dump()}, ensure_ascii=False, indent=2)
    if action == "list":
        facts = [f.model_dump() for f in store.list_facts(user_id)]
        return json.dumps({"user_id": user_id, "facts": facts}, ensure_ascii=False, indent=2)
    recalled = [f.model_dump() for f in store.recall(user_id, query or "财务指标", limit=5)]
    return json.dumps({"user_id": user_id, "recalled": recalled}, ensure_ascii=False, indent=2)


@mcp.tool()
def get_live_a_share_snapshot(stock_code: str) -> str:
    """
    Fetch real-time quote (price, change%, PE-TTM, PB, market cap), multi-year audited financials,
    deterministic CAGR analytics, and latest CNINFO announcements for ANY 6-digit A-share stock.
    """
    from app.market.live_tools import LiveAShareMarketClient

    client = LiveAShareMarketClient()
    snapshot = client.get_snapshot(stock_code.strip())
    return json.dumps(snapshot, ensure_ascii=False, indent=2)


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
