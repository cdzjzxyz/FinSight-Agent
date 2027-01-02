# -*- coding: utf-8 -*-
"""
On-demand asynchronous A-share company ingestion for FinSight-Agent.

Decouples heavy network/PDF/indexing work from the low-latency SSE chat path:
  POST /api/companies/ingest -> returns job_id immediately (202 Accepted)
  Background thread fetches CNINFO annual report summary PDFs + AkShare audited
  metrics, upserts into SQLite, registers dynamic aliases, and rebuilds Chroma/BM25.
"""

from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

import requests

from app.config import BASE_DIR, get_settings
from app.sql.text_to_sql import register_dynamic_company

STOCK_CODE_RE = re.compile(r"^\d{6}$")
CNINFO_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Referer": "http://www.cninfo.com.cn/",
}


def validate_stock_code(code: str) -> str:
    clean = (code or "").strip()
    if not STOCK_CODE_RE.match(clean):
        raise ValueError("请输入 6 位 A 股数字股票代码（例如 601318）")
    return clean


def infer_exchange(code: str) -> tuple[str, str]:
    """Return (exchange_code, cninfo_column) for a 6-digit A-share code."""
    if code.startswith(("60", "68", "90")):
        return "SSE", "sse"
    if code.startswith(("00", "30", "20")):
        return "SZSE", "szse"
    return "BSE", "bj"


def _parse_cn_amount_yi(val: Any) -> float | None:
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
        num = float(s)
        return round(num / 1e8, 4) if abs(num) > 1e5 else round(num, 4)
    except ValueError:
        return None


def _parse_pct(val: Any) -> float | None:
    if val is None or val is False:
        return None
    s = str(val).strip().replace("%", "").replace(",", "")
    if not s or s.lower() in {"false", "nan", "none", "--", "-"}:
        return None
    try:
        return round(float(s), 2)
    except ValueError:
        return None


def _parse_float(val: Any) -> float | None:
    if val is None or val is False:
        return None
    s = str(val).strip().replace(",", "")
    if not s or s.lower() in {"false", "nan", "none", "--", "-"}:
        return None
    try:
        return round(float(s), 4)
    except ValueError:
        return None


def lookup_cninfo_company(stock_code: str) -> dict[str, str]:
    """Resolve orgId and short name from CNINFO stock registry."""
    url = "http://www.cninfo.com.cn/new/data/szse_stock.json"
    resp = requests.get(url, headers=CNINFO_HEADERS, timeout=15)
    resp.raise_for_status()
    for item in resp.json().get("stockList", []):
        if item.get("code") == stock_code:
            exchange, column = infer_exchange(stock_code)
            short_name = str(item.get("zwjc") or stock_code).strip()
            return {
                "stock_code": stock_code,
                "org_id": str(item.get("orgId") or ""),
                "company_name": short_name,
                "full_name": short_name,
                "exchange": exchange,
                "cninfo_column": column,
                "industry": "动态接入标的",
                "headquarters": "-",
            }
    raise ValueError(f"未在巨潮资讯网找到股票代码 {stock_code}")


def resolve_sqlite_db_path(database_url: str | None = None) -> Path:
    """Resolve the active SQLite file path from Settings.database_url instead of hardcoding BASE_DIR."""
    url = (database_url or get_settings().database_url or "").strip()
    if url.startswith("sqlite:///"):
        raw = url[len("sqlite:///") :]
        if raw and raw != ":memory:":
            return Path(raw)
    return BASE_DIR / "data" / "finsight.db"


