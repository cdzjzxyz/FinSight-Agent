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


def classify_announcement(title: str) -> str:
    """Categorize A-share announcements so core disclosures surface ahead of H-share spam."""
    t = (title or "").strip()
    if any(k in t for k in ("H股", "海外监管", "翌日披露", "月报表", "股份发行人")):
        return "H股/海外"
    if any(k in t for k in ("年度报告", "半年度报告", "季度报告", "年报", "中报", "季报", "摘要")):
        return "定期报告"
    if any(k in t for k in ("分红", "派息", "利润分配", "回购", "权益分派", "增持", "减持")):
        return "分红回购"
    if any(k in t for k in ("业绩预告", "业绩快报", "盈利预", "业绩说明会")):
        return "业绩预告"
    return "治理/其他"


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
        limit: int = 12,
    ) -> list[dict[str, Any]]:
        try:
            resp = requests.post(
                "http://www.cninfo.com.cn/new/hisAnnouncement/query",
                data={
                    "pageNum": 1,
                    "pageSize": 30,
                    "column": cninfo_column,
                    "tabName": "fulltext",
                    "stock": f"{stock_code},{org_id}",
                    "isHLtitle": "false",
                },
                headers=CNINFO_HEADERS,
                timeout=10,
            )
            resp.raise_for_status()
            primary: list[dict[str, Any]] = []
            secondary: list[dict[str, Any]] = []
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
                cat = classify_announcement(title)
                item = {
                    "title": title,
                    "publish_date": pub_date,
                    "category": cat,
                    "pdf_url": f"https://static.cninfo.com.cn/{adj}" if adj else "",
                }
                if cat == "H股/海外":
                    secondary.append(item)
                else:
                    primary.append(item)
            merged = primary + secondary
            return merged[:limit]
        except Exception:
            return []

    def fetch_market_overview(self, ttl_seconds: int = 60) -> dict[str, Any]:
        """Fetch live A-share major indices, market breadth, and industry sector heat."""
        now = time.time()
        with self._lock:
            cached = self._snapshot_cache.get("market:overview")
            if cached and (now - cached[0]) < ttl_seconds:
                return cached[1]

        index_defs = [
            ("sh000001", "000001", "上证指数"),
            ("sz399001", "399001", "深证成指"),
            ("sz399006", "399006", "创业板指"),
            ("sh000300", "000300", "沪深300"),
            ("sh000688", "000688", "科创50"),
            ("bj899050", "899050", "北证50"),
        ]

        def _fetch_indices() -> list[dict[str, Any]]:
            syms = ",".join(s for s, _, _ in index_defs)
            out: list[dict[str, Any]] = []
            try:
                resp = requests.get(f"https://qt.gtimg.cn/q={syms}", timeout=6)
                resp.raise_for_status()
                raw_map: dict[str, str] = {}
                for line in resp.text.splitlines():
                    m_sym = re.match(r"\s*v_([a-z]{2}\d{6})=", line)
                    if m_sym:
                        raw_map[m_sym.group(1)] = line
                for sym, code, label in index_defs:
                    line = raw_map.get(sym, "")
                    m = re.search(r'"([^"]+)"', line)
                    if not m:
                        continue
                    parts = m.group(1).split("~")
                    if len(parts) < 40:
                        continue

                    def _pf(idx: int) -> float | None:
                        try:
                            v = parts[idx].strip()
                            return round(float(v), 2) if v else None
                        except (IndexError, ValueError):
                            return None

                    amt_wan = _pf(37)
                    out.append({
                        "symbol": sym,
                        "code": code,
                        "name": label,
                        "price": _pf(3),
                        "prev_close": _pf(4),
                        "change": _pf(31),
                        "change_pct": _pf(32),
                        "amount_yi": round(amt_wan / 10000.0, 2) if amt_wan else None,
                        "amplitude_pct": _pf(43),
                        "updated_at": parts[30].strip() if len(parts) > 30 else "",
                    })
            except Exception:
                pass
            return out

        def _fetch_breadth(indices: list[dict[str, Any]]) -> dict[str, Any]:
            for use_direct in (True, False):
                try:
                    sess = requests.Session()
                    if use_direct:
                        sess.trust_env = False
                    resp = sess.get(
                        "https://push2.eastmoney.com/api/qt/ulist.np/get"
                        "?fltt=2&secids=1.000001,0.399001"
                        "&fields=f12,f14,f2,f3,f6,f104,f105,f106",
                        headers={"User-Agent": "Mozilla/5.0", "Referer": "https://quote.eastmoney.com/"},
                        timeout=6,
                    )
                    resp.raise_for_status()
                    diffs = resp.json().get("data", {}).get("diff") or []
                    up = sum(int(d.get("f104") or 0) for d in diffs)
                    down = sum(int(d.get("f105") or 0) for d in diffs)
                    flat = sum(int(d.get("f106") or 0) for d in diffs)
                    amt_yi = round(sum(float(d.get("f6") or 0) for d in diffs) / 1e8, 2)
                    if up or down or amt_yi:
                        return {
                            "advance": up,
                            "decline": down,
                            "flat": flat,
                            "total_amount_yi": amt_yi,
                        }
                except Exception:
                    continue
            # Fallback: sum SH + SZ index turnover from Tencent indices so total_amount_yi is never empty
            fallback_amt = round(
                sum(float(ix.get("amount_yi") or 0) for ix in indices if ix.get("symbol") in ("sh000001", "sz399001")),
                2,
            )
            return {"advance": 0, "decline": 0, "flat": 0, "total_amount_yi": fallback_amt}

        def _fetch_all_sectors_sina() -> list[dict[str, Any]]:
            try:
                resp = requests.get(
                    "https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/"
                    "MoneyFlow.ssl_bkzj_bk?page=1&num=60&sort=avg_changeratio&asc=0&fenlei=0",
                    headers={"User-Agent": "Mozilla/5.0", "Referer": "https://finance.sina.com.cn/"},
                    timeout=6,
                )
                resp.raise_for_status()
                rows = resp.json()
                items: list[dict[str, Any]] = []
                if isinstance(rows, list):
                    for d in rows:
                        sym = str(d.get("ts_symbol") or "").strip()
                        leader_code = sym[2:] if len(sym) == 8 and sym[:2].isalpha() else sym
                        chg_ratio = float(d.get("avg_changeratio") or 0) * 100.0
                        net_amt = float(d.get("netamount") or 0) / 1e8
                        items.append({
                            "code": str(d.get("category") or ""),
                            "name": str(d.get("name") or ""),
                            "change_pct": round(chg_ratio, 2),
                            "net_inflow_yi": round(net_amt, 2),
                            "leader_name": str(d.get("ts_name") or ""),
                            "leader_code": leader_code,
                        })
                return items
            except Exception:
                return []

        def _fetch_sectors_em(fid: str, po: int, pz: int = 12) -> list[dict[str, Any]]:
            try:
                resp = requests.get(
                    "https://push2.eastmoney.com/api/qt/clist/get"
                    f"?pn=1&pz={pz}&po={po}&np=1&ut=bd1d9ddb04089700cf9c27f6f7426281"
                    f"&fltt=2&invt=2&fid={fid}&fs=m:90+t:2+f:!50"
                    "&fields=f12,f14,f2,f3,f62,f128,f140",
                    timeout=6,
                )
                resp.raise_for_status()
                diffs = resp.json().get("data", {}).get("diff") or []
                items: list[dict[str, Any]] = []
                for d in diffs:
                    inflow = d.get("f62")
                    items.append({
                        "code": str(d.get("f12") or ""),
                        "name": str(d.get("f14") or ""),
                        "change_pct": round(float(d.get("f3") or 0), 2),
                        "net_inflow_yi": round(float(inflow) / 1e8, 2) if inflow is not None else None,
                        "leader_name": str(d.get("f128") or ""),
                        "leader_code": str(d.get("f140") or ""),
                    })
                return items
            except Exception:
                return []

        with ThreadPoolExecutor(max_workers=2) as pool:
            f_idx = pool.submit(_fetch_indices)
            f_sina_sec = pool.submit(_fetch_all_sectors_sina)
            indices = f_idx.result()
            sina_sectors = f_sina_sec.result()

        if sina_sectors:
            sectors_top = sorted(sina_sectors, key=lambda x: x["change_pct"], reverse=True)[:12]
            sectors_bottom = sorted(sina_sectors, key=lambda x: x["change_pct"])[:12]
            sectors_inflow = sorted(sina_sectors, key=lambda x: x["net_inflow_yi"] or 0, reverse=True)[:12]
            sec_source = "Tencent Quote & Sina MoneyFlow"
        else:
            with ThreadPoolExecutor(max_workers=3) as pool:
                f_top = pool.submit(_fetch_sectors_em, "f3", 1, 12)
                f_bot = pool.submit(_fetch_sectors_em, "f3", 0, 12)
                f_flow = pool.submit(_fetch_sectors_em, "f62", 1, 12)
                sectors_top = f_top.result()
                sectors_bottom = f_bot.result()
                sectors_inflow = f_flow.result()
            sec_source = "Tencent Quote & Eastmoney Live"

        breadth = _fetch_breadth(indices)
        payload: dict[str, Any] = {
            "indices": indices,
            "breadth": breadth,
            "sectors_top": sectors_top,
            "sectors_bottom": sectors_bottom,
            "sectors_inflow": sectors_inflow,
            "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "source": sec_source,
        }

        with self._lock:
            self._snapshot_cache["market:overview"] = (now, payload)
        return payload

    def fetch_leaderboard(
        self, sort: str = "amount", limit: int = 20, ttl_seconds: int = 45
    ) -> list[dict[str, Any]]:
        """Fetch live full-market A-share leaderboard from Sina Finance."""
        sort_map = {
            "amount": ("amount", 0),
            "gainers": ("changepercent", 0),
            "losers": ("changepercent", 1),
            "turnover": ("turnoverratio", 0),
        }
        sina_sort, asc = sort_map.get(sort, ("amount", 0))
        safe_limit = max(5, min(limit, 40))
        cache_key = f"market:lb:{sort}:{safe_limit}"
        now = time.time()
        with self._lock:
            cached = self._snapshot_cache.get(cache_key)
            if cached and (now - cached[0]) < ttl_seconds:
                return cached[1]

        out: list[dict[str, Any]] = []
        try:
            resp = requests.get(
                "https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/"
                f"Market_Center.getHQNodeData?page=1&num={safe_limit}&sort={sina_sort}&asc={asc}&node=hs_a",
                timeout=8,
            )
            resp.raise_for_status()
            rows = resp.json()
            if isinstance(rows, list):
                for r in rows:
                    code = str(r.get("code") or "").strip()
                    if not code:
                        continue
                    amt = float(r.get("amount") or 0)
                    mkt_cap = float(r.get("mktcap") or 0)
                    out.append({
                        "stock_code": code,
                        "company_name": str(r.get("name") or code).strip(),
                        "price": round(float(r.get("trade") or 0), 2),
                        "change": round(float(r.get("pricechange") or 0), 2),
                        "change_pct": round(float(r.get("changepercent") or 0), 2),
                        "amount_yi": round(amt / 1e8, 2),
                        "turnover_pct": round(float(r.get("turnoverratio") or 0), 2),
                        "pe_ttm": round(float(r.get("per") or 0), 2) if r.get("per") is not None else None,
                        "pb": round(float(r.get("pb") or 0), 2) if r.get("pb") is not None else None,
                        "total_mkt_cap_yi": round(mkt_cap / 1e4, 2) if mkt_cap else None,
                    })
        except Exception:
            pass

        if out:
            with self._lock:
                self._snapshot_cache[cache_key] = (now, out)
        return out

    def fetch_kline(self, stock_code: str, days: int = 120, ttl_seconds: int = 180) -> dict[str, Any]:
        """Fetch forward-adjusted daily K-line OHLCV + computed MA5/MA10/MA20/MA60."""
        clean = stock_code.strip()
        safe_days = max(30, min(days, 250))
        cache_key = f"kline:{clean}:{safe_days}"
        now = time.time()
        with self._lock:
            cached = self._snapshot_cache.get(cache_key)
            if cached and (now - cached[0]) < ttl_seconds:
                return cached[1]

        prefix = "sh" if clean.startswith(("60", "68", "90")) else ("sz" if clean.startswith(("00", "30", "20")) else "bj")
        sym = f"{prefix}{clean}"
        bars: list[dict[str, Any]] = []
        try:
            resp = requests.get(
                f"https://proxy.finance.qq.com/ifzqgtimg/appstock/app/fqkline/get?param={sym},day,,,{safe_days},qfq",
                timeout=8,
            )
            resp.raise_for_status()
            stock_data = (resp.json().get("data") or {}).get(sym) or {}
            raw_days = stock_data.get("qfqday") or stock_data.get("day") or []
            for row in raw_days:
                if not isinstance(row, list) or len(row) < 6:
                    continue
                bars.append({
                    "date": str(row[0]),
                    "open": round(float(row[1]), 2),
                    "close": round(float(row[2]), 2),
                    "high": round(float(row[3]), 2),
                    "low": round(float(row[4]), 2),
                    "volume": round(float(row[5]), 0),
                })
        except Exception:
            pass

        closes = [b["close"] for b in bars]

        def _ma(period: int) -> list[float | None]:
            out: list[float | None] = []
            for i in range(len(closes)):
                if i + 1 < period:
                    out.append(None)
                else:
                    out.append(round(sum(closes[i + 1 - period : i + 1]) / period, 2))
            return out

        payload = {
            "stock_code": clean,
            "symbol": sym,
            "adjust": "qfq",
            "bars": bars,
            "ma5": _ma(5),
            "ma10": _ma(10),
            "ma20": _ma(20),
            "ma60": _ma(60),
        }
        if bars:
            with self._lock:
                self._snapshot_cache[cache_key] = (now, payload)
        return payload

    def fetch_global_announcements(
        self,
        keyword: str = "",
        category: str = "",
        page_size: int = 25,
        ttl_seconds: int = 90,
    ) -> list[dict[str, Any]]:
        """Fetch real-time market-wide A-share official announcements from Eastmoney."""
        kw = (keyword or "").strip()
        cat_filter = (category or "").strip()
        cache_key = f"market:anns:{kw}:{cat_filter}:{page_size}"
        now = time.time()
        with self._lock:
            cached = self._snapshot_cache.get(cache_key)
            if cached and (now - cached[0]) < ttl_seconds:
                return cached[1]

        out: list[dict[str, Any]] = []
        try:
            url = (
                "https://np-anotice-stock.eastmoney.com/api/security/ann"
                f"?page_size=40&page_index=1&ann_type=A&client_source=web"
            )
            resp = requests.get(url, timeout=8)
            resp.raise_for_status()
            rows = (resp.json().get("data") or {}).get("list") or []
            for r in rows:
                title = str(r.get("title_ch") or r.get("title") or "").strip()
                if not title:
                    continue
                codes = r.get("codes") or []
                first_code = codes[0] if codes else {}
                stock_code = str(first_code.get("stock_code") or "").strip()
                short_name = str(first_code.get("short_name") or "").strip()
                pub_raw = str(r.get("notice_date") or "").strip()
                pub_date = pub_raw[:10] if pub_raw else ""
                art_code = str(r.get("art_code") or "").strip()
                cat = classify_announcement(title)
                if kw and kw.lower() not in title.lower() and kw not in stock_code and kw.lower() not in short_name.lower():
                    continue
                if cat_filter and cat != cat_filter:
                    continue
                out.append({
                    "art_code": art_code,
                    "stock_code": stock_code,
                    "company_name": short_name,
                    "title": title,
                    "publish_date": pub_date,
                    "category": cat,
                    "pdf_url": f"https://data.eastmoney.com/notices/detail/{stock_code}/{art_code}.html" if (stock_code and art_code) else "",
                })
                if len(out) >= page_size:
                    break
        except Exception:
            pass

        if out:
            with self._lock:
                self._snapshot_cache[cache_key] = (now, out)
        return out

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
                12,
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
