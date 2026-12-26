# -*- coding: utf-8 -*-
"""Offline unit & API tests for on-demand async A-share company ingestion."""

from pathlib import Path
import sqlite3

import pytest
from fastapi.testclient import TestClient

from app.api.main import app, get_ingest_manager
from app.ingest.service import (
    CompanyIngestManager,
    infer_exchange,
    upsert_company_and_metrics,
    validate_stock_code,
)
from app.sql.text_to_sql import COMPANY_ALIASES


def _init_temp_db(db_path: Path) -> None:
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        """
        CREATE TABLE companies (
            stock_code VARCHAR(16) PRIMARY KEY,
            company_name VARCHAR(64) NOT NULL,
            full_name VARCHAR(128) NOT NULL,
            exchange VARCHAR(16) NOT NULL,
            industry VARCHAR(64) NOT NULL,
            headquarters VARCHAR(64) NOT NULL
        );
        """
    )
    conn.execute(
        """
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
    )
    conn.commit()
    conn.close()


def test_validate_and_infer_exchange():
    assert validate_stock_code(" 601318 ") == "601318"
    assert infer_exchange("601318") == ("SSE", "sse")
    assert infer_exchange("000858") == ("SZSE", "szse")
    assert infer_exchange("300750") == ("SZSE", "szse")
    assert infer_exchange("830799") == ("BSE", "bj")
    with pytest.raises(ValueError):
        validate_stock_code("60131A")


def test_upsert_company_and_metrics_idempotent(tmp_path: Path):
    db_path = tmp_path / "test.db"
    _init_temp_db(db_path)
    company = {
        "stock_code": "000858",
        "company_name": "五粮液",
        "full_name": "宜宾五粮液股份有限公司",
        "exchange": "SZSE",
    }
    metrics = [
        {"stock_code": "000858", "company_name": "五粮液", "fiscal_year": 2024, "revenue_yi": 891.75},
        {"stock_code": "000858", "company_name": "五粮液", "fiscal_year": 2025, "revenue_yi": 920.10},
    ]
    assert upsert_company_and_metrics(db_path, company, metrics) == 2
    # Idempotent upsert update
    metrics[1]["revenue_yi"] = 925.00
    assert upsert_company_and_metrics(db_path, company, metrics) == 2

    conn = sqlite3.connect(str(db_path))
    cnt = conn.execute("SELECT COUNT(*) FROM financial_annual_metrics").fetchone()[0]
    rev_2025 = conn.execute(
        "SELECT revenue_yi FROM financial_annual_metrics WHERE stock_code='000858' AND fiscal_year=2025"
    ).fetchone()[0]
    conn.close()
    assert cnt == 2
    assert rev_2025 == 925.00


def test_async_manager_lifecycle_mocked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import app.ingest.service as svc

    db_path = tmp_path / "test.db"
    _init_temp_db(db_path)
    monkeypatch.setattr(
        svc,
        "lookup_cninfo_company",
        lambda code: {
            "stock_code": code,
            "org_id": "gshk000",
            "company_name": "五粮液",
            "full_name": "五粮液",
            "exchange": "SZSE",
            "cninfo_column": "szse",
        },
    )
    monkeypatch.setattr(
        svc,
        "fetch_company_metrics_akshare",
        lambda company, years: [
            {"stock_code": company["stock_code"], "company_name": company["company_name"], "fiscal_year": 2025, "revenue_yi": 920.0}
        ],
    )
    monkeypatch.setattr(svc, "download_company_summary_pdfs", lambda company, pdf_dir, years: [])

    mgr = CompanyIngestManager(
        db_path=db_path,
        pdf_dir=tmp_path / "pdfs",
        manifest_path=tmp_path / "manifest.json",
        on_indexed=lambda c: {"reindexed": True, "company": c["company_name"]},
    )
    job = mgr.submit("000858", years=[2025], run_async=False)
    assert job.status == "completed"
    assert job.progress_pct == 100
    assert job.result["metrics_rows"] == 1
    assert COMPANY_ALIASES.get("000858") == "五粮液"


def test_ingest_api_validation_and_404():
    client = TestClient(app)
    r_bad = client.post("/api/companies/ingest", json={"stock_code": "12345"})
    assert r_bad.status_code == 422
    r_404 = client.get("/api/companies/ingest/ing-nonexistent")
    assert r_404.status_code == 404
    r_list = client.get("/api/companies/ingest")
    assert r_list.status_code == 200
    assert "jobs" in r_list.json()


def test_public_demo_mode_blocks_writes(monkeypatch: pytest.MonkeyPatch):
    from app.config import get_settings

    settings = get_settings()
    monkeypatch.setattr(settings, "public_demo_mode", True)
    client = TestClient(app)
    assert client.post("/api/companies/ingest", json={"stock_code": "601318"}).status_code == 403
    assert (
        client.post("/api/settings/llm", json={"api_key": "sk-test", "base_url": "https://api.deepseek.com", "model": "deepseek-chat"}).status_code
        == 403
    )
