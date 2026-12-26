"""
Fetch 100% real A-share financial datasets for FinSight-Agent:
1. Official Annual Report Summary PDFs (2024 & 2025) from CNINFO (巨潮资讯网).
2. Audited 2022-2025 annual financial statements via AkShare (同花顺财务摘要/利润表/现金流量表).
3. Build local SQLite DB (data/finsight.db) + MySQL init seed (docker/mysql/init.sql).
"""

from __future__ import annotations

import json
import re
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any

import akshare as ak
import pandas as pd
import requests

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
PDF_DIR = DATA_DIR / "pdfs"
SQLITE_PATH = DATA_DIR / "finsight.db"
MYSQL_INIT_PATH = BASE_DIR / "docker" / "mysql" / "init.sql"
METADATA_PATH = DATA_DIR / "corpus_manifest.json"

COMPANIES: list[dict[str, str]] = [
    {
        "stock_code": "600519",
        "company_name": "贵州茅台",
        "full_name": "贵州茅台酒股份有限公司",
        "exchange": "SSE",
        "cninfo_column": "sse",
        "industry": "白酒与食品饮料",
        "headquarters": "贵州遵义",
    },
    {
        "stock_code": "300750",
        "company_name": "宁德时代",
        "full_name": "宁德时代新能源科技股份有限公司",
        "exchange": "SZSE",
        "cninfo_column": "szse",
        "industry": "动力电池与储能",
        "headquarters": "福建宁德",
    },
    {
        "stock_code": "002594",
        "company_name": "比亚迪",
        "full_name": "比亚迪股份有限公司",
        "exchange": "SZSE",
        "cninfo_column": "szse",
        "industry": "新能源汽车与电子",
        "headquarters": "广东深圳",
    },
    {
        "stock_code": "000333",
        "company_name": "美的集团",
        "full_name": "美的集团股份有限公司",
        "exchange": "SZSE",
        "cninfo_column": "szse",
        "industry": "智能家居与工业技术",
        "headquarters": "广东佛山",
    },
    {
        "stock_code": "002230",
        "company_name": "科大讯飞",
        "full_name": "科大讯飞股份有限公司",
        "exchange": "SZSE",
        "cninfo_column": "szse",
        "industry": "人工智能与语音大模型",
        "headquarters": "安徽合肥",
    },
    {
        "stock_code": "600276",
        "company_name": "恒瑞医药",
        "full_name": "江苏恒瑞医药股份有限公司",
        "exchange": "SSE",
        "cninfo_column": "sse",
        "industry": "创新药与医药制造",
        "headquarters": "江苏连云港",
    },
]

TARGET_YEARS = [2022, 2023, 2024, 2025]
PDF_YEARS = [2024, 2025]

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Referer": "http://www.cninfo.com.cn/",
}


def parse_cn_amount_yi(val: Any) -> float | None:
    """Convert Tonghuashun Chinese currency strings (e.g. '1741.44亿', '3285万') to 亿元."""
    if val is None or val is False:
        return None
    s = str(val).strip().replace(",", "")
    if not s or s.lower() in {"false", "nan", "none", "--", "-"}:
        return None
    try:
        if s.endswith("万亿"):
            return round(float(s[:-2]) * 10000.0, 4)
        if s.endswith("亿"):
            return round(float(s[:-1]), 4)
        if s.endswith("万"):
            return round(float(s[:-1]) / 10000.0, 4)
        return round(float(s) / 1e8, 4) if abs(float(s)) > 1e5 else round(float(s), 4)
    except ValueError:
        return None


def parse_pct(val: Any) -> float | None:
    if val is None or val is False:
        return None
    s = str(val).strip().replace("%", "").replace(",", "")
    if not s or s.lower() in {"false", "nan", "none", "--", "-"}:
        return None
    try:
        return round(float(s), 2)
    except ValueError:
        return None


def parse_float(val: Any) -> float | None:
    if val is None or val is False:
        return None
    s = str(val).strip().replace(",", "")
    if not s or s.lower() in {"false", "nan", "none", "--", "-"}:
        return None
    try:
        return round(float(s), 4)
    except ValueError:
        return None


