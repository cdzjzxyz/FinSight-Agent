"""
Text-to-SQL Engine with schema grounding, AST read-only validation, and automatic
self-reflection error rewriting (up to MAX_SQL_RETRIES).
"""

from __future__ import annotations

import re
from typing import Any

from app.config import Settings, get_settings
from app.llm.client import LLMClient
from app.schemas import SqlExecutionResult
from app.sql.guardrail import FinancialSQLExecutor

DEFAULT_COMPANIES: tuple[str, ...] = (
    "贵州茅台",
    "宁德时代",
    "比亚迪",
    "美的集团",
    "科大讯飞",
    "恒瑞医药",
)
DEFAULT_YEARS: tuple[int, ...] = (2022, 2023, 2024, 2025)


def build_schema_prompt(
    companies: list[str] | None = None,
    years: list[int] | None = None,
) -> str:
    """Build dynamic Text-to-SQL schema prompt reflecting live covered companies & fiscal years."""
    comp_list = companies or list(DEFAULT_COMPANIES)
    yr_list = sorted(set(years)) if years else list(DEFAULT_YEARS)
    yr_span = f"{yr_list[0]}-{yr_list[-1]}" if len(yr_list) >= 2 else str(yr_list[0])
    yr_enum = ", ".join(str(y) for y in yr_list)
    comp_enum = "、".join(comp_list)
    return f"""
数据库包含两张只读表（金额单位均为亿元，比率单位均为百分比 %）：

1. companies (公司基本信息表)
   - stock_code VARCHAR(16) PRIMARY KEY  -- 股票代码，如 '600519'
   - company_name VARCHAR(64)            -- 已入库简称：{comp_enum}
   - full_name VARCHAR(128)              -- 全称
   - exchange VARCHAR(16)                -- SSE / SZSE / BSE
   - industry VARCHAR(64)                -- 所属行业
   - headquarters VARCHAR(64)            -- 总部所在地

2. financial_annual_metrics ({yr_span} 年度审计财务指标表)
   - stock_code VARCHAR(16)
   - company_name VARCHAR(64)
   - fiscal_year INT                     -- 已入库财年：{yr_enum}
   - revenue_yi DECIMAL                  -- 营业总收入（亿元）
   - revenue_yoy_pct DECIMAL             -- 营业总收入同比增长率（%）
   - net_profit_yi DECIMAL               -- 归母净利润（亿元）
   - net_profit_yoy_pct DECIMAL          -- 净利润同比增长率（%）
   - non_gaap_profit_yi DECIMAL          -- 扣非净利润（亿元）
   - gross_margin_pct DECIMAL            -- 销售毛利率（%）
   - net_margin_pct DECIMAL              -- 销售净利率（%）
   - roe_pct DECIMAL                     -- 净资产收益率 ROE（%）
   - debt_ratio_pct DECIMAL              -- 资产负债率（%）
   - eps_yuan DECIMAL                    -- 基本每股收益（元）
   - ocf_per_share_yuan DECIMAL          -- 每股经营现金流（元）
   - rd_expense_yi DECIMAL               -- 研发费用（亿元）
   - rd_ratio_pct DECIMAL                -- 研发费用率 = 研发费用 / 营业总收入 * 100（%）
   - selling_expense_yi DECIMAL          -- 销售费用（亿元）
   - admin_expense_yi DECIMAL            -- 管理费用（亿元）
   - operating_cashflow_yi DECIMAL       -- 经营活动产生的现金流量净额（亿元）
   - investing_cashflow_yi DECIMAL       -- 投资活动产生的现金流量净额（亿元）
   - financing_cashflow_yi DECIMAL       -- 筹资活动产生的现金流量净额（亿元）
   - cash_to_profit_ratio DECIMAL        -- 净现比 = 经营现金流净额 / 归母净利润

严格要求：
- 仅输出单条兼容 SQLite 与 MySQL 的标准 SELECT 语句，不要解释、不要注释。
- 必须带 LIMIT（<=50），公司名使用精确匹配（company_name IN (...)）。
""".strip()


SCHEMA_PROMPT = build_schema_prompt()

