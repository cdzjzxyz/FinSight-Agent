# -*- coding: utf-8 -*-
"""
Hot-Layer Live A-Share Market & Filing Tools (OpenBB / FinRobot Dual-Track Pattern).

Provides zero-pre-ingestion live coverage across all 6,000+ A-share stocks:
  1. Full A-share directory resolution (CNINFO szse_stock.json, cached locally + in-memory)
  2. Real-time quote snapshot (price, change%, PE-TTM, PB, total/float market cap, turnover)
  3. On-the-fly multi-year audited financials + deterministic quantitative metrics (CAGR, cash quality)
  4. Latest official CNINFO announcements with exact disclosure dates & PDF links
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import json
import re
import threading
import time
from pathlib import Path
from typing import Any

import requests

from app.config import BASE_DIR, Settings, get_settings
from app.ingest.service import (
    CNINFO_HEADERS,
    fetch_company_metrics_akshare,
    infer_exchange,
)

STOCK_CODE_TOKEN_RE = re.compile(r"(?<!\d)([036]\d{5})(?!\d)")
LIVE_MARKET_HINT_RE = re.compile(
    r"股价|现价|最新价|涨跌|市值|市盈率|市净率|估值|行情|实时|pe|pb|最新公告|近期公告|公告|多空|值不值得|能买吗",
    flags=re.IGNORECASE,
)


def parse_tencent_quote(raw_text: str, stock_code: str) -> dict[str, Any] | None:
    """Parse Tencent qt.gtimg.cn A-share quote payload into a clean structured dict."""
    m = re.search(r'"([^"]+)"', raw_text or "")
    if not m:
        return None
    parts = m.group(1).split("~")
    if len(parts) < 47:
        return None

    def _f(idx: int) -> float | None:
        try:
            v = parts[idx].strip()
            return round(float(v), 2) if v else None
        except (IndexError, ValueError):
            return None

    ts_raw = parts[30].strip() if len(parts) > 30 else ""
    ts_fmt = (
        f"{ts_raw[:4]}-{ts_raw[4:6]}-{ts_raw[6:8]} {ts_raw[8:10]}:{ts_raw[10:12]}:{ts_raw[12:14]}"
        if len(ts_raw) == 14 and ts_raw.isdigit()
        else ts_raw
    )
    return {
        "stock_code": stock_code,
        "company_name": parts[1].strip() or stock_code,
        "price": _f(3),
        "prev_close": _f(4),
        "open": _f(5),
        "high": _f(33),
        "low": _f(34),
        "change": _f(31),
        "change_pct": _f(32),
        "turnover_pct": _f(38),
        "pe_ttm": _f(39),
        "pb": _f(46),
        "float_mkt_cap_yi": _f(44),
        "total_mkt_cap_yi": _f(45),
        "updated_at": ts_fmt,
        "source": "Tencent Quote (Live A-Share)",
    }


def compute_deterministic_analytics(metrics: list[dict[str, Any]]) -> dict[str, Any]:
    """Deterministic Python financial math ('Models reason, software computes')."""
    if not metrics:
        return {}
    ordered = sorted(metrics, key=lambda r: int(r.get("fiscal_year", 0)))
    first, latest = ordered[0], ordered[-1]
    y0, y1 = int(first["fiscal_year"]), int(latest["fiscal_year"])
    n_years = max(1, y1 - y0)

    out: dict[str, Any] = {
        "year_span": f"{y0}–{y1}" if y0 != y1 else str(y1),
        "latest_year": y1,
        "latest_revenue_yi": latest.get("revenue_yi"),
        "latest_net_profit_yi": latest.get("net_profit_yi"),
        "latest_gross_margin_pct": latest.get("gross_margin_pct"),
        "latest_roe_pct": latest.get("roe_pct"),
        "latest_debt_ratio_pct": latest.get("debt_ratio_pct"),
        "latest_ocf_yi": latest.get("operating_cashflow_yi"),
        "latest_cash_to_profit": latest.get("cash_to_profit_ratio"),
    }
    if len(ordered) >= 2:
        r0, r1 = first.get("revenue_yi"), latest.get("revenue_yi")
        if r0 and r1 and r0 > 0 and r1 > 0:
            out["revenue_cagr_pct"] = round(((r1 / r0) ** (1.0 / n_years) - 1.0) * 100.0, 2)
        p0, p1 = first.get("net_profit_yi"), latest.get("net_profit_yi")
        if p0 is not None and p1 is not None:
            out["net_profit_delta_yi"] = round(p1 - p0, 2)
    return out


class LiveAShareMarketClient:
    """Thread-safe, TTL-cached live data facade for all 6,000+ A-share stocks."""

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()
        self._lock = threading.Lock()
        self._dir_cache_path = BASE_DIR / "data" / "a_share_directory_cache.json"
        self._dir_loaded_at: float = 0.0
        self._by_code: dict[str, dict[str, str]] = {}
        self._by_name: dict[str, dict[str, str]] = {}
        self._snapshot_cache: dict[str, tuple[float, dict[str, Any]]] = {}

    def _populate_directory(self, items: list[dict[str, str]]) -> None:
        by_code: dict[str, dict[str, str]] = {}
        by_name: dict[str, dict[str, str]] = {}
        for item in items:
            code = str(item.get("stock_code", "")).strip()
            name = str(item.get("company_name", "")).strip()
            if not code or not name:
                continue
            by_code[code] = item
            by_name[name] = item
            # Also index stripped ST/*ST/A/B suffix variants when >= 2 chars
            clean = re.sub(r"^\*?ST", "", name).strip()
            if len(clean) >= 2 and clean not in by_name:
                by_name[clean] = item
        self._by_code = by_code
        self._by_name = by_name

    def ensure_directory(self, allow_network: bool = True) -> dict[str, dict[str, str]]:
        now = time.time()
        with self._lock:
            if self._by_code and (now - self._dir_loaded_at) < 3600:
                return self._by_code

        # 1) Try local disk cache first for instant startup
        if self._dir_cache_path.exists():
            try:
                cached = json.loads(self._dir_cache_path.read_text(encoding="utf-8"))
                if isinstance(cached, list) and cached:
                    with self._lock:
                        self._populate_directory(cached)
                        self._dir_loaded_at = now
                    return self._by_code
            except Exception:
                pass

        if not allow_network:
            return self._by_code

        # 2) Fetch official CNINFO 6,000+ A-share stock registry
        try:
            resp = requests.get(
                "http://www.cninfo.com.cn/new/data/szse_stock.json",
                headers=CNINFO_HEADERS,
                timeout=10,
            )
            resp.raise_for_status()
            parsed: list[dict[str, str]] = []
            for raw in resp.json().get("stockList", []):
                code = str(raw.get("code") or "").strip()
                name = str(raw.get("zwjc") or "").strip()
                if len(code) != 6 or not code.isdigit() or not name:
                    continue
                exchange, column = infer_exchange(code)
                parsed.append(
                    {
                        "stock_code": code,
                        "company_name": name,
                        "org_id": str(raw.get("orgId") or ""),
                        "exchange": exchange,
                        "cninfo_column": column,
                    }
                )
            if parsed:
                try:
                    self._dir_cache_path.parent.mkdir(parents=True, exist_ok=True)
                    self._dir_cache_path.write_text(
                        json.dumps(parsed, ensure_ascii=False), encoding="utf-8"
                    )
                except OSError:
                    pass
                with self._lock:
                    self._populate_directory(parsed)
                    self._dir_loaded_at = now
        except Exception:
            pass
        return self._by_code

    def lookup_by_code(self, stock_code: str, allow_network: bool = True) -> dict[str, str] | None:
        self.ensure_directory(allow_network=allow_network)
        return self._by_code.get(stock_code.strip())

    def search_stocks(self, query: str, limit: int = 8, allow_network: bool = True) -> list[dict[str, str]]:
        """Instant prefix/substring search across all 6,000+ A-share stocks by code or Chinese name."""
        q = (query or "").strip()
        if not q:
            return []
        self.ensure_directory(allow_network=allow_network)
        q_lower = q.lower()
        scored: list[tuple[int, dict[str, str]]] = []
        for code, info in self._by_code.items():
            name = info.get("company_name", "")
            name_lower = name.lower()
            if code == q or name_lower == q_lower:
                rank = 0
            elif code.startswith(q) or name_lower.startswith(q_lower):
                rank = 1
            elif q in code or q_lower in name_lower:
                rank = 2
            else:
                continue
            scored.append((rank, {"stock_code": code, "company_name": name, "exchange": info.get("exchange", "")}))
        scored.sort(key=lambda x: (x[0], x[1]["stock_code"]))
        return [item for _, item in scored[: max(1, min(limit, 20))]]

    def fetch_batch_quotes(self, stock_codes: list[str], ttl_seconds: int = 60) -> dict[str, dict[str, Any]]:
        """Fetch live quotes for multiple A-share stocks in a single fast HTTP call."""
        clean_codes = [c.strip() for c in stock_codes if c and len(c.strip()) == 6 and c.strip().isdigit()]
        if not clean_codes:
            return {}
        now = time.time()
        results: dict[str, dict[str, Any]] = {}
        missing: list[str] = []
        with self._lock:
            for c in clean_codes:
                cached = self._snapshot_cache.get(f"quote:{c}")
                if cached and (now - cached[0]) < ttl_seconds:
                    results[c] = cached[1]
                else:
                    missing.append(c)

        if missing:
            sym_map: dict[str, str] = {}
            syms: list[str] = []
            for code in missing:
                prefix = "sh" if code.startswith(("60", "68", "90")) else ("sz" if code.startswith(("00", "30", "20")) else "bj")
                sym = f"{prefix}{code}"
                sym_map[sym] = code
                syms.append(sym)
            try:
                resp = requests.get(f"https://qt.gtimg.cn/q={','.join(syms)}", timeout=6)
                resp.raise_for_status()
                for line in resp.text.splitlines():
                    m_sym = re.match(r"\s*v_([a-z]{2}\d{6})=", line)
                    if not m_sym:
                        continue
                    code = sym_map.get(m_sym.group(1))
                    if not code:
                        continue
                    parsed = parse_tencent_quote(line, code)
                    if parsed:
                        results[code] = parsed
                        with self._lock:
                            self._snapshot_cache[f"quote:{code}"] = (now, parsed)
            except Exception:
                pass
        return results

    def resolve_stocks_in_query(
        self,
        query: str,
        exclude_names: set[str] | None = None,
        allow_network: bool = True,
    ) -> list[dict[str, str]]:
        """Identify any A-share stock codes or official stock names mentioned in a user query."""
        if not query or not query.strip():
            return []
        self.ensure_directory(allow_network=allow_network)
        excluded = exclude_names or set()
        found: list[dict[str, str]] = []
        seen_codes: set[str] = set()

        # 1) Explicit 6-digit stock codes
        for code in STOCK_CODE_TOKEN_RE.findall(query):
            info = self._by_code.get(code)
            if info and info["company_name"] not in excluded and code not in seen_codes:
                found.append(info)
                seen_codes.add(code)

        # 2) Official A-share company names (prefer longer names first to avoid substring collisions)
        if self._by_name:
            for name in sorted(self._by_name.keys(), key=len, reverse=True):
                if len(name) < 3 and name not in {"美的", "茅台", "平安", "海尔"}:
                    continue
                if name in excluded:
                    continue
                if name in query:
                    info = self._by_name[name]
                    if info["company_name"] in excluded or info["stock_code"] in seen_codes:
                        continue
                    found.append(info)
                    seen_codes.add(info["stock_code"])
                    if len(found) >= 4:
                        break
        return found

    def fetch_live_quote(self, stock_code: str) -> dict[str, Any] | None:
        prefix = "sh" if stock_code.startswith(("60", "68", "90")) else ("sz" if stock_code.startswith(("00", "30", "20")) else "bj")
        try:
            resp = requests.get(f"https://qt.gtimg.cn/q={prefix}{stock_code}", timeout=6)
            resp.raise_for_status()
            return parse_tencent_quote(resp.text, stock_code)
        except Exception:
            return None

    def fetch_live_announcements(
        self,
        stock_code: str,
        org_id: str,
        cninfo_column: str,
        limit: int = 6,
    ) -> list[dict[str, Any]]:
        try:
            resp = requests.post(
                "http://www.cninfo.com.cn/new/hisAnnouncement/query",
                data={
                    "pageNum": 1,
                    "pageSize": max(10, limit),
                    "column": cninfo_column,
                    "tabName": "fulltext",
                    "stock": f"{stock_code},{org_id}",
                    "isHLtitle": "false",
                },
                headers=CNINFO_HEADERS,
                timeout=10,
            )
            resp.raise_for_status()
            out: list[dict[str, Any]] = []
            for ann in (resp.json().get("announcements") or []):
                title = re.sub(r"<[^>]+>", "", str(ann.get("announcementTitle") or "")).strip()
                if not title or "英文" in title:
                    continue
                ts_ms = ann.get("announcementTime")
                pub_date = (
                    datetime.fromtimestamp(int(ts_ms) / 1000.0).strftime("%Y-%m-%d")
                    if ts_ms
                    else ""
                )
                adj = str(ann.get("adjunctUrl") or "").lstrip("/")
                out.append(
                    {
                        "title": title,
                        "publish_date": pub_date,
                        "pdf_url": f"https://static.cninfo.com.cn/{adj}" if adj else "",
                    }
                )
                if len(out) >= limit:
                    break
            return out
        except Exception:
            return []

    def fetch_live_financials(
        self, stock_code: str, company_name: str, limit_years: int = 4
    ) -> list[dict[str, Any]]:
        cur_year = datetime.now().year
        target_years = list(range(cur_year - 5, cur_year + 1))
        try:
            rows = fetch_company_metrics_akshare(
                {"stock_code": stock_code, "company_name": company_name},
                target_years,
            )
            rows.sort(key=lambda r: int(r.get("fiscal_year", 0)))
            return rows[-limit_years:] if len(rows) > limit_years else rows
        except Exception:
            return []

    def get_snapshot(
        self,
        stock_code: str,
        company_name: str | None = None,
        *,
        include_financials: bool = True,
        ttl_seconds: int = 300,
    ) -> dict[str, Any]:
        """Fetch live quote + multi-year audited financials + latest CNINFO announcements in parallel."""
        cache_key = f"{stock_code}:{int(include_financials)}"
        now = time.time()
        with self._lock:
            cached = self._snapshot_cache.get(cache_key)
            if cached and (now - cached[0]) < ttl_seconds:
                return cached[1]

        meta = self.lookup_by_code(stock_code) or {
            "stock_code": stock_code,
            "company_name": company_name or stock_code,
            "org_id": "",
            "exchange": infer_exchange(stock_code)[0],
            "cninfo_column": infer_exchange(stock_code)[1],
        }
        name = company_name or meta["company_name"]

        with ThreadPoolExecutor(max_workers=3) as pool:
            f_quote = pool.submit(self.fetch_live_quote, stock_code)
            f_ann = pool.submit(
                self.fetch_live_announcements,
                stock_code,
                meta.get("org_id", ""),
                meta.get("cninfo_column", infer_exchange(stock_code)[1]),
                6,
            )
            f_fin = (
                pool.submit(self.fetch_live_financials, stock_code, name, 4)
                if include_financials
                else None
            )
            quote = f_quote.result()
            announcements = f_ann.result()
            financials = f_fin.result() if f_fin is not None else []

        if quote and quote.get("company_name"):
            name = quote["company_name"]

        snapshot: dict[str, Any] = {
            "stock_code": stock_code,
            "company_name": name,
            "exchange": meta.get("exchange", infer_exchange(stock_code)[0]),
            "quote": quote,
            "financials": financials,
            "analytics": compute_deterministic_analytics(financials),
            "announcements": announcements,
            "fetched_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }
        with self._lock:
            self._snapshot_cache[cache_key] = (now, snapshot)
        return snapshot
