"""
Strict Read-Only SQL Guardrail using sqlparse AST inspection.

Blocks multi-statement queries, write/DDL/DCL operations, SQL comments,
unauthorized tables, and unbounded result sets.
"""

from __future__ import annotations

import re
import time
from typing import Any

import sqlparse
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine

from app.config import Settings, get_settings
from app.schemas import SqlExecutionResult

FORBIDDEN_KEYWORDS = {
    "INSERT", "UPDATE", "DELETE", "DROP", "ALTER", "TRUNCATE", "CREATE",
    "REPLACE", "ATTACH", "DETACH", "PRAGMA", "GRANT", "REVOKE", "EXEC",
    "EXECUTE", "CALL", "OUTFILE", "DUMPFILE", "LOAD_FILE", "SLEEP",
    "BENCHMARK", "MERGE", "VACUUM", "REINDEX",
}
ALLOWED_TABLES = {"companies", "financial_annual_metrics"}
TABLE_REF_RE = re.compile(r"\b(?:FROM|JOIN)\s+([`\"'\[]?[a-zA-Z_][a-zA-Z0-9_]*[`\"'\]]?)", flags=re.I)


class SQLSecurityError(ValueError):
    """Raised when a generated SQL query violates read-only guardrails."""


class ReadOnlySQLGuardrail:
    def __init__(self, row_limit: int = 50) -> None:
        self.row_limit = row_limit

    def validate_and_sanitize(self, raw_sql: str) -> str:
        sql = raw_sql.strip()
        # Strip optional markdown code fences
        fence = re.search(r"```(?:sql)?\s*(.*?)\s*```", sql, flags=re.S | re.I)
        if fence:
            sql = fence.group(1).strip()
        sql = sql.rstrip(";").strip()
        if not sql:
            raise SQLSecurityError("SQL 语句为空。")

        if "--" in sql or "/*" in sql or "*/" in sql:
            raise SQLSecurityError("禁止在 SQL 中包含注释符（-- 或 /* */），防止注入绕过。")

        statements = [s for s in sqlparse.parse(sql) if str(s).strip()]
        if len(statements) != 1:
            raise SQLSecurityError(f"仅允许执行单条 SELECT 查询，检测到 {len(statements)} 条语句。")

        stmt = statements[0]
        if stmt.get_type() != "SELECT":
            raise SQLSecurityError(f"仅允许只读 SELECT 查询，拒绝语句类型：{stmt.get_type()}。")

        # Token-level keyword scan
        upper_tokens = {
            tok.value.upper()
            for tok in stmt.flatten()
            if not tok.is_whitespace and tok.ttype is not sqlparse.tokens.String.Single
        }
        blocked = upper_tokens & FORBIDDEN_KEYWORDS
        if blocked:
            raise SQLSecurityError(f"检测到禁止的高危 SQL 关键字：{', '.join(sorted(blocked))}。")

        # Verify table allowlist
        referenced = {
            m.group(1).strip("`\"'[]").lower()
            for m in TABLE_REF_RE.finditer(sql)
        }
        if not referenced:
            raise SQLSecurityError("SQL 必须显式指定允许的数据表（companies 或 financial_annual_metrics）。")
        unauthorized = referenced - ALLOWED_TABLES
        if unauthorized:
            raise SQLSecurityError(f"拒绝访问未授权表：{', '.join(sorted(unauthorized))}。")

        # Enforce row limit ceiling
        limit_match = re.search(r"\bLIMIT\s+(\d+)", sql, flags=re.I)
        if limit_match:
            if int(limit_match.group(1)) > self.row_limit:
                sql = re.sub(r"\bLIMIT\s+\d+", f"LIMIT {self.row_limit}", sql, flags=re.I)
        else:
            sql = f"{sql} LIMIT {self.row_limit}"
        return sql


class FinancialSQLExecutor:
    """Executes validated read-only SQL queries against SQLite or MySQL."""

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()
        self.guardrail = ReadOnlySQLGuardrail(row_limit=self.settings.sql_row_limit)
        self.engine: Engine = create_engine(
            self.settings.database_url,
            pool_pre_ping=True,
            future=True,
        )

    def execute_readonly(self, raw_sql: str, attempt: int = 1) -> SqlExecutionResult:
        t0 = time.perf_counter()
        try:
            safe_sql = self.guardrail.validate_and_sanitize(raw_sql)
        except SQLSecurityError as exc:
            return SqlExecutionResult(
                sql=raw_sql,
                success=False,
                error=str(exc),
                latency_ms=round((time.perf_counter() - t0) * 1000, 2),
                attempt=attempt,
                guardrail_passed=False,
            )

        try:
            with self.engine.connect() as conn:
                if self.engine.dialect.name == "sqlite":
                    conn.execute(text("PRAGMA query_only = ON"))
                result = conn.execute(text(safe_sql))
                columns = list(result.keys())
                raw_rows = result.fetchmany(self.settings.sql_row_limit)
                rows = [
                    {col: self._normalize_val(val) for col, val in zip(columns, row)}
                    for row in raw_rows
                ]
            return SqlExecutionResult(
                sql=safe_sql,
                success=True,
                columns=columns,
                rows=rows,
                row_count=len(rows),
                latency_ms=round((time.perf_counter() - t0) * 1000, 2),
                attempt=attempt,
                guardrail_passed=True,
            )
        except Exception as exc:
            return SqlExecutionResult(
                sql=safe_sql,
                success=False,
                error=f"SQL 执行失败：{exc}",
                latency_ms=round((time.perf_counter() - t0) * 1000, 2),
                attempt=attempt,
                guardrail_passed=True,
            )

    @staticmethod
    def _normalize_val(val: Any) -> Any:
        if val is None:
            return None
        try:
            from decimal import Decimal

            if isinstance(val, Decimal):
                return float(val)
        except Exception:
            pass
        return val