COMPANY_ALIASES: dict[str, str] = {
    "茅台": "贵州茅台",
    "贵州茅台": "贵州茅台",
    "600519": "贵州茅台",
    "宁德": "宁德时代",
    "宁德时代": "宁德时代",
    "宁王": "宁德时代",
    "300750": "宁德时代",
    "比亚迪": "比亚迪",
    "002594": "比亚迪",
    "美的": "美的集团",
    "美的集团": "美的集团",
    "000333": "美的集团",
    "讯飞": "科大讯飞",
    "科大讯飞": "科大讯飞",
    "002230": "科大讯飞",
    "恒瑞": "恒瑞医药",
    "恒瑞医药": "恒瑞医药",
    "600276": "恒瑞医药",
}


def register_dynamic_company(stock_code: str, company_name: str) -> None:
    """Register a dynamically ingested A-share company for NL routing, BM25 tokenization & memory."""
    code = (stock_code or "").strip()
    name = (company_name or "").strip()
    if not code or not name:
        return
    COMPANY_ALIASES[code] = name
    COMPANY_ALIASES[name] = name
    try:
        from app.memory import long_term_memory

        if name not in long_term_memory.KNOWN_COMPANIES:
            long_term_memory.KNOWN_COMPANIES.append(name)
    except Exception:
        pass
    try:
        import jieba

        jieba.add_word(name)
    except Exception:
        pass


def sync_registry_from_executor(
    executor: FinancialSQLExecutor,
) -> tuple[list[dict[str, str]], list[int]]:
    """Query live covered companies and fiscal years from DB and sync dynamic aliases."""
    companies: list[dict[str, str]] = []
    years: list[int] = []
    try:
        comp_res = executor.execute_readonly(
            "SELECT stock_code, company_name FROM companies ORDER BY stock_code LIMIT 50"
        )
        if comp_res.success and comp_res.rows:
            for row in comp_res.rows:
                code = str(row.get("stock_code") or "").strip()
                name = str(row.get("company_name") or "").strip()
                if code and name:
                    companies.append({"stock_code": code, "company_name": name})
                    register_dynamic_company(code, name)
    except Exception:
        pass

    try:
        yr_res = executor.execute_readonly(
            "SELECT DISTINCT fiscal_year FROM financial_annual_metrics ORDER BY fiscal_year ASC LIMIT 50"
        )
        if yr_res.success and yr_res.rows:
            years = sorted(
                {int(row["fiscal_year"]) for row in yr_res.rows if row.get("fiscal_year") is not None}
            )
    except Exception:
        pass

    if not years:
        years = list(DEFAULT_YEARS)
    return companies, years

METRIC_COLUMN_MAP: list[tuple[str, str, str]] = [
    (r"研发费用率|研发占比|研发强度", "rd_ratio_pct", "研发费用率(%)"),
    (r"研发费用|研发投入|研发支出", "rd_expense_yi", "研发费用(亿元)"),
    (r"销售费用", "selling_expense_yi", "销售费用(亿元)"),
    (r"管理费用", "admin_expense_yi", "管理费用(亿元)"),
    (r"营收同比|收入增速|营收增速|营业总收入同比增长", "revenue_yoy_pct", "营收同比(%)"),
    (r"营收|营业总收入|营业收入|收入", "revenue_yi", "营业总收入(亿元)"),
    (r"扣非净利润|扣非", "non_gaap_profit_yi", "扣非净利润(亿元)"),
    (r"净利润同比|利润增速|净利增速", "net_profit_yoy_pct", "净利润同比(%)"),
    (r"净利润|归母净利润|盈利|利润", "net_profit_yi", "归母净利润(亿元)"),
    (r"毛利率|销售毛利率", "gross_margin_pct", "销售毛利率(%)"),
    (r"净利率|销售净利率", "net_margin_pct", "销售净利率(%)"),
    (r"ROE|净资产收益率", "roe_pct", "ROE(%)"),
    (r"资产负债率|负债率|杠杆", "debt_ratio_pct", "资产负债率(%)"),
    (r"每股收益|EPS", "eps_yuan", "基本每股收益(元)"),
    (r"每股经营现金流", "ocf_per_share_yuan", "每股经营现金流(元)"),
    (r"净现比|现金流.*净利润|盈利质量", "cash_to_profit_ratio", "净现比"),
    (r"投资.*现金流", "investing_cashflow_yi", "投资现金流净额(亿元)"),
    (r"筹资.*现金流", "financing_cashflow_yi", "筹资现金流净额(亿元)"),
    (r"经营.*现金流|现金流", "operating_cashflow_yi", "经营现金流净额(亿元)"),
]