def download_company_summary_pdfs(
    company: dict[str, str], pdf_dir: Path, years: list[int]
) -> list[dict[str, Any]]:
    pdf_dir.mkdir(parents=True, exist_ok=True)
    code = company["stock_code"]
    name = company["company_name"]
    org_id = company["org_id"]
    query_url = "http://www.cninfo.com.cn/new/hisAnnouncement/query"
    downloaded: list[dict[str, Any]] = []

    # Query all annual reports for this company once (omitting brittle searchkey that misses SSE filings)
    payload = {
        "pageNum": 1,
        "pageSize": 30,
        "column": company["cninfo_column"],
        "tabName": "fulltext",
        "stock": f"{code},{org_id}",
        "category": "category_ndbg_szsh",
        "isHLtitle": "false",
    }
    resp = requests.post(query_url, data=payload, headers=CNINFO_HEADERS, timeout=15)
    resp.raise_for_status()
    anns = resp.json().get("announcements") or []

    def _clean_title(ann: dict[str, Any]) -> str:
        return re.sub(r"<[^>]+>", "", str(ann.get("announcementTitle", ""))).strip()

    def _is_valid_pdf(ann: dict[str, Any]) -> bool:
        t = _clean_title(ann)
        url_l = str(ann.get("adjunctUrl", "")).lower()
        return (
            url_l.endswith(".pdf")
            and "英文" not in t
            and "取消" not in t
            and "更正" not in t
            and "补充" not in t
        )

    valid_anns = [a for a in anns if _is_valid_pdf(a)]

    def _pick_for_year(yr: int) -> dict[str, Any] | None:
        # Prefer annual report summary first, then full annual report
        for ann in valid_anns:
            t = _clean_title(ann)
            if f"{yr}" in t and "摘要" in t:
                return ann
        for ann in valid_anns:
            t = _clean_title(ann)
            if f"{yr}" in t and "年度报告" in t:
                return ann
        return None

    chosen_pairs: list[tuple[int, dict[str, Any]]] = []
    for year in years:
        picked = _pick_for_year(year)
        if picked is not None:
            chosen_pairs.append((year, picked))

    # Fallback: if requested years aren't published yet (e.g. future clock), pull the 2 latest published reports
    if not chosen_pairs and valid_anns:
        seen_yrs: set[int] = set()
        for prefer_summary in (True, False):
            for ann in valid_anns:
                t = _clean_title(ann)
                if prefer_summary and "摘要" not in t:
                    continue
                if not prefer_summary and "年度报告" not in t:
                    continue
                m_yr = re.search(r"(20\d{2})\s*年", t)
                if not m_yr:
                    continue
                yr = int(m_yr.group(1))
                if yr in seen_yrs:
                    continue
                seen_yrs.add(yr)
                chosen_pairs.append((yr, ann))
                if len(chosen_pairs) >= 2:
                    break
            if len(chosen_pairs) >= 2:
                break

    for year, chosen in chosen_pairs:
        out_file = pdf_dir / f"{code}_{name}_{year}年年度报告摘要.pdf"
        pdf_url = f"https://static.cninfo.com.cn/{str(chosen['adjunctUrl']).lstrip('/')}"
        clean_title = _clean_title(chosen)
        if not out_file.exists() or out_file.stat().st_size < 10_000:
            pdf_resp = requests.get(pdf_url, headers=CNINFO_HEADERS, timeout=30)
            pdf_resp.raise_for_status()
            out_file.write_bytes(pdf_resp.content)
        downloaded.append(
            {
                "stock_code": code,
                "company_name": name,
                "fiscal_year": year,
                "title": clean_title,
                "file_name": out_file.name,
                "source_url": pdf_url,
                "size_kb": round(out_file.stat().st_size / 1024, 1),
            }
        )
    return downloaded


def fetch_company_metrics_akshare(
    company: dict[str, str], target_years: list[int]
) -> list[dict[str, Any]]:
    import akshare as ak

    code = company["stock_code"]
    name = company["company_name"]
    abs_df = ak.stock_financial_abstract_ths(symbol=code, indicator="按年度")
    ben_df = ak.stock_financial_benefit_ths(symbol=code, indicator="按年度")
    csh_df = ak.stock_financial_cash_ths(symbol=code, indicator="按年度")

    abs_map = {str(r["报告期"]).strip(): r for _, r in abs_df.iterrows()}
    ben_map = {str(r["报告期"]).strip(): r for _, r in ben_df.iterrows()}
    csh_map = {str(r["报告期"]).strip(): r for _, r in csh_df.iterrows()}

    records: list[dict[str, Any]] = []
    for yr in target_years:
        key = str(yr)
        a = abs_map.get(key)
        b = ben_map.get(key)
        c = csh_map.get(key)
        if a is None:
            continue

        rev = _parse_cn_amount_yi(a.get("营业总收入"))
        np_attr = _parse_cn_amount_yi(
            b.get("归属于母公司所有者的净利润") if b is not None else a.get("净利润")
        )
        if np_attr is None:
            np_attr = _parse_cn_amount_yi(a.get("净利润"))
        rd_exp = _parse_cn_amount_yi(b.get("研发费用")) if b is not None else None
        rd_ratio = (
            round((rd_exp / rev) * 100.0, 2)
            if (rd_exp is not None and rev and rev > 0)
            else None
        )
        ocf = _parse_cn_amount_yi(c.get("经营活动产生的现金流量净额")) if c is not None else None
        icf = _parse_cn_amount_yi(c.get("投资活动产生的现金流量净额")) if c is not None else None
        fcf = _parse_cn_amount_yi(c.get("筹资活动产生的现金流量净额")) if c is not None else None

        records.append(
            {
                "stock_code": code,
                "company_name": name,
                "fiscal_year": yr,
                "revenue_yi": rev,
                "revenue_yoy_pct": _parse_pct(a.get("营业总收入同比增长率")),
                "net_profit_yi": np_attr,
                "net_profit_yoy_pct": _parse_pct(a.get("净利润同比增长率")),
                "non_gaap_profit_yi": _parse_cn_amount_yi(a.get("扣非净利润")),
                "gross_margin_pct": _parse_pct(a.get("销售毛利率")),
                "net_margin_pct": _parse_pct(a.get("销售净利率")),
                "roe_pct": _parse_pct(a.get("净资产收益率")),
                "debt_ratio_pct": _parse_pct(a.get("资产负债率")),
                "eps_yuan": _parse_float(a.get("基本每股收益")),
                "ocf_per_share_yuan": _parse_float(a.get("每股经营现金流")),
                "rd_expense_yi": rd_exp,
                "rd_ratio_pct": rd_ratio,
                "selling_expense_yi": _parse_cn_amount_yi(b.get("销售费用")) if b is not None else None,
                "admin_expense_yi": _parse_cn_amount_yi(b.get("管理费用")) if b is not None else None,
                "operating_cashflow_yi": ocf,
                "investing_cashflow_yi": icf,
                "financing_cashflow_yi": fcf,
                "cash_to_profit_ratio": (
                    round(ocf / np_attr, 2)
                    if (ocf is not None and np_attr and np_attr != 0)
                    else None
                ),
            }
        )
    return records