def get_cninfo_org_map() -> dict[str, str]:
    """Fetch official CNINFO stock_code -> orgId mapping."""
    url = "http://www.cninfo.com.cn/new/data/szse_stock.json"
    r = requests.get(url, headers=HEADERS, timeout=15)
    r.raise_for_status()
    stock_list = r.json().get("stockList", [])
    return {item["code"]: item["orgId"] for item in stock_list if "code" in item and "orgId" in item}


def fetch_cninfo_summary_pdfs() -> list[dict[str, Any]]:
    """Download official 2024 & 2025 Annual Report Summary PDFs from CNINFO."""
    PDF_DIR.mkdir(parents=True, exist_ok=True)
    org_map = get_cninfo_org_map()
    downloaded: list[dict[str, Any]] = []

    query_url = "http://www.cninfo.com.cn/new/hisAnnouncement/query"
    for comp in COMPANIES:
        code = comp["stock_code"]
        name = comp["company_name"]
        org_id = org_map.get(code, "")
        if not org_id:
            print(f"[WARN] orgId not found for {name} ({code})")
            continue

        for year in PDF_YEARS:
            out_file = PDF_DIR / f"{code}_{name}_{year}年年度报告摘要.pdf"
            payload = {
                "pageNum": 1,
                "pageSize": 15,
                "column": comp["cninfo_column"],
                "tabName": "fulltext",
                "stock": f"{code},{org_id}",
                "searchkey": f"{year}年年度报告摘要",
                "category": "category_ndbg_szsh",
                "isHLtitle": "false",
            }
            try:
                resp = requests.post(query_url, data=payload, headers=HEADERS, timeout=15)
                resp.raise_for_status()
                anns = resp.json().get("announcements") or []
                # Pick exact summary PDF, excluding English / 英文 / 修订取消 notice unless updated version
                chosen = None
                for ann in anns:
                    title = re.sub(r"<[^>]+>", "", str(ann.get("announcementTitle", "")))
                    if f"{year}" in title and "摘要" in title and "英文" not in title and "取消" not in title:
                        if str(ann.get("adjunctUrl", "")).lower().endswith(".pdf"):
                            chosen = ann
                            break
                if not chosen:
                    print(f"[INFO] No official {year} summary PDF found for {name} ({code})")
                    continue

                pdf_url = f"https://static.cninfo.com.cn/{chosen['adjunctUrl']}"
                clean_title = re.sub(r"<[^>]+>", "", str(chosen.get("announcementTitle", "")))
                if not out_file.exists() or out_file.stat().st_size < 10_000:
                    pdf_resp = requests.get(pdf_url, headers=HEADERS, timeout=30)
                    pdf_resp.raise_for_status()
                    out_file.write_bytes(pdf_resp.content)
                    time.sleep(0.3)

                size_kb = round(out_file.stat().st_size / 1024, 1)
                print(f"[PDF OK] {name} {year}: {out_file.name} ({size_kb} KB)")
                downloaded.append(
                    {
                        "stock_code": code,
                        "company_name": name,
                        "fiscal_year": year,
                        "title": clean_title,
                        "file_name": out_file.name,
                        "source_url": pdf_url,
                        "size_kb": size_kb,
                    }
                )
            except Exception as exc:
                print(f"[PDF ERR] {name} {year}: {exc}")
    return downloaded