COLUMN_LABELS_ZH: dict[str, str] = {
    "stock_code": "股票代码",
    "company_name": "公司",
    "industry": "所属行业",
    "fiscal_year": "财年",
    "revenue_yi": "营业总收入(亿元)",
    "revenue_yoy_pct": "营收同比(%)",
    "net_profit_yi": "归母净利润(亿元)",
    "net_profit_yoy_pct": "净利润同比(%)",
    "non_gaap_profit_yi": "扣非净利润(亿元)",
    "gross_margin_pct": "销售毛利率(%)",
    "net_margin_pct": "销售净利率(%)",
    "roe_pct": "ROE(%)",
    "debt_ratio_pct": "资产负债率(%)",
    "eps_yuan": "基本每股收益(元)",
    "ocf_per_share_yuan": "每股经营现金流(元)",
    "rd_expense_yi": "研发费用(亿元)",
    "rd_ratio_pct": "研发费用率(%)",
    "selling_expense_yi": "销售费用(亿元)",
    "admin_expense_yi": "管理费用(亿元)",
    "operating_cashflow_yi": "经营现金流净额(亿元)",
    "investing_cashflow_yi": "投资现金流净额(亿元)",
    "financing_cashflow_yi": "筹资现金流净额(亿元)",
    "cash_to_profit_ratio": "净现比",
    "avg_val": "均值",
    "sum_val": "合计",
}


def extract_companies(text: str) -> list[str]:
    found: list[str] = []
    for alias, canonical in COMPANY_ALIASES.items():
        if alias in text and canonical not in found:
            found.append(canonical)
    return found


def extract_years(text: str, available_years: list[int] | None = None) -> list[int]:
    avail = sorted(set(available_years)) if available_years else list(DEFAULT_YEARS)
    years = [int(y) for y in re.findall(r"\b(20[1-3]\d)\b", text)]
    if not years:
        years = [int(y) for y in re.findall(r"(20[1-3]\d)(?=\s*年)", text)]
    # Handle Chinese range expressions like "2022年到2027年", "2024 年至 2026 年", "2022-2025"
    range_m = re.search(r"(20[1-3]\d)\s*年?\s*[-~至到]\s*(20[1-3]\d)", text)
    if range_m:
        y1, y2 = int(range_m.group(1)), int(range_m.group(2))
        years = list(range(min(y1, y2), max(y1, y2) + 1))
    elif re.search(r"全部年份|历年", text):
        years = list(avail)
    elif re.search(r"近四年", text):
        years = avail[-4:]
    elif re.search(r"近三年", text):
        years = avail[-3:]
    elif re.search(r"近两年|近二年", text):
        years = avail[-2:]
    elif re.search(r"最新一年|最近一年", text):
        years = [avail[-1]]
    else:
        since_m = re.search(r"(20[1-3]\d)\s*年以来", text)
        if since_m:
            start_y = int(since_m.group(1))
            years = [y for y in avail if y >= start_y] or [start_y]
    dedup = sorted(set(years))
    return dedup


def extract_metric_columns(text: str) -> list[str]:
    cols: list[str] = []
    for pattern, col, _ in METRIC_COLUMN_MAP:
        if re.search(pattern, text, flags=re.I) and col not in cols:
            cols.append(col)
    if "revenue_yi" in cols and re.search(r"增长|增速|同比|趋势|变化", text) and "revenue_yoy_pct" not in cols:
        cols.append("revenue_yoy_pct")
    if "net_profit_yi" in cols and re.search(r"增长|增速|同比|趋势|变化", text) and "net_profit_yoy_pct" not in cols:
        cols.append("net_profit_yoy_pct")
    if "rd_expense_yi" in cols and "rd_ratio_pct" not in cols:
        cols.append("rd_ratio_pct")
    if "operating_cashflow_yi" in cols and "cash_to_profit_ratio" not in cols:
        cols.append("cash_to_profit_ratio")
    return cols


