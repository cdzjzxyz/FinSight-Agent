"""Build local SQLite database (data/finsight.db) directly from docker/mysql/init.sql.

Allows CI runners and offline contributors to initialize all 6 A-share companies
and 24 audited 2022-2025 annual financial metric rows without external network access.
"""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_INIT_SQL = BASE_DIR / "docker" / "mysql" / "init.sql"
DEFAULT_SQLITE_PATH = BASE_DIR / "data" / "finsight.db"

MYSQL_ONLY_PREFIXES = (
    "CREATE DATABASE",
    "USE ",
    "CREATE USER",
    "REVOKE ",
    "GRANT ",
    "FLUSH ",
)


def seed_sqlite_from_init_sql(
    init_sql_path: Path = DEFAULT_INIT_SQL,
    sqlite_path: Path = DEFAULT_SQLITE_PATH,
) -> tuple[int, int]:
    """Convert MySQL seed SQL into SQLite schema/rows and return (companies, metrics)."""
    raw_sql = init_sql_path.read_text(encoding="utf-8")
    sqlite_path.parent.mkdir(parents=True, exist_ok=True)

    statements: list[str] = []
    buf: list[str] = []
    for line in raw_sql.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("--"):
            continue
        buf.append(line)
        if stripped.endswith(";"):
            stmt = "\n".join(buf).strip()
            buf = []
            upper = stmt.upper()
            if any(upper.startswith(prefix) for prefix in MYSQL_ONLY_PREFIXES):
                continue
            stmt = re.sub(
                r"\bINT\s+AUTO_INCREMENT\s+PRIMARY\s+KEY\b",
                "INTEGER PRIMARY KEY AUTOINCREMENT",
                stmt,
                flags=re.IGNORECASE,
            )
            statements.append(stmt)

    conn = sqlite3.connect(str(sqlite_path))
    try:
        cur = conn.cursor()
        for stmt in statements:
            cur.execute(stmt)
        conn.commit()
        companies = cur.execute("SELECT COUNT(*) FROM companies").fetchone()[0]
        metrics = cur.execute("SELECT COUNT(*) FROM financial_annual_metrics").fetchone()[0]
    finally:
        conn.close()

    return int(companies), int(metrics)


def main() -> None:
    companies, metrics = seed_sqlite_from_init_sql()
    print(f"[OK] Seeded {DEFAULT_SQLITE_PATH}: {companies} companies, {metrics} metric rows.")


if __name__ == "__main__":
    main()
