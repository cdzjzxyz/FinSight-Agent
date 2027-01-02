---
name: finsight-a-share-research
description: Query real A-share audited financials (pre-loaded 2022-2025 plus any dynamically ingested companies/years) and official CNINFO annual reports with page citations via FinSight-Agent MCP Server.
---

# FinSight-Agent Skill (OpenClaw / MCP Compatible)

Use this skill whenever the user asks about A-share financial statements, multi-company metric comparisons, dividend proposals, top-10 shareholders, or annual report business disclosures.

Pre-loaded benchmark companies (extensible at runtime with any A-share ticker and fiscal year via `POST /api/companies/ingest`):
- 贵州茅台 (`600519`)
- 宁德时代 (`300750`)
- 比亚迪 (`002594`)
- 美的集团 (`000333`)
- 科大讯飞 (`002230`)
- 恒瑞医药 (`600276`)

## Tool Routing Policy
1. **Exact quantitative indicators / cross-company comparisons / rankings**: call `compare_companies_metrics` or `query_financial_sql` (read-only AST-verified `SELECT` only). Never fabricate financial figures.
2. **Annual report qualitative disclosures, dividend proposals, quarterly breakdowns, shareholder tables**: call `search_annual_report` and preserve every `[公司 年份年报 P页码]` citation verbatim.
3. **Personalized research**: call `manage_research_memory(action="recall")` before synthesizing long research briefs, and `action="save"` when the user states persistent watchlist or risk preferences.