class TextToSQLEngine:
    def __init__(
        self,
        executor: FinancialSQLExecutor | None = None,
        llm_client: LLMClient | None = None,
        settings: Settings | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self.executor = executor or FinancialSQLExecutor(self.settings)
        self.llm = llm_client or LLMClient(self.settings)

    def get_covered_metadata(self) -> tuple[list[dict[str, str]], list[int]]:
        """Return live (companies, sorted_years) synced from DB."""
        return sync_registry_from_executor(self.executor)

    def get_schema_prompt(self) -> str:
        companies, years = self.get_covered_metadata()
        names = [c["company_name"] for c in companies] if companies else list(DEFAULT_COMPANIES)
        return build_schema_prompt(companies=names, years=years)

    def compile_deterministic_sql(
        self,
        question: str,
        companies: list[str] | None = None,
        years: list[int] | None = None,
    ) -> str:
        """Structured semantic SQL compiler for offline / fallback mode (still verified by AST guardrail)."""
        _, avail_years = self.get_covered_metadata()
        latest_year = avail_years[-1] if avail_years else DEFAULT_YEARS[-1]
        comps = companies if companies is not None else extract_companies(question)
        yrs = years if years is not None else extract_years(question, available_years=avail_years)
        metric_cols = extract_metric_columns(question)

        if not metric_cols:
            metric_cols = [
                "revenue_yi",
                "revenue_yoy_pct",
                "net_profit_yi",
                "net_profit_yoy_pct",
                "gross_margin_pct",
                "roe_pct",
                "operating_cashflow_yi",
            ]

        primary_metric = metric_cols[0]
        is_avg = bool(re.search(r"平均|均值", question)) and not bool(re.search(r"每年|逐年|趋势|各年", question))
        is_sum = bool(re.search(r"累计|合计|总和", question))
        is_ranking = bool(re.search(r"最高|最低|排名|排序|第一|前[二三四五1-5]|哪家|谁最|对比|比较", question))
        is_asc = bool(re.search(r"最低|最少|最小|倒数|负债率最低", question))
        need_industry = bool(re.search(r"行业|总部|交易所", question))

        where_parts: list[str] = []
        if comps:
            in_vals = ", ".join(f"'{c}'" for c in comps)
            where_parts.append(f"f.company_name IN ({in_vals})")
        if yrs:
            if len(yrs) == 1:
                where_parts.append(f"f.fiscal_year = {yrs[0]}")
            else:
                where_parts.append(f"f.fiscal_year IN ({', '.join(str(y) for y in yrs)})")
        elif is_ranking and not is_avg and not is_sum and not comps:
            # Default cross-company ranking to latest audited fiscal year in DB unless range requested
            where_parts.append(f"f.fiscal_year = {latest_year}")

        where_clause = f"WHERE {' AND '.join(where_parts)}" if where_parts else ""
        join_clause = "JOIN companies c ON f.stock_code = c.stock_code" if need_industry else ""

        if (is_avg or is_sum) and not (len(yrs) == 1):
            agg_fn = "AVG" if is_avg else "SUM"
            alias = "avg_val" if is_avg else "sum_val"
            order_dir = "ASC" if is_asc else "DESC"
            return (
                f"SELECT f.company_name, f.stock_code, "
                f"ROUND({agg_fn}(f.{primary_metric}), 2) AS {alias}, "
                f"COUNT(*) AS years_count "
                f"FROM financial_annual_metrics f {join_clause} {where_clause} "
                f"GROUP BY f.company_name, f.stock_code "
                f"ORDER BY {alias} {order_dir} LIMIT 20"
            ).strip()

        select_cols = ["f.company_name", "f.stock_code", "f.fiscal_year"]
        if need_industry:
            select_cols.append("c.industry")
        for col in metric_cols[:6]:
            select_cols.append(f"f.{col}")

        if is_ranking:
            order_dir = "ASC" if is_asc else "DESC"
            order_clause = f"ORDER BY f.{primary_metric} {order_dir}, f.fiscal_year DESC"
        elif comps and len(comps) == 1:
            order_clause = "ORDER BY f.fiscal_year ASC"
        else:
            order_clause = "ORDER BY f.fiscal_year DESC, f.revenue_yi DESC"

        return (
            f"SELECT {', '.join(select_cols)} "
            f"FROM financial_annual_metrics f {join_clause} {where_clause} "
            f"{order_clause} LIMIT 30"
        ).strip()

    def _repair_sql_deterministically(self, broken_sql: str, error_msg: str, question: str, companies: list[str] | None, years: list[int] | None) -> str:
        """Heuristic self-reflection repair when operating without live LLM."""
        fixed = broken_sql
        common_typos = {
            r"\brevenue\b": "revenue_yi",
            r"\bnet_profit\b": "net_profit_yi",
            r"\bgross_margin\b": "gross_margin_pct",
            r"\broe\b": "roe_pct",
            r"\brd_expense\b": "rd_expense_yi",
            r"\boperating_cashflow\b": "operating_cashflow_yi",
            r"\byear\b": "fiscal_year",
        }
        changed = False
        for pat, repl in common_typos.items():
            if re.search(pat, fixed):
                fixed = re.sub(pat, repl, fixed)
                changed = True
        if changed and fixed != broken_sql:
            return fixed
        return self.compile_deterministic_sql(question, companies=companies, years=years)

    def run_with_reflection(
        self,
        question: str,
        companies: list[str] | None = None,
        years: list[int] | None = None,
        initial_sql_override: str | None = None,
    ) -> tuple[SqlExecutionResult, int, int, list[dict[str, Any]]]:
        """
        Generate SQL -> AST Guardrail -> Execute -> On error, reflect & rewrite up to max_sql_retries.
        Returns (final_result, prompt_tokens, completion_tokens, attempt_history).
        """
        prompt_tokens = 0
        completion_tokens = 0
        attempts: list[dict[str, Any]] = []
        max_attempts = self.settings.max_sql_retries + 1

        schema_prompt = self.get_schema_prompt()
        if initial_sql_override is not None:
            sql = initial_sql_override
        elif self.llm.is_live:
            messages = [
                {"role": "system", "content": schema_prompt},
                {"role": "user", "content": f"请为以下A股财务问题生成只读 SQL：\n{question}"},
            ]
            res = self.llm.chat(messages, temperature=0.0, max_tokens=400)
            sql = res.text.strip()
            prompt_tokens += res.prompt_tokens
            completion_tokens += res.completion_tokens
        else:
            sql = self.compile_deterministic_sql(question, companies=companies, years=years)

        last_result: SqlExecutionResult | None = None
        for attempt in range(1, max_attempts + 1):
            exec_res = self.executor.execute_readonly(sql, attempt=attempt)
            attempts.append(
                {
                    "attempt": attempt,
                    "sql": exec_res.sql,
                    "success": exec_res.success,
                    "guardrail_passed": exec_res.guardrail_passed,
                    "error": exec_res.error,
                    "row_count": exec_res.row_count,
                }
            )
            last_result = exec_res
            if exec_res.success:
                return exec_res, prompt_tokens, completion_tokens, attempts

            # Do not retry if the user explicitly attempted a malicious write/DDL injection
            if not exec_res.guardrail_passed and initial_sql_override is None and not self.llm.is_live:
                break

            if attempt < max_attempts:
                if self.llm.is_live:
                    repair_messages = [
                        {"role": "system", "content": schema_prompt},
                        {
                            "role": "user",
                            "content": (
                                f"原问题：{question}\n"
                                f"上一次生成的 SQL：\n{sql}\n"
                                f"执行报错：{exec_res.error}\n"
                                "请根据表结构修正为合法的只读 SELECT 语句，仅输出 SQL。"
                            ),
                        },
                    ]
                    rep = self.llm.chat(repair_messages, temperature=0.0, max_tokens=400)
                    sql = rep.text.strip()
                    prompt_tokens += rep.prompt_tokens
                    completion_tokens += rep.completion_tokens
                else:
                    sql = self._repair_sql_deterministically(sql, exec_res.error, question, companies, years)

        assert last_result is not None
        return last_result, prompt_tokens, completion_tokens, attempts