def upsert_company_and_metrics(
    db_path: Path, company: dict[str, str], metrics: list[dict[str, Any]]
) -> int:
    """Parameterized SQLite upsert for dynamically ingested A-share company."""
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            """
            INSERT INTO companies (stock_code, company_name, full_name, exchange, industry, headquarters)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(stock_code) DO UPDATE SET
                company_name=excluded.company_name,
                full_name=excluded.full_name,
                exchange=excluded.exchange
            """,
            (
                company["stock_code"],
                company["company_name"],
                company.get("full_name", company["company_name"]),
                company["exchange"],
                company.get("industry", "动态接入标的"),
                company.get("headquarters", "-"),
            ),
        )
        cols = [
            "stock_code",
            "company_name",
            "fiscal_year",
            "revenue_yi",
            "revenue_yoy_pct",
            "net_profit_yi",
            "net_profit_yoy_pct",
            "non_gaap_profit_yi",
            "gross_margin_pct",
            "net_margin_pct",
            "roe_pct",
            "debt_ratio_pct",
            "eps_yuan",
            "ocf_per_share_yuan",
            "rd_expense_yi",
            "rd_ratio_pct",
            "selling_expense_yi",
            "admin_expense_yi",
            "operating_cashflow_yi",
            "investing_cashflow_yi",
            "financing_cashflow_yi",
            "cash_to_profit_ratio",
        ]
        placeholders = ", ".join("?" for _ in cols)
        update_clause = ", ".join(
            f"{c}=excluded.{c}" for c in cols if c not in {"stock_code", "fiscal_year"}
        )
        sql = (
            f"INSERT INTO financial_annual_metrics ({', '.join(cols)}) "
            f"VALUES ({placeholders}) "
            f"ON CONFLICT(stock_code, fiscal_year) DO UPDATE SET {update_clause}"
        )
        for row in metrics:
            conn.execute(sql, tuple(row.get(c) for c in cols))
        conn.commit()
        return len(metrics)
    finally:
        conn.close()


def _update_manifest(manifest_path: Path, new_pdfs: list[dict[str, Any]]) -> None:
    if not new_pdfs:
        return
    data: dict[str, Any] = {"pdfs": []}
    if manifest_path.exists():
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    existing = {item["file_name"]: item for item in data.get("pdfs", [])}
    for pdf in new_pdfs:
        existing[pdf["file_name"]] = pdf
    data["pdfs"] = list(existing.values())
    manifest_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


@dataclass
class IngestJob:
    job_id: str
    stock_code: str
    years: list[int]
    status: str = "queued"
    progress_pct: int = 0
    message: str = "已加入异步入库队列"
    company_name: str | None = None
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    result: dict[str, Any] | None = None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "stock_code": self.stock_code,
            "company_name": self.company_name,
            "years": self.years,
            "status": self.status,
            "progress_pct": self.progress_pct,
            "message": self.message,
            "result": self.result,
            "error": self.error,
            "created_at": round(self.created_at, 2),
            "updated_at": round(self.updated_at, 2),
        }