def fetch_financial_metrics() -> list[dict[str, Any]]:
    """Fetch 2022-2025 audited annual financial metrics from AkShare (Tonghuashun)."""
    records: list[dict[str, Any]] = []
    for comp in COMPANIES:
        code = comp["stock_code"]
        name = comp["company_name"]
        abs_df = ak.stock_financial_abstract_ths(symbol=code, indicator="按年度")
        ben_df = ak.stock_financial_benefit_ths(symbol=code, indicator="按年度")
        csh_df = ak.stock_financial_cash_ths(symbol=code, indicator="按年度")

        abs_map = {str(r["报告期"]).strip(): r for _, r in abs_df.iterrows()}
        ben_map = {str(r["报告期"]).strip(): r for _, r in ben_df.iterrows()}
        csh_map = {str(r["报告期"]).strip(): r for _, r in csh_df.iterrows()}

        for yr in TARGET_YEARS:
            key = str(yr)
            a = abs_map.get(key)
            b = ben_map.get(key)
            c = csh_map.get(key)
            if a is None:
                continue

            rev = parse_cn_amount_yi(a.get("营业总收入"))
            np_attr = parse_cn_amount_yi(b.get("归属于母公司所有者的净利润") if b is not None else a.get("净利润"))
            if np_attr is None:
                np_attr = parse_cn_amount_yi(a.get("净利润"))
            rd_exp = parse_cn_amount_yi(b.get("研发费用")) if b is not None else None
            rd_ratio = round((rd_exp / rev) * 100.0, 2) if (rd_exp is not None and rev and rev > 0) else None
            ocf = parse_cn_amount_yi(c.get("经营活动产生的现金流量净额")) if c is not None else None
            icf = parse_cn_amount_yi(c.get("投资活动产生的现金流量净额")) if c is not None else None
            fcf = parse_cn_amount_yi(c.get("筹资活动产生的现金流量净额")) if c is not None else None

            rec = {
                "stock_code": code,
                "company_name": name,
                "fiscal_year": yr,
                "revenue_yi": rev,
                "revenue_yoy_pct": parse_pct(a.get("营业总收入同比增长率")),
                "net_profit_yi": np_attr,
                "net_profit_yoy_pct": parse_pct(a.get("净利润同比增长率")),
                "non_gaap_profit_yi": parse_cn_amount_yi(a.get("扣非净利润")),
                "gross_margin_pct": parse_pct(a.get("销售毛利率")),
                "net_margin_pct": parse_pct(a.get("销售净利率")),
                "roe_pct": parse_pct(a.get("净资产收益率")),
                "debt_ratio_pct": parse_pct(a.get("资产负债率")),
                "eps_yuan": parse_float(a.get("基本每股收益")),
                "ocf_per_share_yuan": parse_float(a.get("每股经营现金流")),
                "rd_expense_yi": rd_exp,
                "rd_ratio_pct": rd_ratio,
                "selling_expense_yi": parse_cn_amount_yi(b.get("销售费用")) if b is not None else None,
                "admin_expense_yi": parse_cn_amount_yi(b.get("管理费用")) if b is not None else None,
                "operating_cashflow_yi": ocf,
                "investing_cashflow_yi": icf,
                "financing_cashflow_yi": fcf,
                "cash_to_profit_ratio": round(ocf / np_attr, 2) if (ocf is not None and np_attr and np_attr != 0) else None,
            }
            records.append(rec)
        print(f"[FIN OK] {name} ({code}): loaded {len([r for r in records if r['stock_code'] == code])} fiscal years")
    return records