class CompanyIngestManager:
    """Thread-safe single-writer async ingestion manager."""

    def __init__(
        self,
        *,
        db_path: Path | None = None,
        pdf_dir: Path | None = None,
        manifest_path: Path | None = None,
        on_indexed: Callable[[dict[str, str]], dict[str, Any]] | None = None,
    ) -> None:
        settings = get_settings()
        self.db_path = db_path or resolve_sqlite_db_path(settings.database_url)
        self.pdf_dir = pdf_dir or Path(settings.pdf_dir)
        self.manifest_path = manifest_path or (self.pdf_dir.parent / "corpus_manifest.json")
        self.on_indexed = on_indexed

        self._lock = threading.Lock()
        self._jobs: dict[str, IngestJob] = {}
        self._writer_lock = threading.Lock()

    def _set_state(
        self,
        job: IngestJob,
        status: str,
        progress_pct: int,
        message: str,
        *,
        company_name: str | None = None,
        result: dict[str, Any] | None = None,
        error: str | None = None,
    ) -> None:
        with self._lock:
            job.status = status
            job.progress_pct = progress_pct
            job.message = message
            job.updated_at = time.time()
            if company_name is not None:
                job.company_name = company_name
            if result is not None:
                job.result = result
            if error is not None:
                job.error = error

    def submit(
        self,
        stock_code: str,
        years: list[int] | None = None,
        *,
        run_async: bool = True,
    ) -> IngestJob:
        code = validate_stock_code(stock_code)
        max_year = datetime.now().year
        default_years = [max_year - 2, max_year - 1]
        target_years = sorted({y for y in (years or default_years) if 2015 <= y <= max_year})
        if not target_years:
            target_years = default_years

        with self._lock:
            for existing in self._jobs.values():
                if existing.stock_code == code and existing.status not in {"completed", "failed"}:
                    return existing

            job = IngestJob(
                job_id=f"ing-{uuid.uuid4().hex[:10]}",
                stock_code=code,
                years=target_years,
            )
            self._jobs[job.job_id] = job
            # Keep bounded recent history (max 50 jobs)
            if len(self._jobs) > 50:
                oldest = sorted(self._jobs.values(), key=lambda j: j.created_at)[0]
                self._jobs.pop(oldest.job_id, None)

        if run_async:
            t = threading.Thread(target=self._run_job, args=(job,), daemon=True)
            t.start()
        else:
            self._run_job(job)
        return job

    def get(self, job_id: str) -> IngestJob | None:
        with self._lock:
            return self._jobs.get(job_id)

    def list_recent(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock:
            items = sorted(self._jobs.values(), key=lambda j: j.created_at, reverse=True)
            return [j.to_dict() for j in items[:limit]]

    def _run_job(self, job: IngestJob) -> None:
        with self._writer_lock:
            try:
                self._set_state(job, "fetching_meta", 15, f"正在巨潮资讯网检索 {job.stock_code} 标的信息...")
                company = lookup_cninfo_company(job.stock_code)
                self._set_state(
                    job,
                    "fetching_metrics",
                    35,
                    f"正在拉取 {company['company_name']} 审计财务报表...",
                    company_name=company["company_name"],
                )
                min_metric_year = min(2022, min(job.years))
                max_metric_year = max(max(job.years), 2025)
                metric_years = list(range(min_metric_year, max_metric_year + 1))
                metrics = fetch_company_metrics_akshare(company, metric_years)
                inserted_rows = upsert_company_and_metrics(self.db_path, company, metrics)

                self._set_state(
                    job,
                    "downloading_pdfs",
                    60,
                    f"正在下载 {company['company_name']} {job.years} 年报摘要 PDF...",
                )
                pdfs = download_company_summary_pdfs(company, self.pdf_dir, job.years)
                _update_manifest(self.manifest_path, pdfs)

                register_dynamic_company(company["stock_code"], company["company_name"])
                self._set_state(
                    job,
                    "indexing_rag",
                    82,
                    f"正在解析 PDF 并重建 Chroma + BM25 混合索引...",
                )
                index_info = self.on_indexed(company) if self.on_indexed else {}

                self._set_state(
                    job,
                    "completed",
                    100,
                    f"已完成：{company['company_name']}（{inserted_rows} 个财年 / {len(pdfs)} 份年报）",
                    result={
                        "company": company,
                        "metrics_rows": inserted_rows,
                        "pdfs_downloaded": len(pdfs),
                        "index": index_info,
                    },
                )
            except Exception as exc:
                self._set_state(
                    job,
                    "failed",
                    100,
                    f"入库失败：{exc}",
                    error=str(exc),
                )