def build_sqlite_and_mysql_seed(metrics: list[dict[str, Any]]) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    MYSQL_INIT_PATH.parent.mkdir(parents=True, exist_ok=True)

    if SQLITE_PATH.exists():
        SQLITE_PATH.unlink()

    ddl_companies = """
    CREATE TABLE companies (
        stock_code VARCHAR(16) PRIMARY KEY,
        company_name VARCHAR(64) NOT NULL,
        full_name VARCHAR(128) NOT NULL,
        exchange VARCHAR(16) NOT NULL,
        industry VARCHAR(64) NOT NULL,
        headquarters VARCHAR(64) NOT NULL
    );
    """
    ddl_metrics = """
    CREATE TABLE financial_annual_metrics (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        stock_code VARCHAR(16) NOT NULL,
        company_name VARCHAR(64) NOT NULL,
        fiscal_year INT NOT NULL,
        revenue_yi DECIMAL(12, 2),
        revenue_yoy_pct DECIMAL(8, 2),
        net_profit_yi DECIMAL(12, 2),
        net_profit_yoy_pct DECIMAL(8, 2),
        non_gaap_profit_yi DECIMAL(12, 2),
        gross_margin_pct DECIMAL(8, 2),
        net_margin_pct DECIMAL(8, 2),
        roe_pct DECIMAL(8, 2),
        debt_ratio_pct DECIMAL(8, 2),
        eps_yuan DECIMAL(8, 4),
        ocf_per_share_yuan DECIMAL(8, 4),
        rd_expense_yi DECIMAL(12, 2),
        rd_ratio_pct DECIMAL(8, 2),
        selling_expense_yi DECIMAL(12, 2),
        admin_expense_yi DECIMAL(12, 2),
        operating_cashflow_yi DECIMAL(12, 2),
        investing_cashflow_yi DECIMAL(12, 2),
        financing_cashflow_yi DECIMAL(12, 2),
        cash_to_profit_ratio DECIMAL(8, 2),
        UNIQUE(stock_code, fiscal_year)
    );
    """

    conn = sqlite3.connect(SQLITE_PATH)
    conn.execute(ddl_companies)
    conn.execute(ddl_metrics)

    for c in COMPANIES:
        conn.execute(
            "INSERT INTO companies (stock_code, company_name, full_name, exchange, industry, headquarters) VALUES (?, ?, ?, ?, ?, ?)",
            (c["stock_code"], c["company_name"], c["full_name"], c["exchange"], c["industry"], c["headquarters"]),
        )

    cols = [
        "stock_code", "company_name", "fiscal_year",
        "revenue_yi", "revenue_yoy_pct", "net_profit_yi", "net_profit_yoy_pct", "non_gaap_profit_yi",
        "gross_margin_pct", "net_margin_pct", "roe_pct", "debt_ratio_pct",
        "eps_yuan", "ocf_per_share_yuan",
        "rd_expense_yi", "rd_ratio_pct", "selling_expense_yi", "admin_expense_yi",
        "operating_cashflow_yi", "investing_cashflow_yi", "financing_cashflow_yi", "cash_to_profit_ratio",
    ]
    placeholders = ", ".join(["?"] * len(cols))
    for m in metrics:
        conn.execute(
            f"INSERT INTO financial_annual_metrics ({', '.join(cols)}) VALUES ({placeholders})",
            tuple(m[k] for k in cols),
        )
    conn.commit()
    conn.close()

    # Export MySQL init.sql with dedicated read-only user finsight_ro
    def sql_val(v: Any) -> str:
        if v is None:
            return "NULL"
        if isinstance(v, (int, float)):
            return str(v)
        escaped = str(v).replace("'", "''")
        return f"'{escaped}'"

    lines = [
        "-- Auto-generated real A-share financial database seed (2022-2025, source: AkShare/CNINFO)",
        "CREATE DATABASE IF NOT EXISTS finsight DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;",
        "USE finsight;",
        "DROP TABLE IF EXISTS financial_annual_metrics;",
        "DROP TABLE IF EXISTS companies;",
        ddl_companies.strip(),
        ddl_metrics.replace("INTEGER PRIMARY KEY AUTOINCREMENT", "INT AUTO_INCREMENT PRIMARY KEY").strip(),
    ]
    for c in COMPANIES:
        vals = ", ".join(sql_val(c[k]) for k in ["stock_code", "company_name", "full_name", "exchange", "industry", "headquarters"])
        lines.append(
            f"INSERT INTO companies (stock_code, company_name, full_name, exchange, industry, headquarters) VALUES ({vals});"
        )
    for m in metrics:
        vals = ", ".join(sql_val(m[k]) for k in cols)
        lines.append(f"INSERT INTO financial_annual_metrics ({', '.join(cols)}) VALUES ({vals});")

    lines.extend(
        [
            "-- Least-privilege read-only user for Text-to-SQL Agent",
            "CREATE USER IF NOT EXISTS 'finsight_ro'@'%' IDENTIFIED BY 'finsight_ro_pass';",
            "REVOKE ALL PRIVILEGES, GRANT OPTION FROM 'finsight_ro'@'%';",
            "GRANT SELECT ON finsight.* TO 'finsight_ro'@'%';",
            "FLUSH PRIVILEGES;",
        ]
    )
    MYSQL_INIT_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"[DB OK] SQLite built at {SQLITE_PATH} ({len(metrics)} rows); MySQL seed at {MYSQL_INIT_PATH}")


def main() -> None:
    pdfs = fetch_cninfo_summary_pdfs()
    metrics = fetch_financial_metrics()
    build_sqlite_and_mysql_seed(metrics)
    manifest = {
        "companies": COMPANIES,
        "pdf_count": len(pdfs),
        "metric_rows": len(metrics),
        "pdfs": pdfs,
    }
    METADATA_PATH.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[DONE] Manifest saved to {METADATA_PATH} (PDFs={len(pdfs)}, FinancialRows={len(metrics)})")


if __name__ == "__main__":
    main()
