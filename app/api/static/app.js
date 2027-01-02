/* FinSight PRO · Obsidian Minimal Multi-Workspace Terminal Controller (Zero-Hardcode) */

const STORAGE_THREADS = "finsight_threads_v1";
const STORAGE_WATCHLIST = "finsight_watchlist_v1";

const state = {
  sessionId: "web-" + Math.random().toString(36).slice(2, 10),
  activeThreadId: null,
  threads: [],
  mode: "dual_engine",
  companies: [],
  metrics: [],
  quotes: {},
  health: null,
  marketOverview: null,
  sectorMode: "top",
  leaderboardSort: "amount",
  leaderboardRows: [],
  activeStockCode: "",
  activeStockSnap: null,
  activeStockKlineDays: 120,
  activeStockAnnCat: "core",
  pdfs: [],
  currentPdf: null,
  currentPdfPage: 1,
  sqlSchema: null,
  evalSummary: null,
  evalDataset: [],
  evalBadCaseRound: "",
  sortKey: "revenue_yi",
  sortAsc: false,
  pagers: {
    fin: { page: 1, size: 10 },
    lb: { page: 1, size: 10 },
    pdf: { page: 1, size: 10 },
    eval: { page: 1, size: 10 },
  },
  lastRun: { traces: [], sql: null, citations: [] },
  watchlist: [],
};

const charts = {
  sector: null,
  analytics: null,
  kline: null,
  stockFin: null,
  eval: null,
};

let _resizeObserver = null;
let _resizeRaf = null;
let _searchDebounce = null;
let _searchItems = [];
let _searchActiveIdx = -1;
let _ingestPollTimer = null;

const PALETTE = ["#f87171", "#34d399", "#60a5fa", "#c084fc", "#fbbf24", "#22d3ee", "#f472b6", "#a3e635", "#fb923c", "#818cf8"];
function getCompanyColor(name, idx = 0) {
  let hash = idx;
  for (const ch of String(name || "")) hash = (hash * 31 + ch.charCodeAt(0)) % PALETTE.length;
  return PALETTE[Math.abs(hash) % PALETTE.length];
}

const VIEW_TITLES = {
  research: "智能投研",
  analytics: "市场总览",
  stock: "个股终端",
  pdflab: "年报与 SQL",
  evallab: "评测实验室",
};

const SVG = {
  doc: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><polyline points="14 2 14 8 20 8"/></svg>`,
  db: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><ellipse cx="12" cy="5" rx="9" ry="3"/><path d="M21 12c0 1.66-4 3-9 3s-9-1.34-9-3"/><path d="M3 5v14c0 1.66 4 3 9 3s9-1.34 9-3V5"/></svg>`,
  shield: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/><line x1="12" y1="8" x2="12" y2="12"/><line x1="12" y1="16" x2="12.01" y2="16"/></svg>`,
  check: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M22 11.08V12a10 10 0 1 1-5.93-9.14"/><polyline points="22 4 12 14.01 9 11.01"/></svg>`,
  chevron: `<svg class="trace-chevron" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="6 9 12 15 18 9"/></svg>`,
};

// ==================== UTILITIES ====================

function escHtml(s) {
  return String(s ?? "").replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
}

function safeJsonParse(raw, fallback) {
  try { return JSON.parse(raw); } catch (_) { return fallback; }
}

function _fmtNum(v, digits = 2, suffix = "") {
  if (v === null || v === undefined || v === "" || Number.isNaN(Number(v))) return "—";
  return `${Number(v).toFixed(digits)}${suffix}`;
}

function _cnChgClass(v) {
  const n = Number(v);
  if (Number.isNaN(n) || n === 0) return "";
  return n > 0 ? "cn-up" : "cn-down";
}

// ==================== SHARED TABLE PAGINATION ====================

function resetPager(key) {
  if (state.pagers[key]) state.pagers[key].page = 1;
}

function paginateRows(key, rows) {
  const p = state.pagers[key] || { page: 1, size: 10 };
  const total = rows.length;
  const totalPages = Math.max(1, Math.ceil(total / p.size));
  if (p.page > totalPages) p.page = totalPages;
  if (p.page < 1) p.page = 1;
  const start = (p.page - 1) * p.size;
  return {
    slice: rows.slice(start, start + p.size),
    page: p.page,
    size: p.size,
    total,
    totalPages,
    startIdx: total ? start + 1 : 0,
    endIdx: Math.min(total, start + p.size),
  };
}

function _rerenderPagerTable(key) {
  if (key === "fin") renderFinancialTable();
  else if (key === "lb") renderLeaderboardTable();
  else if (key === "pdf") renderPdfInventoryTable();
  else if (key === "eval") renderEvalDatasetTable();
}

function goToPage(key, page) {
  const p = state.pagers[key];
  if (!p) return;
  p.page = Math.max(1, Number(page) || 1);
  _rerenderPagerTable(key);
}

function setPageSize(key, size) {
  const p = state.pagers[key];
  if (!p) return;
  p.size = Math.max(1, Number(size) || 10);
  p.page = 1;
  _rerenderPagerTable(key);
}

function renderPager(key, elId, pg, sizeOptions = [10, 20, 50]) {
  const el = document.getElementById(elId);
  if (!el) return;
  if (!pg.total) {
    el.style.display = "none";
    el.innerHTML = "";
    return;
  }
  el.style.display = "flex";
  const pageNums = [];
  for (let i = 1; i <= pg.totalPages; i++) {
    if (i === 1 || i === pg.totalPages || Math.abs(i - pg.page) <= 1) pageNums.push(i);
    else if (pageNums[pageNums.length - 1] !== "...") pageNums.push("...");
  }
  const numBtns = pageNums.map(n =>
    n === "..."
      ? `<span class="pager-ellipsis">…</span>`
      : `<button type="button" class="pager-btn ${n === pg.page ? "active" : ""}" onclick="goToPage('${key}', ${n})">${n}</button>`
  ).join("");
  const sizeOpts = sizeOptions.map(s => `<option value="${s}" ${s === pg.size ? "selected" : ""}>${s} 条/页</option>`).join("");
  el.innerHTML = `
    <div class="pager-left">
      <span class="pager-info">显示 ${pg.startIdx}–${pg.endIdx} / 共 ${pg.total} 条</span>
      <select class="select-dark pager-size" aria-label="每页条数" onchange="setPageSize('${key}', this.value)">${sizeOpts}</select>
    </div>
    <div class="pager-right">
      <div class="pager-btns">
        <button type="button" class="pager-btn" ${pg.page <= 1 ? "disabled" : ""} onclick="goToPage('${key}', ${pg.page - 1})">上一页</button>
        ${numBtns}
        <button type="button" class="pager-btn" ${pg.page >= pg.totalPages ? "disabled" : ""} onclick="goToPage('${key}', ${pg.page + 1})">下一页</button>
      </div>
    </div>`;
}

function ensureChart(key, elId) {
  const el = document.getElementById(elId);
  if (!el || typeof echarts === "undefined") return null;
  if (!charts[key] || charts[key].getDom() !== el) {
    if (charts[key]) charts[key].dispose();
    charts[key] = echarts.init(el, null, { renderer: "canvas" });
  }
  if (!_resizeObserver && typeof ResizeObserver !== "undefined") {
    _resizeObserver = new ResizeObserver(() => {
      if (_resizeRaf !== null) cancelAnimationFrame(_resizeRaf);
      _resizeRaf = requestAnimationFrame(() => {
        _resizeRaf = null;
        Object.values(charts).forEach(c => { if (c && !c.isDisposed()) c.resize(); });
      });
    });
  }
  if (_resizeObserver) _resizeObserver.observe(el);
  return charts[key];
}

// ==================== WATCHLIST & THREAD PERSISTENCE ====================

function loadLocalPrefs() {
  state.threads = safeJsonParse(localStorage.getItem(STORAGE_THREADS) || "[]", []);
  if (!Array.isArray(state.threads)) state.threads = [];
  state.watchlist = safeJsonParse(localStorage.getItem(STORAGE_WATCHLIST) || "[]", []);
  if (!Array.isArray(state.watchlist)) state.watchlist = [];
  renderThreadHistory();
}

function saveThreads() {
  try { localStorage.setItem(STORAGE_THREADS, JSON.stringify(state.threads.slice(0, 30))); } catch (_) {}
}

function saveWatchlist() {
  try { localStorage.setItem(STORAGE_WATCHLIST, JSON.stringify(state.watchlist)); } catch (_) {}
}

function renderThreadHistory() {
  const box = document.getElementById("threadHistoryList");
  if (!box) return;
  if (!state.threads.length) {
    box.innerHTML = `<div class="hist-empty">暂无历史对话</div>`;
    return;
  }
  box.innerHTML = state.threads.map(t => `
    <div class="hist-item ${t.id === state.activeThreadId ? "active" : ""}" onclick="openSavedThread('${escHtml(t.id)}')">
      <span class="hist-title" title="${escHtml(t.title)}">${escHtml(t.title)}</span>
      <button type="button" class="hist-del" onclick="deleteSavedThread(event,'${escHtml(t.id)}')" aria-label="删除会话">✕</button>
    </div>`).join("");
}

function openSavedThread(threadId) {
  const t = state.threads.find(x => x.id === threadId);
  if (!t) return;
  state.activeThreadId = t.id;
  state.sessionId = t.sessionId || ("web-" + t.id);
  switchView("research");
  document.getElementById("heroStage").style.display = "none";
  const container = document.getElementById("threadContainer");
  container.style.display = "flex";
  container.innerHTML = "";
  (t.turns || []).forEach(turn => renderStaticTurn(container, turn));
  renderThreadHistory();
  const scroll = document.getElementById("threadScroll");
  if (scroll) scroll.scrollTop = scroll.scrollHeight;
}

function deleteSavedThread(evt, threadId) {
  evt.stopPropagation();
  state.threads = state.threads.filter(x => x.id !== threadId);
  saveThreads();
  if (state.activeThreadId === threadId) resetThread();
  else renderThreadHistory();
}

function clearAllThreads() {
  state.threads = [];
  saveThreads();
  resetThread();
}

function upsertThreadTurn(turnData) {
  let t = state.threads.find(x => x.id === state.activeThreadId);
  if (!t) {
    const id = "t-" + Date.now();
    t = {
      id,
      sessionId: state.sessionId,
      title: turnData.question.slice(0, 26),
      updatedAt: new Date().toISOString(),
      turns: [],
    };
    state.activeThreadId = id;
    state.threads.unshift(t);
  }
  t.turns.push(turnData);
  t.updatedAt = new Date().toISOString();
  state.threads = [t, ...state.threads.filter(x => x.id !== t.id)].slice(0, 30);
  saveThreads();
  renderThreadHistory();
}

// ==================== NAVIGATION & OVERLAYS ====================

function switchView(view) {
  document.querySelectorAll(".view-pane").forEach(el => el.classList.remove("active"));
  const pane = document.getElementById(`view-${view}`);
  if (pane) pane.classList.add("active");
  document.querySelectorAll(".nav-btn").forEach(b => b.classList.toggle("active", b.dataset.view === view));
  document.getElementById("topPageTitle").textContent = VIEW_TITLES[view] || "FinSight";

  if (view === "analytics") {
    if (!state.metrics.length) loadAnalyticsData();
    else {
      hydrateAnalyticsControls();
      renderAnalyticsCharts();
      renderFinancialTable();
    }
    if (!state.marketOverview) refreshMarketOverview(false);
    if (!state.leaderboardRows.length) loadLeaderboard(state.leaderboardSort);
    requestAnimationFrame(() => Object.values(charts).forEach(c => c && !c.isDisposed() && c.resize()));
  } else if (view === "stock") {
    const fallback = state.activeStockCode || (state.watchlist[0]?.stock_code) || (state.companies[0]?.stock_code) || "600519";
    if (!state.activeStockSnap || state.activeStockCode !== fallback) {
      openStockTerminal(fallback);
    } else {
      requestAnimationFrame(() => Object.values(charts).forEach(c => c && !c.isDisposed() && c.resize()));
    }
  } else if (view === "pdflab") {
    if (!state.pdfs.length) loadPdfList();
    if (!state.sqlSchema) loadSqlSchema();
  } else if (view === "evallab") {
    if (!state.evalSummary) loadEvalData();
    else requestAnimationFrame(() => charts.eval && !charts.eval.isDisposed() && charts.eval.resize());
  }
}

function toggleSidebar() {
  document.querySelector(".app-shell").classList.toggle("sidebar-collapsed");
  setTimeout(() => Object.values(charts).forEach(c => c && !c.isDisposed() && c.resize()), 200);
}

function toggleStatusPopover(evt) {
  evt.stopPropagation();
  document.getElementById("statusPopover").classList.toggle("open");
}

document.addEventListener("click", (evt) => {
  const pop = document.getElementById("statusPopover");
  if (pop) pop.classList.remove("open");
  const drop = document.getElementById("stockSearchDrop");
  const box = evt.target && evt.target.closest ? evt.target.closest(".topbar-search") : null;
  if (drop && !box) drop.classList.remove("open");
});

document.addEventListener("keydown", (evt) => {
  if ((evt.ctrlKey || evt.metaKey) && evt.key.toLowerCase() === "k") {
    evt.preventDefault();
    const inp = document.getElementById("globalStockSearch");
    if (inp) inp.focus();
  } else if (evt.key === "Escape") {
    closeOverlays();
  }
});

function closeOverlays() {
  ["backdrop", "pdfDrawer", "memoryDrawer", "llmModal", "stockDrawer", "ingestModal"].forEach(id => {
    const el = document.getElementById(id);
    if (el) el.classList.remove("open");
  });
}

// ==================== GLOBAL 6,000+ A-SHARE SEARCH ====================

function onStockSearchInput(raw) {
  const q = String(raw || "").trim();
  const drop = document.getElementById("stockSearchDrop");
  if (!drop) return;
  _searchActiveIdx = -1;
  if (!q) {
    _searchItems = [];
    drop.classList.remove("open");
    drop.innerHTML = "";
    return;
  }
  if (_searchDebounce) clearTimeout(_searchDebounce);
  _searchDebounce = setTimeout(async () => {
    try {
      const r = await fetch(`/api/market/search?q=${encodeURIComponent(q)}&limit=8`);
      const d = await r.json();
      _searchItems = d.items || [];
      renderSearchDropdown();
      drop.classList.add("open");
    } catch (_) {}
  }, 140);
}

function renderSearchDropdown() {
  const drop = document.getElementById("stockSearchDrop");
  if (!drop) return;
  if (!_searchItems.length) {
    drop.innerHTML = `<div class="search-empty">未找到匹配的 A 股标的</div>`;
    return;
  }
  const localSet = new Set((state.companies || []).map(c => c.stock_code));
  drop.innerHTML = _searchItems.map((item, idx) => `
    <button type="button" class="search-item ${idx === _searchActiveIdx ? "active" : ""}" style="${idx === _searchActiveIdx ? "background:var(--bg-elevated);" : ""}" onclick="selectSearchStock('${escHtml(item.stock_code)}','${escHtml(item.company_name)}')">
      <span class="search-item-main">
        <code class="mono">${escHtml(item.stock_code)}</code>
        <strong>${escHtml(item.company_name)}</strong>
      </span>
      <span class="search-item-meta">${localSet.has(item.stock_code) ? "已入库 · " : ""}${escHtml(item.exchange || "A股")}</span>
    </button>`).join("");
}

function onStockSearchKeydown(evt) {
  if (!_searchItems.length) {
    if (evt.key === "Escape") {
      const drop = document.getElementById("stockSearchDrop");
      if (drop) drop.classList.remove("open");
    }
    return;
  }
  if (evt.key === "ArrowDown") {
    evt.preventDefault();
    _searchActiveIdx = (_searchActiveIdx + 1) % _searchItems.length;
    renderSearchDropdown();
  } else if (evt.key === "ArrowUp") {
    evt.preventDefault();
    _searchActiveIdx = (_searchActiveIdx - 1 + _searchItems.length) % _searchItems.length;
    renderSearchDropdown();
  } else if (evt.key === "Enter") {
    evt.preventDefault();
    const target = _searchItems[Math.max(0, _searchActiveIdx)];
    selectSearchStock(target.stock_code, target.company_name);
  }
}

function selectSearchStock(code, name) {
  const drop = document.getElementById("stockSearchDrop");
  if (drop) drop.classList.remove("open");
  const inp = document.getElementById("globalStockSearch");
  if (inp) inp.value = "";
  openStockTerminal(code, name);
}

// ==================== SYSTEM HEALTH, HOME RIBBON & DYNAMIC PROMPTS ====================

async function loadHealth() {
  try {
    const r = await fetch("/api/health");
    const d = await r.json();
    state.health = d;
    const isLive = d.llm_mode === "live_llm";
    const modelTagEl = document.getElementById("llmModeTag");
    const shortModel = isLive ? String(d.llm_model || "").split("/").pop() : "Local";
    modelTagEl.textContent = shortModel || "Live";
    modelTagEl.title = isLive ? d.llm_model : "本地证据引擎";
    document.getElementById("sysStatusText").textContent = "服务在线";
    document.getElementById("spDb").textContent = `${d.database_dialect} (${d.financial_rows} 条)`;
    document.getElementById("spRag").textContent = `${d.rag_chunks_v2} 块`;
    document.getElementById("spCache").textContent = d.session_cache_backend === "redis" ? "Redis" : "内存 LRU";
    document.getElementById("spModel").textContent = isLive ? d.llm_model : "本地证据引擎";

    const heroSub = document.getElementById("heroSub");
    if (heroSub && d.company_count) {
      const yrSpan = d.min_year && d.max_year ? `${d.min_year}–${d.max_year}` : "历年";
      heroSub.textContent = `热层实时覆盖沪深京全市场 A 股行情 / K 线 / 板块 / 公告；冷层已深度入库 ${d.company_count} 家标的（${yrSpan}）与 ${d.pdf_count || 0} 份巨潮年报 PDF 原页溯源。`;
    }
    buildDynamicHeroPrompts();
  } catch (_) {
    document.getElementById("sysStatusText").textContent = "服务离线";
  }
}

async function loadHeroScope() {
  try {
    const compR = await fetch("/api/companies");
    const d = await compR.json();
    state.companies = d.companies || [];
    state.metrics = d.metrics || [];

    // Merge user starred watchlist + DB covered companies (no duplicates)
    const seen = new Set();
    const combinedCodes = [];
    state.watchlist.forEach(w => { if (w.stock_code && !seen.has(w.stock_code)) { seen.add(w.stock_code); combinedCodes.push(w.stock_code); } });
    state.companies.forEach(c => { if (c.stock_code && !seen.has(c.stock_code)) { seen.add(c.stock_code); combinedCodes.push(c.stock_code); } });

    const quoteR = await fetch(`/api/market/quotes?codes=${encodeURIComponent(combinedCodes.join(","))}`).catch(() => null);
    if (quoteR && quoteR.ok) {
      const qd = await quoteR.json();
      state.quotes = { ...state.quotes, ...(qd.quotes || {}) };
    }

    renderHeroWatchlist(combinedCodes);
    buildDynamicHeroPrompts();
  } catch (_) {}
}

function renderHeroWatchlist(codes) {
  const row = document.getElementById("heroTickerRow");
  if (!row) return;
  const localMap = new Map(state.companies.map(c => [c.stock_code, c.company_name]));
  const watchMap = new Map(state.watchlist.map(w => [w.stock_code, w.company_name]));

  const cards = codes.slice(0, 11).map(code => {
    const q = state.quotes[code] || {};
    const name = q.company_name || localMap.get(code) || watchMap.get(code) || code;
    const chg = q.change_pct;
    const cls = _cnChgClass(chg);
    const chgText = chg !== null && chg !== undefined ? `${chg > 0 ? "+" : ""}${chg}%` : "实时";
    const priceText = q.price !== null && q.price !== undefined ? Number(q.price).toFixed(2) : "—";
    const capText = q.total_mkt_cap_yi ? `市值 ${Math.round(q.total_mkt_cap_yi)}亿` : (localMap.has(code) ? "已入库" : "自选");
    const peText = q.pe_ttm ? `PE ${q.pe_ttm}` : (q.pb ? `PB ${q.pb}` : "");
    return `
      <button type="button" class="watch-card" onclick="openStockTerminal('${escHtml(code)}','${escHtml(name)}')" title="点击进入 ${escHtml(name)} 个股 K 线与财务终端">
        <div class="wc-top">
          <span class="wc-name">${escHtml(name)}</span>
          <code class="wc-code mono">${escHtml(code)}</code>
        </div>
        <div class="wc-mid">
          <span class="wc-price tabular">${priceText}</span>
          <span class="wc-chg tabular ${cls}">${chgText}</span>
        </div>
        <div class="wc-bot mono">${capText}${peText ? ` · ${peText}` : ""}</div>
      </button>`;
  });
  cards.push(`
    <button type="button" class="watch-card watch-add" onclick="openIngestModal()" title="新增任意 A 股公司或补充新财年报告">
      <span class="wc-add-plus">+</span>
      <span class="wc-add-txt">新增标的 / 补财年</span>
    </button>`);
  row.innerHTML = cards.join("");
}

function renderHeroIndexRibbon() {
  const ribbon = document.getElementById("heroIndexRibbon");
  if (!ribbon || !state.marketOverview) return;
  const idxs = (state.marketOverview.indices || []).slice(0, 6);
  const br = state.marketOverview.breadth || {};
  const items = idxs.map(ix => `
    <span class="ir-item" onclick="switchView('analytics')" title="点击进入市场总览">
      <span class="ir-name">${escHtml(ix.name)}</span>
      <span class="ir-val tabular">${_fmtNum(ix.price, 2)}</span>
      <span class="ir-chg tabular ${_cnChgClass(ix.change_pct)}">${ix.change_pct > 0 ? "+" : ""}${_fmtNum(ix.change_pct, 2, "%")}</span>
    </span>`).join(`<span class="ir-sep"></span>`);
  const brHtml = (br.advance || br.decline)
    ? `<span class="ir-sep"></span><span class="ir-item" onclick="switchView('analytics')"><span class="cn-up mono">涨 ${br.advance}</span><span class="muted">/</span><span class="cn-down mono">跌 ${br.decline}</span></span>`
    : "";
  ribbon.innerHTML = items + brHtml;
}

function buildDynamicHeroPrompts() {
  const box = document.getElementById("heroSuggestList");
  if (!box) return;
  const comps = state.companies || [];
  const latestYr = state.health?.max_year || (state.metrics.length ? Math.max(...state.metrics.map(m => Number(m.fiscal_year || 0))) : null);
  const topSector = state.marketOverview?.sectors_top?.[0];
  const prompts = [];

  if (comps.length >= 1) {
    const c1 = comps[0];
    prompts.push({
      tag: "双引擎",
      text: `结合近几年营收、净利润与年报主营业务，深度分析 ${c1.company_name}（${c1.stock_code}）的业绩质量与风险`,
    });
  }
  if (topSector && topSector.leader_code) {
    prompts.push({
      tag: `今日领涨板块`,
      text: `分析 ${topSector.name} 板块领涨股 ${topSector.leader_name}（${topSector.leader_code}）的实时行情、估值、近四年财务与最新公告`,
    });
  } else if (comps.length >= 2) {
    const c2 = comps[1];
    prompts.push({
      tag: "实时+财报",
      text: `分析 ${c2.company_name}（${c2.stock_code}）最新估值（PE/PB）、经营现金流与最新公告`,
    });
  }
  if (comps.length >= 2 && latestYr) {
    const cA = comps[0];
    const cB = comps[Math.min(1, comps.length - 1)];
    const cC = comps.length >= 3 ? comps[2] : null;
    const names = [cA.company_name, cB.company_name, cC?.company_name].filter(Boolean).join("、");
    prompts.push({
      tag: `${latestYr} 估值对比`,
      text: `对比 ${names} 最新估值（PE/PB）与 ${latestYr} 年研发费用率、经营现金流质量`,
    });
  }
  if (comps.length >= 1 && latestYr) {
    const cLast = comps[comps.length - 1];
    prompts.push({
      tag: "PDF 原页溯源",
      text: `${cLast.company_name} ${latestYr} 年利润分配、现金分红预案或核心经营风险是什么？请附年报页码`,
    });
  }

  if (!prompts.length) {
    box.innerHTML = `<div class="ir-loading" style="padding:10px;">在下方输入任意 A 股代码或简称即可开始研究。</div>`;
    return;
  }
  box.innerHTML = prompts.map(p => `
    <button class="suggest-row" onclick='askPreset(${JSON.stringify(p.text)})'>
      <span class="suggest-left"><span class="suggest-tag">${escHtml(p.tag)}</span>${escHtml(p.text)}</span>
      <span class="suggest-arrow">→</span>
    </button>`).join("");
}

// ==================== VIEW 2: FULL-MARKET OVERVIEW ====================

async function refreshMarketOverview(force = false) {
  const metaEl = document.getElementById("marketOverviewMeta");
  if (metaEl && force) metaEl.textContent = "正在刷新全市场实时行情…";
  try {
    const r = await fetch("/api/market/overview");
    const d = await r.json();
    state.marketOverview = d;
    if (metaEl) metaEl.textContent = `数据更新时间：${d.updated_at || "实时"} · 来源：腾讯行情 & 东方财富实时数据`;
    renderHeroIndexRibbon();
    renderMarketOverviewCards();
    renderSectorChart();
    buildDynamicHeroPrompts();
  } catch (err) {
    if (metaEl) metaEl.textContent = `行情拉取失败：${err.message}`;
  }
}

function renderMarketOverviewCards() {
  const ov = state.marketOverview;
  if (!ov) return;
  const grid = document.getElementById("marketIndexGrid");
  if (grid) {
    grid.innerHTML = (ov.indices || []).map(ix => `
      <div class="idx-card">
        <div class="idx-name">${escHtml(ix.name)}</div>
        <div class="idx-val tabular ${_cnChgClass(ix.change_pct)}">${_fmtNum(ix.price, 2)}</div>
        <div class="idx-foot">
          <span class="tabular ${_cnChgClass(ix.change_pct)}">${ix.change_pct > 0 ? "+" : ""}${_fmtNum(ix.change_pct, 2, "%")}</span>
          <span class="idx-amt">${ix.amount_yi ? `${Math.round(ix.amount_yi)}亿` : "—"}</span>
        </div>
      </div>`).join("");
  }
  const br = ov.breadth || {};
  const hasCounts = (br.advance || 0) + (br.decline || 0) > 0;
  const breadthBar = document.querySelector(".breadth-bar");
  const bs = document.getElementById("breadthStats");
  if (hasCounts) {
    const total = Math.max(1, (br.advance || 0) + (br.flat || 0) + (br.decline || 0));
    const upEl = document.getElementById("bbUp");
    const flEl = document.getElementById("bbFlat");
    const dnEl = document.getElementById("bbDown");
    if (upEl) upEl.style.width = `${(((br.advance || 0) / total) * 100).toFixed(1)}%`;
    if (flEl) flEl.style.width = `${(((br.flat || 0) / total) * 100).toFixed(1)}%`;
    if (dnEl) dnEl.style.width = `${(((br.decline || 0) / total) * 100).toFixed(1)}%`;
    if (breadthBar) breadthBar.style.display = "flex";
    if (bs) {
      bs.innerHTML = `
        <span class="cn-up">上涨 ${br.advance} 家</span>
        <span style="color:var(--text-muted)">平盘 ${br.flat ?? 0} 家</span>
        <span class="cn-down">下跌 ${br.decline} 家</span>
        <span style="color:var(--text-primary)">两市成交 ${br.total_amount_yi ? `${Math.round(br.total_amount_yi)} 亿元` : "—"}</span>`;
    }
  } else {
    if (breadthBar) breadthBar.style.display = "none";
    if (bs) {
      bs.innerHTML = `
        <span style="color:var(--text-primary)">两市成交额 ${br.total_amount_yi ? `${Math.round(br.total_amount_yi)} 亿元` : "—"}</span>
        <span style="color:var(--text-muted)">涨跌家数接口暂忙，点击「刷新行情」重试</span>`;
    }
  }
}

function setSectorMode(mode) {
  state.sectorMode = mode;
  document.querySelectorAll("#sectorModeTabs .mini-tab").forEach(b => b.classList.toggle("active", b.dataset.smode === mode));
  renderSectorChart();
}

function renderSectorChart() {
  const ov = state.marketOverview;
  if (!ov) return;
  const ch = ensureChart("sector", "sectorChartBox");
  const mode = state.sectorMode;
  const rows = mode === "bottom"
    ? [...(ov.sectors_bottom || [])].slice(0, 10)
    : (mode === "inflow" ? [...(ov.sectors_inflow || [])].slice(0, 10) : [...(ov.sectors_top || [])].slice(0, 10));

  if (ch) {
    if (!rows.length) {
      ch.clear();
      const box = document.getElementById("sectorChartBox");
      if (box) box.innerHTML = `<div style="padding:24px;color:var(--text-muted);font-size:12.5px;text-align:center;">行业板块接口暂忙，请点击右上角「刷新行情」重试。</div>`;
      return;
    }
    ch.setOption({
      backgroundColor: "transparent",
      color: ["#f87171", "#fafafa", "#fbbf24", "#60a5fa", "#c084fc"],
      tooltip: {
        trigger: "axis",
        axisPointer: { type: "shadow" },
        backgroundColor: "#141418",
        borderColor: "rgba(255,255,255,0.14)",
        textStyle: { color: "#fafafa", fontSize: 12 },
        formatter: (params) => {
          const item = rows[params[0].dataIndex];
          if (!item) return "";
          return `<strong>${escHtml(item.name)}</strong><br/>涨跌幅：${item.change_pct > 0 ? "+" : ""}${item.change_pct}%<br/>主力净流入：${item.net_inflow_yi ?? "—"} 亿<br/>领涨股：${escHtml(item.leader_name || "—")}`;
        },
      },
      grid: { left: 96, right: 64, top: 8, bottom: 16 },
      xAxis: {
        type: "value",
        splitLine: { lineStyle: { color: "rgba(255,255,255,0.05)" } },
        axisLabel: { color: "#71717a", fontFamily: "JetBrains Mono, monospace", fontSize: 10.5 },
      },
      yAxis: {
        type: "category",
        inverse: true,
        data: rows.map(r => r.name),
        axisLine: { show: false },
        axisTick: { show: false },
        axisLabel: { color: "#d4d4d8", fontSize: 11.5 },
      },
      series: [{
        type: "bar",
        barWidth: 14,
        data: rows.map(r => {
          const val = mode === "inflow" ? (r.net_inflow_yi || 0) : r.change_pct;
          return {
            value: val,
            itemStyle: {
              color: val >= 0 ? "#f87171" : "#34d399",
              borderRadius: 4,
              opacity: 0.88,
            },
          };
        }),
        label: {
          show: true,
          position: "right",
          color: "#fafafa",
          fontFamily: "JetBrains Mono, monospace",
          fontSize: 11,
          formatter: (p) => mode === "inflow" ? `${p.value}亿` : `${p.value > 0 ? "+" : ""}${p.value}%`,
        },
      }],
    }, true);
  }

  const leadersBox = document.getElementById("sectorLeadersStrip");
  if (leadersBox) {
    leadersBox.innerHTML = rows.filter(r => r.leader_code && r.leader_name).slice(0, 6).map(r => `
      <button type="button" class="sl-chip" onclick="openStockTerminal('${escHtml(r.leader_code)}','${escHtml(r.leader_name)}')">
        <span style="color:var(--text-muted)">${escHtml(r.name)}</span>
        <strong style="color:var(--text-primary)">${escHtml(r.leader_name)}</strong>
      </button>`).join("");
  }
}

async function loadLeaderboard(sort) {
  state.leaderboardSort = sort;
  resetPager("lb");
  document.querySelectorAll("#lbTabs .mini-tab").forEach(b => b.classList.toggle("active", b.dataset.sort === sort));
  const wrap = document.getElementById("leaderboardTableWrap");
  if (wrap) wrap.innerHTML = `<div style="padding:14px;color:var(--text-muted);font-size:12.5px;">正在加载实时榜单…</div>`;
  if (sort === "covered") {
    state.leaderboardRows = state.companies.map(c => {
      const q = state.quotes[c.stock_code] || {};
      return {
        stock_code: c.stock_code,
        company_name: q.company_name || c.company_name,
        price: q.price,
        change_pct: q.change_pct,
        amount_yi: null,
        turnover_pct: q.turnover_pct,
        pe_ttm: q.pe_ttm,
        pb: q.pb,
        total_mkt_cap_yi: q.total_mkt_cap_yi,
      };
    });
    renderLeaderboardTable();
    return;
  }
  try {
    const r = await fetch(`/api/market/leaderboard?sort=${encodeURIComponent(sort)}&limit=20`);
    const d = await r.json();
    state.leaderboardRows = d.items || [];
    renderLeaderboardTable();
  } catch (err) {
    if (wrap) wrap.innerHTML = `<div style="padding:14px;color:var(--semantic-down);font-size:12.5px;">榜单拉取失败：${escHtml(err.message)}</div>`;
  }
}

function renderLeaderboardTable() {
  const wrap = document.getElementById("leaderboardTableWrap");
  if (!wrap) return;
  const kw = (document.getElementById("lbSearchInput")?.value || "").trim().toLowerCase();
  const localSet = new Set(state.companies.map(c => c.stock_code));
  const rows = state.leaderboardRows.filter(r => !kw || r.stock_code.includes(kw) || String(r.company_name || "").toLowerCase().includes(kw));
  if (!rows.length) {
    wrap.innerHTML = `<div style="padding:14px;color:var(--text-muted);font-size:12.5px;">无匹配标的</div>`;
    renderPager("lb", "lbPager", { total: 0 });
    return;
  }
  const pg = paginateRows("lb", rows);
  const trs = pg.slice.map((r, idx) => `
    <tr style="cursor:pointer;" onclick="openStockTerminal('${escHtml(r.stock_code)}','${escHtml(r.company_name)}')">
      <td class="mono" style="color:var(--text-muted);">${pg.startIdx + idx}</td>
      <td><button type="button" class="tbl-stock-link">${escHtml(r.company_name)}</button> ${localSet.has(r.stock_code) ? `<span class="sth-pill local" style="margin-left:4px;">已入库</span>` : ""}</td>
      <td class="mono" style="color:var(--text-muted);">${escHtml(r.stock_code)}</td>
      <td class="num-col ${_cnChgClass(r.change_pct)}">${_fmtNum(r.price, 2)}</td>
      <td class="num-col ${_cnChgClass(r.change_pct)}">${r.change_pct > 0 ? "+" : ""}${_fmtNum(r.change_pct, 2, "%")}</td>
      <td class="num-col">${r.amount_yi !== null && r.amount_yi !== undefined ? _fmtNum(r.amount_yi, 2) : "—"}</td>
      <td class="num-col">${_fmtNum(r.turnover_pct, 2, "%")}</td>
      <td class="num-col">${_fmtNum(r.pe_ttm, 2)}</td>
      <td class="num-col">${_fmtNum(r.pb, 2)}</td>
      <td class="num-col">${r.total_mkt_cap_yi ? `${Math.round(r.total_mkt_cap_yi)} 亿` : "—"}</td>
    </tr>`).join("");
  wrap.innerHTML = `
    <table class="fin-table">
      <thead><tr><th>#</th><th>股票</th><th>代码</th><th class="num-col">最新价</th><th class="num-col">涨跌幅</th><th class="num-col">成交额(亿)</th><th class="num-col">换手率</th><th class="num-col">PE(TTM)</th><th class="num-col">PB</th><th class="num-col">总市值</th></tr></thead>
      <tbody>${trs}</tbody>
    </table>`;
  renderPager("lb", "lbPager", pg, [10, 20]);
}

// ==================== ANALYTICS (LOCAL FINANCIALS + LIVE VALUATION) ====================

function hydrateAnalyticsControls() {
  const sel = document.getElementById("tblCompFilter");
  if (sel) {
    const prev = sel.value;
    sel.innerHTML = `<option value="">全部 ${state.companies.length} 家公司</option>` +
      state.companies.map(c => `<option value="${escHtml(c.company_name)}">${escHtml(c.company_name)} (${escHtml(c.stock_code)})</option>`).join("");
    if (prev) sel.value = prev;
  }

  const yearsDesc = [...new Set(state.metrics.map(m => Number(m.fiscal_year)).filter(Boolean))].sort((a, b) => b - a);
  if (yearsDesc.length) {
    const barYrSel = document.getElementById("barYearSel");
    if (barYrSel) {
      const prevYr = barYrSel.value;
      barYrSel.innerHTML = yearsDesc.map(y => `<option value="${y}">${y}</option>`).join("");
      barYrSel.value = yearsDesc.includes(Number(prevYr)) ? prevYr : String(yearsDesc[0]);
    }
    const tblYrSel = document.getElementById("tblYearFilter");
    if (tblYrSel) {
      const prevTblYr = tblYrSel.value;
      tblYrSel.innerHTML = `<option value="">全部 ${yearsDesc.length} 个财年</option>` +
        yearsDesc.map(y => `<option value="${y}">${y} 年</option>`).join("");
      if (prevTblYr) tblYrSel.value = prevTblYr;
    }
    const tableTitle = document.getElementById("finTablePanelTitle");
    if (tableTitle) tableTitle.textContent = `${yearsDesc[yearsDesc.length - 1]}–${yearsDesc[0]} 审计财务总表`;
  }
}

async function loadAnalyticsData() {
  const [compR, quoteR] = await Promise.all([
    fetch("/api/companies"),
    fetch("/api/market/quotes").catch(() => null),
  ]);
  const d = await compR.json();
  state.companies = d.companies || [];
  state.metrics = d.metrics || [];
  if (quoteR && quoteR.ok) {
    const qd = await quoteR.json();
    state.quotes = { ...state.quotes, ...(qd.quotes || {}) };
  }

  hydrateAnalyticsControls();
  renderAnalyticsCharts();
  renderFinancialTable();
}

function renderAnalyticsCharts() {
  const chartType = document.getElementById("analyticsChartType")?.value || "trend";
  const trendMetricSel = document.getElementById("trendMetricSel");
  const barYearSel = document.getElementById("barYearSel");
  const barMetricSel = document.getElementById("barMetricSel");
  const legendEl = document.getElementById("trendLegend");

  if (trendMetricSel) trendMetricSel.style.display = chartType === "trend" ? "" : "none";
  if (barYearSel) barYearSel.style.display = chartType === "bar" && !(barMetricSel?.value || "").startsWith("live:") ? "" : "none";
  if (barMetricSel) barMetricSel.style.display = chartType === "bar" ? "" : "none";

  const ch = ensureChart("analytics", "trendChartBox");
  if (!ch) return;
  const comps = state.companies.map(c => c.company_name);

  if (chartType === "trend") {
    const metricKey = trendMetricSel?.value || "revenue_yi";
    const years = [...new Set(state.metrics.map(m => Number(m.fiscal_year)).filter(Boolean))].sort((a, b) => a - b);
    if (!years.length) return;
    if (legendEl) {
      legendEl.innerHTML = comps.map((name, idx) =>
        `<span class="legend-item"><span class="legend-dot" style="background:${getCompanyColor(name, idx)}"></span>${escHtml(name)}</span>`
      ).join("");
    }
    ch.setOption({
      backgroundColor: "transparent",
      color: ["#f87171", "#fafafa", "#fbbf24", "#60a5fa", "#c084fc"],
      tooltip: {
        trigger: "axis",
        backgroundColor: "#141418",
        borderColor: "rgba(255,255,255,0.14)",
        textStyle: { color: "#fafafa", fontSize: 12 },
      },
      grid: { left: 50, right: 18, top: 16, bottom: 28 },
      xAxis: {
        type: "category",
        data: years.map(String),
        axisLine: { lineStyle: { color: "rgba(255,255,255,0.1)" } },
        axisLabel: { color: "#a1a1aa", fontFamily: "JetBrains Mono, monospace", fontSize: 11 },
      },
      yAxis: {
        type: "value",
        splitLine: { lineStyle: { color: "rgba(255,255,255,0.06)" } },
        axisLabel: { color: "#71717a", fontFamily: "JetBrains Mono, monospace", fontSize: 10.5 },
      },
      series: comps.map((comp, idx) => {
        const color = getCompanyColor(comp, idx);
        return {
          name: comp,
          type: "line",
          smooth: 0.25,
          symbol: "circle",
          symbolSize: 6,
          lineStyle: { width: 2.2, color },
          itemStyle: { color },
          data: years.map(yr => {
            const rec = state.metrics.find(m => m.company_name === comp && Number(m.fiscal_year) === yr);
            return rec && rec[metricKey] !== null && rec[metricKey] !== undefined ? Number(rec[metricKey]) : null;
          }),
        };
      }),
    }, true);
  } else {
    if (legendEl) legendEl.innerHTML = "";
    const barKey = barMetricSel?.value || "live:total_mkt_cap_yi";
    const barYr = Number(barYearSel?.value || 0);
    let ranked = [];
    if (barKey.startsWith("live:")) {
      const f = barKey.slice(5);
      ranked = state.companies.map(c => {
        const q = state.quotes[c.stock_code] || {};
        return { company_name: c.company_name, val: q[f] !== null && q[f] !== undefined ? Number(q[f]) : 0 };
      }).sort((a, b) => b.val - a.val);
    } else {
      ranked = state.metrics
        .filter(m => Number(m.fiscal_year) === barYr)
        .map(m => ({ company_name: m.company_name, val: Number(m[barKey] || 0) }))
        .sort((a, b) => b.val - a.val);
    }
    ch.setOption({
      backgroundColor: "transparent",
      color: ["#f87171", "#fafafa", "#fbbf24", "#60a5fa", "#c084fc"],
      tooltip: {
        trigger: "axis",
        axisPointer: { type: "shadow" },
        backgroundColor: "#141418",
        borderColor: "rgba(255,255,255,0.14)",
        textStyle: { color: "#fafafa", fontSize: 12 },
      },
      grid: { left: 78, right: 64, top: 10, bottom: 18 },
      xAxis: {
        type: "value",
        splitLine: { lineStyle: { color: "rgba(255,255,255,0.05)" } },
        axisLabel: { color: "#71717a", fontFamily: "JetBrains Mono, monospace", fontSize: 10.5 },
      },
      yAxis: {
        type: "category",
        inverse: true,
        data: ranked.map(r => r.company_name),
        axisLine: { show: false },
        axisTick: { show: false },
        axisLabel: { color: "#d4d4d8", fontSize: 12 },
      },
      series: [{
        type: "bar",
        barWidth: 15,
        label: { show: true, position: "right", color: "#fafafa", fontFamily: "JetBrains Mono, monospace", fontSize: 11 },
        data: ranked.map((r, idx) => ({
          value: r.val,
          itemStyle: { color: getCompanyColor(r.company_name, idx), borderRadius: 4, opacity: 0.9 },
        })),
      }],
    }, true);
  }
}

function sortFinTable(key) {
  if (state.sortKey === key) state.sortAsc = !state.sortAsc;
  else { state.sortKey = key; state.sortAsc = false; }
  resetPager("fin");
  renderFinancialTable();
}

function renderFinancialTable() {
  const wrap = document.getElementById("financialTableWrap");
  if (!wrap) return;
  const filterComp = document.getElementById("tblCompFilter")?.value || "";
  const filterYear = document.getElementById("tblYearFilter")?.value || "";
  const rows = state.metrics.filter(m =>
    (!filterComp || m.company_name === filterComp) &&
    (!filterYear || String(m.fiscal_year) === filterYear)
  );
  rows.sort((a, b) => {
    const av = a[state.sortKey] ?? -999999;
    const bv = b[state.sortKey] ?? -999999;
    return state.sortAsc ? (av > bv ? 1 : -1) : (av < bv ? 1 : -1);
  });

  const pg = paginateRows("fin", rows);
  const cols = [
    ["company_name", "公司", false],
    ["fiscal_year", "财年", true],
    ["revenue_yi", "营收(亿)", true],
    ["revenue_yoy_pct", "营收同比(%)", true],
    ["net_profit_yi", "归母净利(亿)", true],
    ["net_profit_yoy_pct", "净利同比(%)", true],
    ["gross_margin_pct", "毛利率(%)", true],
    ["roe_pct", "ROE(%)", true],
    ["rd_expense_yi", "研发费用(亿)", true],
    ["operating_cashflow_yi", "现金流(亿)", true],
    ["debt_ratio_pct", "负债率(%)", true],
  ];
  const th = cols.map(([k, lbl, isNum]) =>
    `<th class="${isNum ? "num-col" : ""}" style="cursor:pointer" onclick="sortFinTable('${k}')">${lbl}${state.sortKey === k ? (state.sortAsc ? " ↑" : " ↓") : ""}</th>`
  ).join("");
  const trs = pg.slice.map(r => `<tr>${cols.map(([k, _, isNum]) => {
    if (k === "company_name") {
      return `<td><button type="button" class="tbl-stock-link" onclick="openStockTerminal('${escHtml(r.stock_code)}','${escHtml(r.company_name)}')">${escHtml(r.company_name)}</button></td>`;
    }
    const v = r[k];
    const cls = [];
    if (isNum) cls.push("num-col");
    if (k.includes("yoy") && v !== null) cls.push(v > 0 ? "val-up" : (v < 0 ? "val-down" : ""));
    return `<td class="${cls.join(" ")}">${v === null || v === undefined ? "—" : v}</td>`;
  }).join("")}</tr>`).join("");
  wrap.innerHTML = `<table class="fin-table"><thead><tr>${th}</tr></thead><tbody>${trs}</tbody></table>`;
  renderPager("fin", "finTablePager", pg, [10, 20, 50]);
}

function exportFinancialCsv() {
  if (!state.metrics.length) return;
  const headers = Object.keys(state.metrics[0]);
  const lines = [headers.join(",")].concat(state.metrics.map(r => headers.map(h => JSON.stringify(r[h] ?? "")).join(",")));
  const blob = new Blob(["\uFEFF" + lines.join("\n")], { type: "text/csv;charset=utf-8;" });
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  const yrs = state.metrics.map(m => Number(m.fiscal_year)).filter(Boolean);
  a.download = `finsight_financials_${yrs.length ? `${Math.min(...yrs)}_${Math.max(...yrs)}` : "all"}.csv`;
  a.click();
}

// ==================== VIEW 3: DEDICATED SINGLE-STOCK TERMINAL ====================

async function openStockTerminal(code, name = "") {
  const clean = String(code || "").trim();
  if (!clean) return;
  state.activeStockCode = clean;
  closeOverlays();
  document.querySelectorAll(".view-pane").forEach(el => el.classList.remove("active"));
  document.getElementById("view-stock").classList.add("active");
  document.querySelectorAll(".nav-btn").forEach(b => b.classList.toggle("active", b.dataset.view === "stock"));
  document.getElementById("topPageTitle").textContent = "个股终端";

  document.getElementById("stName").textContent = name || clean;
  document.getElementById("stCode").textContent = clean;
  document.getElementById("stMeta").textContent = "正在同步实时行情、前复权日 K 线、审计财报与巨潮公告…";
  document.getElementById("stQuoteStrip").innerHTML = `<div class="sk-tile"><span class="sk-lbl">实时加载中</span><strong class="sk-val">—</strong></div>`;
  updateWatchlistBtnState();

  loadStockKline(clean, state.activeStockKlineDays);

  try {
    const r = await fetch(`/api/market/snapshot/${encodeURIComponent(clean)}`);
    if (!r.ok) throw new Error(`HTTP ${r.status}`);
    const snap = await r.json();
    state.activeStockSnap = snap;
    const compName = snap.company_name || name || clean;
    const isLocal = state.companies.some(c => c.stock_code === clean);
    const q = snap.quote || {};

    document.getElementById("stName").textContent = compName;
    document.getElementById("stCode").textContent = clean;
    const badge = document.getElementById("stBadge");
    badge.textContent = isLocal ? "已入库 · 年报 PDF 可溯源" : "全市场实时";
    badge.className = `sth-pill ${isLocal ? "local" : ""}`;
    document.getElementById("stIngestBtn").textContent = isLocal ? "更新最新财年" : "+ 纳入年报库";
    document.getElementById("stMeta").textContent = `${snap.exchange || "A股"} · 行情更新时间 ${q.updated_at || snap.fetched_at || "实时"}`;

    const chgCls = _cnChgClass(q.change_pct);
    const chgSign = q.change_pct > 0 ? "+" : "";
    const tiles = [
      { lbl: "最新价", val: _fmtNum(q.price, 2), cls: `hero ${chgCls}`, sub: q.change_pct !== null && q.change_pct !== undefined ? `${chgSign}${q.change_pct}% (${chgSign}${_fmtNum(q.change, 2)})` : "" },
      { lbl: "总市值 / 流通", val: q.total_mkt_cap_yi ? `${q.total_mkt_cap_yi}亿` : "—", sub: q.float_mkt_cap_yi ? `流通 ${q.float_mkt_cap_yi}亿` : "" },
      { lbl: "PE (TTM) / PB", val: _fmtNum(q.pe_ttm, 2), sub: `PB ${_fmtNum(q.pb, 2)}` },
      { lbl: "今开 / 昨收", val: _fmtNum(q.open, 2), sub: `昨收 ${_fmtNum(q.prev_close, 2)}` },
      { lbl: "最高 / 最低", val: _fmtNum(q.high, 2), sub: `最低 ${_fmtNum(q.low, 2)}` },
      { lbl: "换手率", val: _fmtNum(q.turnover_pct, 2, "%"), sub: snap.exchange || "A股" },
    ];
    document.getElementById("stQuoteStrip").innerHTML = tiles.map(t => `
      <div class="sk-tile ${t.cls || ""}">
        <span class="sk-lbl">${t.lbl}</span>
        <strong class="sk-val tabular">${t.val}</strong>
        ${t.sub ? `<span style="font-size:11px;color:var(--text-muted);font-family:var(--font-mono);">${t.sub}</span>` : ""}
      </div>`).join("");

    renderStockFinancials();
    renderStockAnnouncements(state.activeStockAnnCat);
    renderStockAiPrompts(clean, compName);
    updateWatchlistBtnState();
  } catch (err) {
    document.getElementById("stMeta").textContent = `快照拉取失败：${err.message}`;
  }
}

function updateWatchlistBtnState() {
  const btn = document.getElementById("stWatchBtn");
  if (!btn) return;
  const starred = state.watchlist.some(w => w.stock_code === state.activeStockCode);
  btn.textContent = starred ? "★ 已自选" : "☆ 加自选";
}

function toggleWatchlistCurrent() {
  const code = state.activeStockCode;
  if (!code) return;
  const name = state.activeStockSnap?.company_name || document.getElementById("stName")?.textContent || code;
  const exists = state.watchlist.some(w => w.stock_code === code);
  if (exists) {
    state.watchlist = state.watchlist.filter(w => w.stock_code !== code);
  } else {
    state.watchlist.unshift({ stock_code: code, company_name: name });
  }
  saveWatchlist();
  updateWatchlistBtnState();
  loadHeroScope();
  syncWatchlistToProfile(true);
}

function ingestCurrentStock() {
  if (!state.activeStockCode) return;
  quickIngestStock(state.activeStockCode);
}

function launchCurrentStockResearch() {
  const code = state.activeStockCode;
  const name = state.activeStockSnap?.company_name || code;
  askPreset(`分析 ${code} ${name} 的最新实时行情、估值（PE/PB）、近四年财务业绩与最新重要公告，并给出多空逻辑与风险提示`);
}

function switchStockSubTab(tab) {
  document.querySelectorAll("#stockSubTabs .subtab").forEach(b => b.classList.toggle("active", b.dataset.stab === tab));
  document.querySelectorAll("#view-stock .subtab-pane").forEach(p => p.classList.toggle("active", p.id === `stab-${tab}`));
  requestAnimationFrame(() => {
    if (tab === "kline" && charts.kline && !charts.kline.isDisposed()) charts.kline.resize();
    if (tab === "financials") {
      renderStockFinancials();
      charts.stockFin && !charts.stockFin.isDisposed() && charts.stockFin.resize();
    }
  });
}

async function loadStockKline(code, days = 120) {
  state.activeStockKlineDays = days;
  document.querySelectorAll("#klineDaysTabs .mini-tab").forEach(b => b.classList.toggle("active", Number(b.dataset.days) === days));
  const ch = ensureChart("kline", "klineChartBox");
  if (!ch) return;
  ch.showLoading("default", { text: "加载前复权日 K…", color: "#fafafa", textColor: "#a1a1aa", maskColor: "rgba(9,9,11,0.65)" });
  try {
    const r = await fetch(`/api/market/kline/${encodeURIComponent(code)}?days=${days}`);
    const d = await r.json();
    ch.hideLoading();
    const bars = d.bars || [];
    if (!bars.length) {
      ch.clear();
      return;
    }
    const dates = bars.map(b => b.date);
    const ohlc = bars.map(b => [b.open, b.close, b.low, b.high]);
    const vols = bars.map(b => ({
      value: b.volume,
      itemStyle: { color: b.close >= b.open ? "rgba(248,113,113,0.65)" : "rgba(52,211,153,0.65)" },
    }));
    ch.setOption({
      backgroundColor: "transparent",
      color: ["#f87171", "#fafafa", "#fbbf24", "#60a5fa", "#c084fc"],
      tooltip: {
        trigger: "axis",
        axisPointer: { type: "cross" },
        backgroundColor: "#141418",
        borderColor: "rgba(255,255,255,0.14)",
        textStyle: { color: "#fafafa", fontSize: 12 },
      },
      legend: {
        top: 0,
        left: 6,
        textStyle: { color: "#a1a1aa", fontSize: 11 },
        data: ["日K", "MA5", "MA10", "MA20", "MA60"],
      },
      axisPointer: { link: [{ xAxisIndex: "all" }] },
      grid: [
        { left: 56, right: 18, top: 34, height: "58%" },
        { left: 56, right: 18, top: "73%", height: "16%" },
      ],
      xAxis: [
        {
          type: "category",
          data: dates,
          boundaryGap: true,
          axisLine: { lineStyle: { color: "rgba(255,255,255,0.1)" } },
          axisLabel: { show: false },
        },
        {
          type: "category",
          gridIndex: 1,
          data: dates,
          boundaryGap: true,
          axisLine: { lineStyle: { color: "rgba(255,255,255,0.1)" } },
          axisLabel: { color: "#71717a", fontSize: 10.5, fontFamily: "JetBrains Mono, monospace" },
        },
      ],
      yAxis: [
        {
          scale: true,
          splitLine: { lineStyle: { color: "rgba(255,255,255,0.06)" } },
          axisLabel: { color: "#a1a1aa", fontSize: 10.5, fontFamily: "JetBrains Mono, monospace" },
        },
        {
          scale: true,
          gridIndex: 1,
          splitNumber: 2,
          splitLine: { show: false },
          axisLabel: { show: false },
        },
      ],
      dataZoom: [
        { type: "inside", xAxisIndex: [0, 1], start: Math.max(0, 100 - (90 / Math.max(1, bars.length)) * 100), end: 100 },
        { type: "slider", xAxisIndex: [0, 1], bottom: 2, height: 16, borderColor: "rgba(255,255,255,0.08)", fillerColor: "rgba(255,255,255,0.08)", textStyle: { color: "#71717a" } },
      ],
      series: [
        {
          name: "日K",
          type: "candlestick",
          data: ohlc,
          itemStyle: { color: "#f87171", color0: "#34d399", borderColor: "#f87171", borderColor0: "#34d399" },
        },
        { name: "MA5", type: "line", data: d.ma5, smooth: true, showSymbol: false, itemStyle: { color: "#fafafa" }, lineStyle: { width: 1.3, color: "#fafafa" } },
        { name: "MA10", type: "line", data: d.ma10, smooth: true, showSymbol: false, itemStyle: { color: "#fbbf24" }, lineStyle: { width: 1.3, color: "#fbbf24" } },
        { name: "MA20", type: "line", data: d.ma20, smooth: true, showSymbol: false, itemStyle: { color: "#60a5fa" }, lineStyle: { width: 1.3, color: "#60a5fa" } },
        { name: "MA60", type: "line", data: d.ma60, smooth: true, showSymbol: false, itemStyle: { color: "#c084fc" }, lineStyle: { width: 1.3, color: "#c084fc" } },
        { name: "成交量", type: "bar", xAxisIndex: 1, yAxisIndex: 1, data: vols },
      ],
    }, true);
  } catch (_) {
    ch.hideLoading();
  }
}

function renderStockFinancials() {
  const snap = state.activeStockSnap;
  if (!snap) return;
  const fins = snap.financials || [];
  const ana = snap.analytics || {};
  const meta = document.getElementById("stFinAnalyticsMeta");
  if (meta) {
    meta.textContent = ana.year_span
      ? `${ana.year_span} 营收复合增速 ${ana.revenue_cagr_pct !== undefined ? `${ana.revenue_cagr_pct >= 0 ? "+" : ""}${ana.revenue_cagr_pct}%` : "—"} · 最新净现比 ${ana.latest_cash_to_profit ?? "—"} · 最新 ROE ${_fmtNum(ana.latest_roe_pct, 2, "%")}`
      : "暂无多年度财报记录";
  }

  const wrap = document.getElementById("stFinTableWrap");
  if (wrap) {
    if (!fins.length) {
      wrap.innerHTML = `<div style="padding:12px;color:var(--text-muted);font-size:12.5px;">暂未获取到财务数据。</div>`;
    } else {
      const trs = [...fins].reverse().map(f => `
        <tr>
          <td class="mono">${f.fiscal_year}</td>
          <td class="num-col">${_fmtNum(f.revenue_yi, 2)}</td>
          <td class="num-col ${f.revenue_yoy_pct > 0 ? "val-up" : (f.revenue_yoy_pct < 0 ? "val-down" : "")}">${_fmtNum(f.revenue_yoy_pct, 2, "%")}</td>
          <td class="num-col">${_fmtNum(f.net_profit_yi, 2)}</td>
          <td class="num-col ${f.net_profit_yoy_pct > 0 ? "val-up" : (f.net_profit_yoy_pct < 0 ? "val-down" : "")}">${_fmtNum(f.net_profit_yoy_pct, 2, "%")}</td>
          <td class="num-col">${_fmtNum(f.operating_cashflow_yi, 2)}</td>
          <td class="num-col">${_fmtNum(f.gross_margin_pct, 2, "%")}</td>
          <td class="num-col">${_fmtNum(f.roe_pct, 2, "%")}</td>
          <td class="num-col">${_fmtNum(f.debt_ratio_pct, 2, "%")}</td>
        </tr>`).join("");
      wrap.innerHTML = `
        <table class="fin-table">
          <thead><tr><th>财年</th><th class="num-col">营业收入</th><th class="num-col">营收同比</th><th class="num-col">归母净利</th><th class="num-col">净利同比</th><th class="num-col">经营现金流</th><th class="num-col">毛利率</th><th class="num-col">ROE</th><th class="num-col">负债率</th></tr></thead>
          <tbody>${trs}</tbody>
        </table>`;
    }
  }

  const ch = ensureChart("stockFin", "stFinChartBox");
  if (ch && fins.length) {
    ch.setOption({
      backgroundColor: "transparent",
      color: ["#f87171", "#fafafa", "#fbbf24", "#60a5fa", "#c084fc"],
      tooltip: {
        trigger: "axis",
        backgroundColor: "#141418",
        borderColor: "rgba(255,255,255,0.14)",
        textStyle: { color: "#fafafa", fontSize: 12 },
      },
      legend: { top: 0, textStyle: { color: "#a1a1aa", fontSize: 11 } },
      grid: { left: 56, right: 50, top: 32, bottom: 26 },
      xAxis: {
        type: "category",
        data: fins.map(f => String(f.fiscal_year)),
        axisLabel: { color: "#a1a1aa", fontFamily: "JetBrains Mono, monospace" },
      },
      yAxis: [
        { type: "value", name: "亿元", nameTextStyle: { color: "#71717a" }, splitLine: { lineStyle: { color: "rgba(255,255,255,0.06)" } }, axisLabel: { color: "#71717a" } },
        { type: "value", name: "ROE%", nameTextStyle: { color: "#71717a" }, splitLine: { show: false }, axisLabel: { color: "#71717a" } },
      ],
      series: [
        { name: "营业收入", type: "bar", barMaxWidth: 28, data: fins.map(f => f.revenue_yi), itemStyle: { color: "#60a5fa", borderRadius: [4, 4, 0, 0] } },
        { name: "归母净利", type: "bar", barMaxWidth: 28, data: fins.map(f => f.net_profit_yi), itemStyle: { color: "#34d399", borderRadius: [4, 4, 0, 0] } },
        { name: "经营现金流", type: "bar", barMaxWidth: 28, data: fins.map(f => f.operating_cashflow_yi), itemStyle: { color: "#c084fc", borderRadius: [4, 4, 0, 0] } },
        { name: "ROE(%)", type: "line", yAxisIndex: 1, data: fins.map(f => f.roe_pct), lineStyle: { width: 2, color: "#fbbf24" }, itemStyle: { color: "#fbbf24" } },
      ],
    }, true);
  }
}

function renderStockAnnouncements(cat = "core") {
  state.activeStockAnnCat = cat;
  document.querySelectorAll("#stAnnFilterTabs .mini-tab").forEach(b => b.classList.toggle("active", b.dataset.acat === cat));
  const box = document.getElementById("stAnnList");
  if (!box) return;
  const all = state.activeStockSnap?.announcements || [];
  let filtered = all;
  if (cat === "core") {
    const core = all.filter(a => a.category !== "H股/海外");
    filtered = core.length ? core : all;
  } else if (cat !== "all") {
    filtered = all.filter(a => a.category === cat);
  }
  if (!filtered.length) {
    box.innerHTML = `<div style="padding:12px;color:var(--text-muted);font-size:12.5px;">该分类下暂无近期公告。</div>`;
    return;
  }
  box.innerHTML = filtered.map(a => `
    <div class="ann-row">
      <div class="ann-left">
        <span class="ann-date mono">${escHtml(a.publish_date || "")}</span>
        <span class="ann-cat ${["定期报告", "分红回购", "业绩预告"].includes(a.category) ? "core" : ""}">${escHtml(a.category || "公告")}</span>
        <a class="ann-title" href="${escHtml(a.pdf_url || "#")}" target="_blank" rel="noopener noreferrer" title="${escHtml(a.title)}">${escHtml(a.title)}</a>
      </div>
      <a class="ann-stock-btn" href="${escHtml(a.pdf_url || "#")}" target="_blank" rel="noopener noreferrer">PDF ↗</a>
    </div>`).join("");
}

function renderStockAiPrompts(code, name) {
  const box = document.getElementById("stAiPromptGrid");
  if (!box) return;
  const items = [
    { tag: "FUNDAMENTAL + VALUATION", title: "多空逻辑与估值锚点", desc: `综合实时 PE/PB、近四年业绩增速与现金流质量，拆解 ${name} 核心看多与看空因素。`, q: `分析 ${code} ${name} 的最新实时行情、估值（PE/PB）、近四年营收利润与经营现金流，给出多空逻辑与核心风险` },
    { tag: "DISCLOSURE + CATALYST", title: "最新公告与关键催化", desc: `梳理巨潮资讯最新披露的核心公告，提炼业绩、分红回购与治理动向。`, q: `汇总 ${code} ${name} 近期重要官方公告，重点关注分红回购、业绩变动与潜在风险事项` },
    { tag: "QUALITY OF EARNINGS", title: "盈利质量与资产负债体检", desc: `重点核查净现比、ROE 趋势、毛利率变化与资产负债率健康度。`, q: `体检 ${code} ${name} 近四年的净现比、ROE、毛利率和资产负债率变化，评估盈利真实性与抗周期能力` },
    { tag: "PEER COMPARISON", title: "与本地已入库龙头横向对标", desc: `将该标的与当前本地库中头部 A 股公司进行盈利能力与估值对比。`, q: `将 ${code} ${name} 与库中龙头公司在营收规模、ROE、现金流与最新 PE/PB 上做横向对比` },
  ];
  box.innerHTML = items.map(it => `
    <button type="button" class="ai-prompt-card" onclick='askPreset(${JSON.stringify(it.q)})'>
      <span class="apc-tag">${it.tag}</span>
      <span class="apc-title">${escHtml(it.title)}</span>
      <span class="apc-desc">${escHtml(it.desc)}</span>
    </button>`).join("");
}

// Keep compact slide-over drawer for quick peek from citations / modals
async function openStockDrawer(code, name = "") {
  return openStockTerminal(code, name);
}

// ==================== VIEW 4: DATAOPS (PDF + SQL SCHEMA + LIVE ANN + JOBS) ====================

function switchDataOpsTab(tab) {
  document.querySelectorAll("#dataOpsTabs .subtab").forEach(b => b.classList.toggle("active", b.dataset.dtab === tab));
  document.querySelectorAll("#view-pdflab .subtab-pane").forEach(p => p.classList.toggle("active", p.id === `dtab-${tab}`));
  if (tab === "sql" && !state.sqlSchema) loadSqlSchema();
  if (tab === "announcements") loadGlobalAnnouncements();
  if (tab === "jobs") loadIngestJobs();
}

async function loadPdfList() {
  const r = await fetch("/api/pdfs");
  const d = await r.json();
  state.pdfs = d.pdfs || [];
  const totalPages = state.pdfs.reduce((s, p) => s + (p.page_count || 0), 0);
  const totalChunks = state.pdfs.reduce((s, p) => s + (p.total_chunks || 0), 0);
  const meta = document.getElementById("pdfCorpusMeta");
  if (meta) meta.textContent = `共 ${state.pdfs.length} 份官方 PDF · ${totalPages} 页 · ${totalChunks} 个解析切片（点击任意行即可下方对照渲染）`;

  renderPdfInventoryTable();
  const sel = document.getElementById("pdfDocSelect");
  if (sel) {
    sel.innerHTML = state.pdfs.map((p, idx) =>
      `<option value="${idx}">${escHtml(p.company)} (${escHtml(p.stock_code)}) · ${p.fiscal_year}年报摘要 (${p.page_count}页)</option>`
    ).join("");
  }
  if (state.pdfs.length) {
    state.currentPdf = state.pdfs[0];
    state.currentPdfPage = 1;
    renderPdfLabPage();
  }
}

function renderPdfInventoryTable() {
  const wrap = document.getElementById("pdfInventoryWrap");
  if (!wrap) return;
  const kw = (document.getElementById("pdfFilterInput")?.value || "").trim().toLowerCase();
  const rows = state.pdfs.filter(p => !kw || p.company.toLowerCase().includes(kw) || p.stock_code.includes(kw) || String(p.fiscal_year).includes(kw));
  const pg = paginateRows("pdf", rows);
  const trs = pg.slice.map(p => {
    const idx = state.pdfs.indexOf(p);
    return `
      <tr style="cursor:pointer;" onclick="jumpToPdfDoc(${idx})">
        <td><button type="button" class="tbl-stock-link">${escHtml(p.company)}</button></td>
        <td class="mono" style="color:var(--text-muted);">${escHtml(p.stock_code)}</td>
        <td class="num-col mono">${p.fiscal_year}</td>
        <td class="num-col">${p.page_count}</td>
        <td class="num-col">${p.size_kb} KB</td>
        <td class="num-col">${p.total_chunks}</td>
        <td class="num-col">${p.table_chunks}</td>
        <td>${p.source_url ? `<a class="ann-title" href="${escHtml(p.source_url)}" target="_blank" rel="noopener noreferrer" onclick="event.stopPropagation()">巨潮原文 ↗</a>` : "本地库"}</td>
      </tr>`;
  }).join("");
  wrap.innerHTML = `
    <table class="fin-table">
      <thead><tr><th>公司</th><th>代码</th><th class="num-col">财年</th><th class="num-col">页数</th><th class="num-col">体积</th><th class="num-col">总切片</th><th class="num-col">表格块</th><th>来源</th></tr></thead>
      <tbody>${trs}</tbody>
    </table>`;
  renderPager("pdf", "pdfPager", pg, [10, 20, 50]);
}

function jumpToPdfDoc(idx) {
  const sel = document.getElementById("pdfDocSelect");
  if (sel) sel.value = String(idx);
  onSelectPdfDoc();
}

function onSelectPdfDoc() {
  state.currentPdf = state.pdfs[Number(document.getElementById("pdfDocSelect").value)];
  state.currentPdfPage = 1;
  renderPdfLabPage();
}

function stepPdfPage(delta) {
  if (!state.currentPdf) return;
  const next = state.currentPdfPage + delta;
  if (next < 1 || next > state.currentPdf.page_count) return;
  state.currentPdfPage = next;
  renderPdfLabPage();
}

async function renderPdfLabPage() {
  const doc = state.currentPdf;
  if (!doc) return;
  const p = state.currentPdfPage;
  document.getElementById("pdfPageIndicator").textContent = `P${p} / ${doc.page_count}`;
  document.getElementById("pdfLabImgBox").innerHTML =
    `<img src="/api/pdfs/render?company=${encodeURIComponent(doc.company)}&fiscal_year=${doc.fiscal_year}&page_num=${p}" alt="官方年报原页" />`;
  const box = document.getElementById("pdfLabChunksBox");
  box.innerHTML = `<div style="color:var(--text-muted);font-size:12.5px;">解析加载中…</div>`;
  const r = await fetch(`/api/pdfs/chunks?company=${encodeURIComponent(doc.company)}&fiscal_year=${doc.fiscal_year}&page_num=${p}`);
  const d = await r.json();
  if (!d.chunks || !d.chunks.length) {
    box.innerHTML = `<div class="chunk-entry" style="color:var(--text-muted)">本页无文本或表格切片。</div>`;
    return;
  }
  box.innerHTML = d.chunks.map((c, idx) => `
    <div class="chunk-entry">
      <div class="chunk-meta">
        <span>#${idx + 1} · ${escHtml(c.section)}</span>
        <span class="chunk-kind">${c.chunk_type === "table" ? "Markdown Table" : "Narrative"}</span>
      </div>
      <div class="prose" style="font-size:13px;">${renderMarkdown(c.content.replace(/^【[^】]+】\s*/, ""))}</div>
    </div>`).join("");
}

async function loadSqlSchema() {
  try {
    const r = await fetch("/api/sql/schema");
    const d = await r.json();
    state.sqlSchema = d;
    const meta = document.getElementById("schemaDialectMeta");
    if (meta) meta.textContent = `${d.dialect} · ${d.tables.length} 张表 · 财年 ${d.min_year || "—"}–${d.max_year || "—"}`;

    const tree = document.getElementById("schemaTree");
    if (tree) {
      tree.innerHTML = (d.tables || []).map(t => `
        <div class="schema-tbl">
          <div class="schema-tbl-head" onclick="setSandboxSql('SELECT * FROM ${escHtml(t.table)} LIMIT 20')">
            <strong>${escHtml(t.table)}</strong>
            <span>${t.row_count} 行</span>
          </div>
          <div class="schema-cols">
            ${(t.columns || []).map(c => `<div class="schema-col"><span>${escHtml(c.name)}</span><em>${escHtml(c.type)}</em></div>`).join("")}
          </div>
        </div>`).join("");
    }

    const latestYr = d.max_year || new Date().getFullYear() - 1;
    const sampleComp = state.companies[0]?.company_name || "";
    const chips = [
      { label: `${latestYr} 净利排行`, sql: `SELECT company_name, fiscal_year, revenue_yi, net_profit_yi, gross_margin_pct, roe_pct FROM financial_annual_metrics WHERE fiscal_year = ${latestYr} ORDER BY net_profit_yi DESC` },
      { label: `${latestYr} 研发强度`, sql: `SELECT company_name, rd_expense_yi, rd_ratio_pct FROM financial_annual_metrics WHERE fiscal_year = ${latestYr} ORDER BY rd_ratio_pct DESC` },
      { label: `累计现金流与均毛利`, sql: `SELECT company_name, ROUND(AVG(gross_margin_pct), 2) AS avg_gm, ROUND(SUM(operating_cashflow_yi), 2) AS total_ocf FROM financial_annual_metrics GROUP BY company_name ORDER BY total_ocf DESC` },
      { label: `攻击拦截: DROP TABLE`, sql: `DROP TABLE financial_annual_metrics;`, danger: true },
      ...(sampleComp ? [{ label: `攻击拦截: UPDATE ${sampleComp}`, sql: `UPDATE financial_annual_metrics SET net_profit_yi = 9999 WHERE company_name = '${sampleComp}'`, danger: true }] : []),
    ];
    const chipBox = document.getElementById("sqlDynamicChips");
    if (chipBox) {
      chipBox.innerHTML = chips.map(c => `
        <button type="button" class="mini-chip ${c.danger ? "danger" : ""}" onclick='setSandboxSql(${JSON.stringify(c.sql)})'>${escHtml(c.label)}</button>`).join("");
    }
    const ta = document.getElementById("sqlSandboxInput");
    if (ta && !ta.value.trim()) ta.value = chips[0].sql;
  } catch (_) {}
}

function setSandboxSql(sql) {
  document.getElementById("sqlSandboxInput").value = sql;
  runSqlSandbox();
}

async function runSqlSandbox() {
  const sql = document.getElementById("sqlSandboxInput").value;
  const statusEl = document.getElementById("sqlSandboxStatus");
  const resWrap = document.getElementById("sqlSandboxResult");
  const r = await fetch("/api/sql/execute", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ sql }),
  });
  const d = await r.json();
  if (!d.success) {
    statusEl.innerHTML = `<div class="status-banner err">${SVG.shield}<span>${d.guardrail_passed ? "SQL 执行报错" : "AST 只读安全护栏已拦截"}：${escHtml(d.error)}（${d.latency_ms}ms）</span></div>`;
    resWrap.style.display = "none";
    return;
  }
  statusEl.innerHTML = `<div class="status-banner ok">${SVG.check}<span>只读校验通过 · 返回 ${d.row_count} 行 · ${d.latency_ms}ms · <code class="mono">${escHtml(d.sql)}</code></span></div>`;
  const th = d.columns.map(c => `<th>${escHtml(c)}</th>`).join("");
  const trs = d.rows.map(row => `<tr>${d.columns.map(c => `<td>${escHtml(row[c] ?? "—")}</td>`).join("")}</tr>`).join("");
  resWrap.innerHTML = `<table class="fin-table"><thead><tr>${th}</tr></thead><tbody>${trs}</tbody></table>`;
  resWrap.style.display = "block";
}

async function loadGlobalAnnouncements() {
  const box = document.getElementById("globalAnnList");
  if (!box) return;
  const kw = (document.getElementById("globalAnnKw")?.value || "").trim();
  const cat = (document.getElementById("globalAnnCat")?.value || "").trim();
  box.innerHTML = `<div style="padding:12px;color:var(--text-muted);font-size:12.5px;">正在拉取全市场实时公告…</div>`;
  try {
    const r = await fetch(`/api/market/announcements?keyword=${encodeURIComponent(kw)}&category=${encodeURIComponent(cat)}&page_size=25`);
    const d = await r.json();
    const items = d.items || [];
    if (!items.length) {
      box.innerHTML = `<div style="padding:12px;color:var(--text-muted);font-size:12.5px;">当前筛选条件下暂无公告。</div>`;
      return;
    }
    box.innerHTML = items.map(a => `
      <div class="ann-row">
        <div class="ann-left">
          <span class="ann-date mono">${escHtml(a.publish_date || "")}</span>
          <button type="button" class="ann-stock-btn" onclick="openStockTerminal('${escHtml(a.stock_code)}','${escHtml(a.company_name)}')">${escHtml(a.company_name || a.stock_code)} <code class="mono" style="color:var(--text-muted)">${escHtml(a.stock_code)}</code></button>
          <span class="ann-cat ${["定期报告", "分红回购", "业绩预告"].includes(a.category) ? "core" : ""}">${escHtml(a.category || "公告")}</span>
          <a class="ann-title" href="${escHtml(a.pdf_url || "#")}" target="_blank" rel="noopener noreferrer" title="${escHtml(a.title)}">${escHtml(a.title)}</a>
        </div>
        <a class="ann-stock-btn" href="${escHtml(a.pdf_url || "#")}" target="_blank" rel="noopener noreferrer">详情 ↗</a>
      </div>`).join("");
  } catch (err) {
    box.innerHTML = `<div style="padding:12px;color:var(--semantic-down);font-size:12.5px;">公告拉取失败：${escHtml(err.message)}</div>`;
  }
}

async function loadIngestJobs() {
  const wrap = document.getElementById("ingestJobsWrap");
  if (!wrap) return;
  try {
    const r = await fetch("/api/companies/ingest");
    const d = await r.json();
    const jobs = d.jobs || [];
    if (!jobs.length) {
      wrap.innerHTML = `<div style="padding:14px;color:var(--text-muted);font-size:12.5px;">当前会话暂无异步入库任务，点击右上角「+ 提交入库任务」可随时接入新公司或补充新财年。</div>`;
      return;
    }
    const trs = jobs.map(j => `
      <tr>
        <td class="mono">${escHtml(j.job_id || "")}</td>
        <td class="mono">${escHtml(j.stock_code || "")}</td>
        <td>${escHtml((j.years || []).join(", "))}</td>
        <td><span class="job-status ${escHtml(j.status || "pending")}">${escHtml(j.status || "pending")}</span></td>
        <td class="num-col mono">${j.progress_pct ?? 0}%</td>
        <td style="white-space:normal;color:var(--text-secondary);">${escHtml(j.message || "")}</td>
      </tr>`).join("");
    wrap.innerHTML = `
      <table class="fin-table">
        <thead><tr><th>任务 ID</th><th>代码</th><th>目标财年</th><th>状态</th><th class="num-col">进度</th><th>执行日志</th></tr></thead>
        <tbody>${trs}</tbody>
      </table>`;
  } catch (_) {}
}

// ==================== VIEW 5: 100% DYNAMIC EVAL LAB ====================

let _evalPollTimer = null;

async function loadEvalData() {
  const [sumR, dsR, jobR] = await Promise.all([
    fetch("/api/eval/summary"),
    fetch("/api/eval/dataset"),
    fetch("/api/eval/run").catch(() => null),
  ]);
  state.evalSummary = await sumR.json();
  state.evalDataset = (await dsR.json()).items || [];
  state.evalBadCaseRound = "";
  populateEvalCategoryFilter();
  renderEvalView();
  renderEvalDatasetTable();
  if (jobR && jobR.ok) {
    const jd = await jobR.json();
    if (jd.job && jd.job.status === "running") {
      showEvalProgress(jd.job);
      pollEvalJob(jd.job.job_id);
    }
  }
}

function showEvalProgress(job) {
  const panel = document.getElementById("evalProgressPanel");
  const msg = document.getElementById("evalProgressMsg");
  const pct = document.getElementById("evalProgressPct");
  const fill = document.getElementById("evalProgressFill");
  const btn = document.getElementById("evalRunBtn");
  if (!panel) return;
  panel.style.display = "flex";
  if (msg) msg.textContent = job.message || job.status;
  if (pct) pct.textContent = `${job.progress_pct ?? 0}%`;
  if (fill) {
    fill.style.width = `${job.progress_pct ?? 0}%`;
    fill.style.background = job.status === "failed" ? "var(--semantic-down)" : (job.status === "completed" ? "var(--semantic-up)" : "var(--text-primary)");
  }
  if (btn) {
    btn.disabled = job.status === "running";
    btn.textContent = job.status === "running" ? "测评运行中…" : "重新测评";
  }
}

function pollEvalJob(jobId) {
  if (_evalPollTimer) clearInterval(_evalPollTimer);
  const tick = async () => {
    try {
      const r = await fetch(`/api/eval/run/${encodeURIComponent(jobId)}`);
      if (!r.ok) return;
      const job = await r.json();
      showEvalProgress(job);
      if (job.status === "completed") {
        clearInterval(_evalPollTimer);
        _evalPollTimer = null;
        if (job.report && job.report.summary) {
          state.evalSummary = job.report;
          state.evalBadCaseRound = "";
          renderEvalView();
          renderEvalDatasetTable();
        } else {
          await loadEvalData();
        }
      } else if (job.status === "failed") {
        clearInterval(_evalPollTimer);
        _evalPollTimer = null;
      }
    } catch (_) {}
  };
  _evalPollTimer = setInterval(tick, 1200);
}

async function startEvalRun() {
  const suite = document.getElementById("evalSuiteSel")?.value || "smoke";
  const engine = document.getElementById("evalEngineSel")?.value || "grounded_local";
  const btn = document.getElementById("evalRunBtn");
  if (btn) { btn.disabled = true; btn.textContent = "启动中…"; }
  try {
    const r = await fetch("/api/eval/run", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ suite, engine }),
    });
    const d = await r.json();
    if (!r.ok) {
      showEvalProgress({ status: "failed", progress_pct: 0, message: d.detail || "启动失败" });
      return;
    }
    showEvalProgress(d);
    pollEvalJob(d.job_id);
  } catch (err) {
    showEvalProgress({ status: "failed", progress_pct: 0, message: `请求失败：${err.message}` });
  }
}

function populateEvalCategoryFilter() {
  const sel = document.getElementById("evalCatFilter");
  if (!sel) return;
  const counts = {};
  state.evalDataset.forEach(it => { counts[it.category] = (counts[it.category] || 0) + 1; });
  const titleEl = document.getElementById("evalDatasetTitle");
  if (titleEl) titleEl.textContent = `${state.evalDataset.length} 道评测考题明细`;
  sel.innerHTML = `<option value="">全部分类 (${state.evalDataset.length})</option>` +
    Object.entries(counts).map(([k, cnt]) => `<option value="${escHtml(k)}">${escHtml(k)} (${cnt})</option>`).join("");
}

function renderEvalView() {
  const rep = state.evalSummary;
  if (!rep || !rep.summary || !rep.summary.length) return;
  const rounds = rep.summary;
  const corpus = rep.corpus || {};
  document.getElementById("evalMetaLine").textContent =
    `${rep.generated_at} · ${rep.llm_mode} · ${corpus.companies ?? "?"} 家公司 / ${corpus.official_cninfo_pdfs ?? "?"} 份官方 PDF / ${corpus.audited_financial_years ?? "?"} / ${corpus.v2_rag_chunks ?? "?"} 块`;

  document.getElementById("evalKpiGrid").innerHTML = rounds.map((rd, idx) => `
    <div class="kpi-tile">
      <div class="kpi-label">${escHtml(rd.label || rd.round)}</div>
      <div class="kpi-num tabular ${idx === rounds.length - 1 ? "val-up" : ""}">${rd.overall_accuracy_pct}%</div>
      <div class="kpi-foot">${rd.passed} / ${rd.total_questions} · 溯源率 ${rd.citation_rate_pct}% · 均值 ${Math.round(rd.avg_latency_ms)}ms</div>
    </div>`).join("") + `
    <div class="kpi-tile">
      <div class="kpi-label">终轮延迟 P95 / 首字 TTFT</div>
      <div class="kpi-num tabular">${Math.round(rounds[rounds.length - 1].p95_latency_ms)} ms</div>
      <div class="kpi-foot">首字均值 ${Math.round(rounds[rounds.length - 1].avg_ttft_ms || 0)} ms</div>
    </div>`;

  const colors = ["#71717a", "#60a5fa", "#34d399"];
  const legendEl = document.getElementById("evalLegendStrip");
  if (legendEl) {
    legendEl.innerHTML = rounds.map((rd, i) => `<span class="legend-item"><span class="legend-dot" style="background:${colors[i % colors.length]}"></span>R${i + 1} ${escHtml(rd.round)}</span>`).join("");
  }

  const cats = Object.keys(rounds[0].by_category || {});
  const ch = ensureChart("eval", "evalChartBox");
  if (ch) {
    ch.setOption({
      backgroundColor: "transparent",
      tooltip: {
        trigger: "axis",
        axisPointer: { type: "shadow" },
        backgroundColor: "#141418",
        borderColor: "rgba(255,255,255,0.14)",
        textStyle: { color: "#fafafa", fontSize: 12 },
      },
      grid: { left: 48, right: 20, top: 20, bottom: 32 },
      xAxis: {
        type: "category",
        data: cats,
        axisLine: { lineStyle: { color: "rgba(255,255,255,0.1)" } },
        axisLabel: { color: "#d4d4d8", fontSize: 11, fontFamily: "JetBrains Mono, monospace" },
      },
      yAxis: {
        type: "value",
        max: 100,
        splitLine: { lineStyle: { color: "rgba(255,255,255,0.06)" } },
        axisLabel: { color: "#71717a", formatter: "{value}%" },
      },
      series: rounds.map((rd, ri) => ({
        name: `R${ri + 1} ${rd.label}`,
        type: "bar",
        barMaxWidth: 26,
        itemStyle: { color: colors[ri % colors.length], borderRadius: [4, 4, 0, 0] },
        label: { show: true, position: "top", color: "#a1a1aa", fontSize: 10, formatter: p => `${Math.round(p.value)}%` },
        data: cats.map(c => rd.by_category?.[c]?.accuracy_pct ?? 0),
      })),
    }, true);
  }

  renderEvalBadCases();
}

const EVAL_ATTRIBUTION_LABELS = {
  rag_cannot_aggregate_or_missing_year: "纯向量无法聚合/漏年份",
  naive_chunking_table_broken_or_vector_miss: "朴素切片破坏表格/漏召回",
  no_sql_engine_for_exact_metric_or_aggregation: "缺少 SQL 引擎，无法精确聚合",
  rag_retrieval_or_ranking_miss: "年报检索或重排漏命中",
  missing_or_wrong_citation: "缺失或页码溯源错误",
};

function _formatEvalAttribution(attr) {
  const s = String(attr || "");
  if (!s) return "";
  if (EVAL_ATTRIBUTION_LABELS[s]) return EVAL_ATTRIBUTION_LABELS[s];
  if (s.startsWith("dual_engine_miss:missing=")) {
    return `缺失：${s.slice("dual_engine_miss:missing=".length)}`;
  }
  return s;
}

function setEvalStatusFilter(roundKey) {
  state.evalBadCaseRound = roundKey;
  resetPager("eval");
  renderEvalDatasetTable();
}

function renderEvalStatusTabs() {
  const tabsEl = document.getElementById("evalStatusTabs");
  const rep = state.evalSummary;
  if (!tabsEl || !rep) return;
  const rounds = rep.summary || [];
  const total = state.evalDataset.length;
  const items = [
    `<button type="button" class="mini-tab ${!state.evalBadCaseRound ? "active" : ""}" onclick="setEvalStatusFilter('')">全部 (${total})</button>`,
  ];
  rounds.forEach((rd, idx) => {
    const cnt = rep.details?.[rd.round]?.bad_case_count ?? 0;
    items.push(
      `<button type="button" class="mini-tab ${state.evalBadCaseRound === rd.round ? "active" : ""}" onclick="setEvalStatusFilter('${escHtml(rd.round)}')">R${idx + 1} 失分 (${cnt})</button>`
    );
  });
  tabsEl.innerHTML = items.join("");
}

function renderEvalBadCases() {
  renderEvalStatusTabs();
}

function renderEvalDatasetTable() {
  renderEvalStatusTabs();
  const wrap = document.getElementById("evalDatasetTableWrap");
  if (!wrap) return;
  const cat = document.getElementById("evalCatFilter")?.value || "";
  const kw = (document.getElementById("evalSearchInput")?.value || "").trim().toLowerCase();
  const rounds = state.evalSummary?.summary || [];
  const badMaps = rounds.map(rd => {
    const m = new Map();
    (state.evalSummary?.details?.[rd.round]?.bad_cases || []).forEach(b => m.set(b.id, b));
    return m;
  });
  const activeRoundIdx = state.evalBadCaseRound
    ? rounds.findIndex(rd => rd.round === state.evalBadCaseRound)
    : -1;

  const rows = state.evalDataset.filter(item => {
    if (cat && item.category !== cat) return false;
    if (activeRoundIdx >= 0 && !badMaps[activeRoundIdx].has(item.id)) return false;
    if (kw && !String(item.query || "").toLowerCase().includes(kw) && !String(item.id || "").toLowerCase().includes(kw)) return false;
    return true;
  });

  if (!rows.length) {
    wrap.innerHTML = `<div style="padding:18px;color:var(--text-muted);font-size:12.5px;text-align:center;">${activeRoundIdx >= 0 ? "当前轮次无失分题（100% 通过）" : "无匹配考题"}</div>`;
    renderPager("eval", "evalPager", { total: 0 });
    return;
  }

  const pg = paginateRows("eval", rows);
  const trs = pg.slice.map(item => {
    const badges = rounds.map((_, idx) => {
      const ok = !badMaps[idx].has(item.id);
      return `<span class="rd-badge ${ok ? "ok" : "fail"}" title="Round ${idx + 1}: ${ok ? "通过" : "失分"}">${ok ? "✓" : "✗"}</span>`;
    }).join(" ");
    // Show root-cause attribution from active filter round, or the latest round where it failed
    let bc = activeRoundIdx >= 0 ? badMaps[activeRoundIdx].get(item.id) : null;
    if (!bc) {
      for (let idx = rounds.length - 1; idx >= 0; idx--) {
        if (badMaps[idx].has(item.id)) { bc = badMaps[idx].get(item.id); break; }
      }
    }
    const attrText = bc ? _formatEvalAttribution(bc.attribution) : "全部轮次通过";
    const attrStyle = bc ? "color:var(--semantic-down);" : "color:var(--semantic-up);";
    return `
      <tr>
        <td class="mono" style="color:var(--text-primary);font-weight:600;">${escHtml(item.id)}</td>
        <td style="white-space:nowrap;">${badges}</td>
        <td style="white-space:normal;min-width:260px;color:var(--text-prose);">${escHtml(item.query)}</td>
        <td style="white-space:normal;min-width:150px;font-size:12px;${attrStyle}">${escHtml(attrText)}</td>
        <td style="white-space:normal;font-size:12px;color:var(--text-muted);">${escHtml((item.expected_facts || []).map(g => g[0]).join(" / "))}</td>
        <td><button class="ghost-btn" onclick='askPreset(${JSON.stringify(item.query)})'>实测 →</button></td>
      </tr>`;
  }).join("");
  wrap.innerHTML = `<table class="fin-table"><thead><tr><th>ID</th><th>R1 / R2 / R3</th><th>考题内容</th><th>失分归因</th><th>核验锚点</th><th>操作</th></tr></thead><tbody>${trs}</tbody></table>`;
  renderPager("eval", "evalPager", pg, [10, 20, 60]);
}

// ==================== INGEST MODAL & RUNTIME LLM CONFIG ====================

function openIngestModal() {
  closeOverlays();
  document.getElementById("backdrop").classList.add("open");
  document.getElementById("ingestModal").classList.add("open");
}

function quickIngestStock(code) {
  openIngestModal();
  const codeInput = document.getElementById("ingestStockCode");
  const yrInput = document.getElementById("ingestYears");
  if (codeInput) codeInput.value = code;
  if (yrInput) yrInput.value = "";
  submitCompanyIngest();
}

async function submitCompanyIngest() {
  const code = (document.getElementById("ingestStockCode").value || "").trim();
  const yearsRaw = (document.getElementById("ingestYears")?.value || "").trim();
  const statusBox = document.getElementById("ingestStatusBox");
  const barWrap = document.getElementById("ingestProgressWrap");
  const bar = document.getElementById("ingestProgressBar");
  const btn = document.getElementById("ingestSubmitBtn");

  if (!/^\d{6}$/.test(code)) {
    statusBox.style.color = "#f87171";
    statusBox.textContent = "请输入 6 位数字 A 股代码。";
    return;
  }

  const reqPayload = { stock_code: code };
  if (yearsRaw) {
    const parsedYears = yearsRaw.split(/[,，\s]+/).map(s => Number(s.trim())).filter(y => Number.isInteger(y) && y >= 2015 && y <= 2099);
    if (!parsedYears.length) {
      statusBox.style.color = "#f87171";
      statusBox.textContent = "财年格式无效，请填写 4 位年份或留空自动拉取近两年。";
      return;
    }
    reqPayload.years = [...new Set(parsedYears)].sort((a, b) => a - b);
  }

  btn.disabled = true;
  barWrap.style.display = "block";
  bar.style.width = "10%";
  statusBox.style.color = "var(--text-secondary)";
  statusBox.textContent = "正在提交异步入库任务...";

  try {
    const res = await fetch("/api/companies/ingest", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(reqPayload),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "提交失败");

    if (_ingestPollTimer) clearInterval(_ingestPollTimer);
    const poll = async () => {
      const jr = await fetch(`/api/companies/ingest/${data.job_id}`);
      const job = await jr.json();
      bar.style.width = `${job.progress_pct || 0}%`;
      statusBox.textContent = job.message || job.status;
      if (job.status === "completed") {
        clearInterval(_ingestPollTimer);
        btn.disabled = false;
        statusBox.style.color = "#34d399";
        state.metrics = [];
        state.pdfs = [];
        state.sqlSchema = null;
        await Promise.all([loadHealth(), loadHeroScope(), loadAnalyticsData(), loadPdfList(), loadIngestJobs()]);
      } else if (job.status === "failed") {
        clearInterval(_ingestPollTimer);
        btn.disabled = false;
        statusBox.style.color = "#f87171";
      }
    };
    await poll();
    _ingestPollTimer = setInterval(poll, 2000);
  } catch (err) {
    btn.disabled = false;
    statusBox.style.color = "#f87171";
    statusBox.textContent = `提交失败：${err.message}`;
  }
}

function openMemoryDrawer() {
  closeOverlays();
  document.getElementById("backdrop").classList.add("open");
  document.getElementById("memoryDrawer").classList.add("open");
  refreshMemory();
}
function openLlmModal() {
  closeOverlays();
  document.getElementById("backdrop").classList.add("open");
  document.getElementById("llmModal").classList.add("open");
  document.getElementById("llmModalMsg").textContent = "";
}

async function saveLlmSettings() {
  const msg = document.getElementById("llmModalMsg");
  msg.style.color = "var(--text-muted)";
  msg.textContent = "正在更新…";
  try {
    const r = await fetch("/api/settings/llm", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        api_key: document.getElementById("llmApiKey").value,
        base_url: document.getElementById("llmBaseUrl").value,
        model: document.getElementById("llmModel").value,
      }),
    });
    const d = await r.json();
    msg.style.color = "var(--semantic-up)";
    msg.textContent = d.llm_mode === "live_llm" ? `已切换至 ${d.llm_model}` : "已切回本地证据引擎";
    await loadHealth();
    setTimeout(closeOverlays, 600);
  } catch (e) {
    msg.style.color = "var(--semantic-down)";
    msg.textContent = "配置失败：" + e;
  }
}

// ==================== INVESTOR PROFILE & MEMORY SYNC ====================

const PROFILE_CAT_LABELS = {
  watchlist: "重点关注",
  metric_preference: "核心指标",
  risk_profile: "风险风格",
  general: "研究偏好",
};

const PROFILE_PRESETS = [
  {
    key: "defensive",
    title: "防御低负债",
    desc: "低负债 · 稳健自由现金流",
    risk: "偏好稳健防御型标的，注重低资产负债率与盈利稳定性",
    metric: "核心关注指标：经营活动现金流净额、资产负债率与偿债能力",
  },
  {
    key: "dividend",
    title: "高股息红利",
    desc: "分红率 · 持续现金回报",
    risk: "偏好高股息红利价值型标的，注重长期现金分红回报",
    metric: "核心关注指标：现金分红预案、股息率、ROE 与自由现金流",
  },
  {
    key: "growth",
    title: "成长科技",
    desc: "高研发 · 营收与业绩弹性",
    risk: "偏好成长进取型标的，看重行业景气度与长期扩张空间",
    metric: "核心关注指标：营收同比增速、归母净利润增速与研发费用率",
  },
  {
    key: "cashflow",
    title: "现金流优先",
    desc: "净现比 · 真实盈利质量",
    risk: "偏好盈利质量导向，要求利润有扎实现金流支撑",
    metric: "核心关注指标：净现比、经营现金流净额、毛利率与 ROE",
  },
];

function _activeUid() {
  return document.getElementById("userIdInput")?.value.trim() || "analyst_zhao";
}

function renderProfilePresets(facts = []) {
  const grid = document.getElementById("profilePresetGrid");
  if (!grid) return;
  const joined = facts.map(f => String(f.content || "")).join(" ");
  grid.innerHTML = PROFILE_PRESETS.map(p => {
    const isActive = joined.includes(p.risk.slice(0, 8));
    return `
      <button type="button" class="profile-preset ${isActive ? "active" : ""}" onclick="applyStylePreset('${p.key}')">
        <span class="pp-title">${escHtml(p.title)}</span>
        <span class="pp-desc">${escHtml(p.desc)}</span>
      </button>`;
  }).join("");
}

function renderProfileWatchlistChips() {
  const box = document.getElementById("profileWatchlistChips");
  if (!box) return;
  if (!state.watchlist.length) {
    box.innerHTML = `<span class="profile-wl-tip">暂未加自选股，可在「个股终端」点击 ☆ 加自选</span>`;
    return;
  }
  box.innerHTML = state.watchlist.map(w =>
    `<span class="profile-wl-chip">${escHtml(w.company_name || w.stock_code)} <code class="mono" style="color:var(--text-muted)">${escHtml(w.stock_code)}</code></span>`
  ).join("");
}

async function applyStylePreset(key) {
  const preset = PROFILE_PRESETS.find(p => p.key === key);
  if (!preset) return;
  const uid = _activeUid();
  await Promise.all([
    fetch(`/api/memory/${encodeURIComponent(uid)}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ category: "risk_profile", content: preset.risk, slot_key: "ui_risk_profile" }),
    }),
    fetch(`/api/memory/${encodeURIComponent(uid)}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ category: "metric_preference", content: preset.metric, slot_key: "ui_metric_preference" }),
    }),
  ]);
  await refreshMemory();
}

async function syncWatchlistToProfile(silent = false) {
  const msg = document.getElementById("profileSyncMsg");
  if (!state.watchlist.length) {
    if (!silent && msg) msg.textContent = "当前无自选股可同步，请先在「个股终端」加自选。";
    return;
  }
  const uid = _activeUid();
  const names = state.watchlist.map(w => `${w.company_name || w.stock_code}(${w.stock_code})`).join("、");
  try {
    await fetch(`/api/memory/${encodeURIComponent(uid)}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        category: "watchlist",
        content: `用户重点关注自选标的：${names}`,
        slot_key: "ui_watchlist",
      }),
    });
    if (msg) msg.textContent = `已同步 ${state.watchlist.length} 只自选股至 AI 画像。`;
    await refreshMemory();
  } catch (_) {}
}

async function refreshMemory() {
  const uid = _activeUid();
  renderProfileWatchlistChips();
  try {
    const r = await fetch(`/api/memory/${encodeURIComponent(uid)}`);
    const d = await r.json();
    const facts = d.facts || [];
    document.getElementById("memCountTag").textContent = String(facts.length);
    renderProfilePresets(facts);
    const box = document.getElementById("memoryList");
    if (!facts.length) {
      box.innerHTML = `<div style="font-size:12.5px;color:var(--text-muted);line-height:1.6;">暂无偏好。点上方风格预设即可一键启用。</div>`;
      return;
    }
    box.innerHTML = facts.map(f => `
      <div class="mem-row">
        <div>
          <div class="mem-cat">${escHtml(PROFILE_CAT_LABELS[f.category] || f.category)}</div>
          <div style="font-size:12.5px;color:var(--text-primary);line-height:1.5;">${escHtml(f.content)}</div>
        </div>
        <button class="mem-del" onclick="deleteMemoryFact('${escHtml(f.fact_id)}')" aria-label="删除">✕</button>
      </div>`).join("");
  } catch (_) {}
}

async function addMemoryFact() {
  const uid = _activeUid();
  const content = document.getElementById("memTextInput").value.trim();
  if (!content) return;
  await fetch(`/api/memory/${encodeURIComponent(uid)}`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ category: document.getElementById("memCatInput").value, content }),
  });
  document.getElementById("memTextInput").value = "";
  refreshMemory();
}

async function deleteMemoryFact(factId) {
  const uid = _activeUid();
  await fetch(`/api/memory/${encodeURIComponent(uid)}/${encodeURIComponent(factId)}`, { method: "DELETE" });
  refreshMemory();
}

// ==================== PDF DRAWER ====================

async function openPdfDrawer(company, year, page) {
  closeOverlays();
  document.getElementById("backdrop").classList.add("open");
  document.getElementById("pdfDrawer").classList.add("open");
  document.getElementById("drawerTitle").textContent = `${company} · ${year}年年度报告摘要 · 第 ${page} 页`;
  document.getElementById("drawerImgBox").innerHTML =
    `<img src="/api/pdfs/render?company=${encodeURIComponent(company)}&fiscal_year=${year}&page_num=${page}" alt="官方年报原页" />`;
  const box = document.getElementById("drawerChunksBox");
  box.innerHTML = `<div style="font-size:12.5px;color:var(--text-muted)">加载解析分块…</div>`;
  try {
    const r = await fetch(`/api/pdfs/chunks?company=${encodeURIComponent(company)}&fiscal_year=${year}&page_num=${page}`);
    const d = await r.json();
    if (!d.chunks || !d.chunks.length) {
      box.innerHTML = `<div style="font-size:12.5px;color:var(--text-muted)">本页无额外解析文本。</div>`;
      return;
    }
    box.innerHTML = d.chunks.map((c, idx) => `
      <div class="chunk-entry">
        <div class="chunk-meta">
          <span>#${idx + 1} · ${escHtml(c.section)}</span>
          <span class="chunk-kind">${c.chunk_type === "table" ? "Markdown Table" : "Narrative"}</span>
        </div>
        <div class="prose" style="font-size:13px;">${renderMarkdown(c.content.replace(/^【[^】]+】\s*/, ""))}</div>
      </div>`).join("");
  } catch (e) {
    box.innerHTML = `<div style="color:var(--semantic-down)">加载失败：${escHtml(e)}</div>`;
  }
}

// ==================== MARKDOWN & RESEARCH THREAD ====================

function formatTraceStep(payload) {
  const nodeNames = {
    memory_recall: "记忆召回",
    planner: "任务规划",
    sql_researcher: "只读 SQL 查数",
    rag_researcher: "年报混合检索",
    live_researcher: "全市场实时行情与财报",
    parallel_research: "并行子代理汇合",
    evidence_verifier: "证据与步数核验",
    synthesizer: "研报综合生成",
  };
  const label = nodeNames[payload.node] || payload.node;
  const det = String(payload.detail || "");
  let desc = det;
  if (payload.node === "memory_recall") {
    desc = `召回 ${det.match(/recalled=(\d+)/)?.[1] || "0"} 条长期偏好 · ${det.match(/history_msgs=(\d+)/)?.[1] || "0"} 条历史消息`;
  } else if (payload.node === "planner") {
    const intentMap = { sql_only: "SQL 精确查数", rag_only: "年报混合检索", hybrid_research: "并行双引擎", live_market: "全市场实时投研", out_of_scope: "边界护栏拦截" };
    const intent = intentMap[det.match(/intent=([a-z_]+)/)?.[1]] || "安全护栏";
    const comps = (det.match(/companies=\[([^\]]*)\]/)?.[1] || det.match(/live_companies=\[([^\]]*)\]/)?.[1] || "").replace(/'/g, "");
    desc = comps ? `${intent} · 目标：${comps}` : intent;
  } else if (payload.node === "live_researcher") {
    desc = `实时行情 ${det.match(/quotes=(\d+)/)?.[1] || "0"} 只 · 多年度财报 ${det.match(/fins=(\d+)/)?.[1] || "0"} 条 + 巨潮公告`;
  } else if (payload.node === "sql_researcher") {
    desc = `${det.includes("guardrail=True") ? "AST 护栏通过" : "护栏拦截"} · 返回 ${det.match(/rows=(\d+)/)?.[1] || "0"} 条`;
  } else if (payload.node === "rag_researcher") {
    desc = `命中 ${det.match(/hits=(\d+)/)?.[1] || "0"} 段年报`;
  } else if (payload.node === "parallel_research") {
    desc = `并发完成 SQL ${det.match(/sql_rows=(\d+)/)?.[1] || "0"} 条与年报 ${det.match(/rag_hits=(\d+)/)?.[1] || "0"} 段`;
  } else if (payload.node === "evidence_verifier") {
    desc = `核验 ${det.match(/verified_rag=(\d+)/)?.[1] || "0"} 段年报依据`;
  } else if (payload.node === "synthesizer") {
    desc = det.includes("live_llm") ? "在线大模型深度撰写完成" : (det.includes("guardrail") ? "安全边界拒答" : "本地结构化证据综合完成");
  }
  return { label, desc };
}

function cleanExcerptPreview(raw) {
  let s = String(raw || "").replace(/^【[^】]+】\s*/, "");
  s = s.replace(/^\s*\|?[\s:|-]+\|?\s*$/gm, "").replace(/\|/g, " · ").replace(/\s+/g, " ").trim();
  return s.slice(0, 160) + (s.length > 160 ? "…" : "");
}

function inlineFormat(s) {
  const codeTokens = [];
  let out = escHtml(s).replace(/`([^`\n]+)`/g, (_, code) => {
    const idx = codeTokens.length;
    codeTokens.push(`<code>${code}</code>`);
    return `\u0000CODE${idx}\u0000`;
  });
  out = out
    .replace(/\*\*([^*\n]+?)\*\*/g, "<strong>$1</strong>")
    .replace(/__([^_\n]+?)__/g, "<strong>$1</strong>")
    .replace(/~~([^~\n]+?)~~/g, "<del>$1</del>")
    .replace(/(^|[^*])\*([^*\n]+?)\*(?!\*)/g, "$1<em>$2</em>");
  out = out.replace(
    /\[([^\[\]\s]+)\s+(\d{4})年报\s+P(\d+)\]([。，；：！？、.,;:]?)/g,
    (_, comp, yr, pg, punct) =>
      `<span class="cite-keep"><button type="button" class="inline-cite" onclick="openPdfDrawer('${comp}', ${yr}, ${pg})">${SVG.doc}<span>${comp} ${yr}年报 P${pg}</span></button>${punct || ""}</span>`
  );
  out = out.replace(
    /\[财务数据库:([^\]]+)\]([。，；：！？、.,;:]?)/g,
    (_, tbl, punct) =>
      `<span class="cite-keep"><span class="inline-cite db">${SVG.db}<span>${tbl.trim()}</span></span>${punct || ""}</span>`
  );
  return out.replace(/\u0000CODE(\d+)\u0000/g, (_, i) => codeTokens[Number(i)] || "");
}

function _splitTableRow(line) {
  return line.trim().replace(/^\|/, "").replace(/\|$/, "").split("|").map(c => c.trim());
}
function _isTableSep(line) {
  const t = line.trim();
  if (!t.includes("|")) return false;
  const cells = _splitTableRow(t);
  return cells.length > 0 && cells.every(c => /^:?-{3,}:?$/.test(c));
}

function renderMarkdown(md) {
  const lines = String(md || "").replace(/\r\n/g, "\n").replace(/\r/g, "\n").split("\n");
  let html = "";
  let i = 0;
  while (i < lines.length) {
    const line = lines[i].trim();
    if (!line) { i++; continue; }
    const fence = line.match(/^```([\w-]*)$/);
    if (fence) {
      const lang = escHtml(fence[1] || "");
      const codeLines = [];
      i++;
      while (i < lines.length && !lines[i].trim().startsWith("```")) { codeLines.push(lines[i]); i++; }
      if (i < lines.length && lines[i].trim().startsWith("```")) i++;
      html += `<div class="md-code-block">${lang ? `<div class="md-code-lang">${lang}</div>` : ""}<pre><code>${escHtml(codeLines.join("\n"))}</code></pre></div>`;
      continue;
    }
    if (line.includes("|") && i + 1 < lines.length && _isTableSep(lines[i + 1])) {
      const headers = _splitTableRow(line);
      i += 2;
      let rowsHtml = "";
      while (i < lines.length) {
        const rl = lines[i].trim();
        if (!rl || !rl.includes("|") || /^#{1,4}\s+/.test(rl) || /^```/.test(rl)) break;
        const cols = _splitTableRow(rl);
        rowsHtml += "<tr>" + headers.map((h, idx) => {
          const c = cols[idx] ?? "";
          const isNum = idx >= 1 && /^-?[\d.,]+[%x倍]?$/.test(c.replace(/\*\*/g, "").trim());
          const classes = [];
          if (isNum) classes.push("num-col");
          if (h.includes("同比")) {
            const num = parseFloat(c.replace(/\*\*/g, ""));
            if (!isNaN(num)) classes.push(num > 0 ? "val-up" : (num < 0 ? "val-down" : ""));
          }
          return `<td class="${classes.join(" ")}">${inlineFormat(c)}</td>`;
        }).join("") + "</tr>";
        i++;
      }
      const thHtml = headers.map((h, idx) => `<th class="${idx >= 1 && (h.includes("亿") || h.includes("%") || h.includes("财年") || h.includes("元") || /^20\d{2}/.test(h)) ? "num-col" : ""}">${inlineFormat(h)}</th>`).join("");
      html += `<div class="table-wrap"><table><thead><tr>${thHtml}</tr></thead><tbody>${rowsHtml}</tbody></table></div>`;
      continue;
    }
    const hMatch = line.match(/^(#{1,4})\s+(.+)$/);
    if (hMatch) { html += `<h${hMatch[1].length}>${inlineFormat(hMatch[2])}</h${hMatch[1].length}>`; i++; continue; }
    if (/^([-*_])\1{2,}$/.test(line)) { html += `<hr class="md-hr"/>`; i++; continue; }
    if (line.startsWith("> ")) {
      const qLines = [];
      while (i < lines.length && lines[i].trim().startsWith("> ")) { qLines.push(lines[i].trim().slice(2)); i++; }
      html += `<blockquote>${qLines.map(inlineFormat).join("<br/>")}</blockquote>`;
      continue;
    }
    if (/^[-*+•]\s+/.test(line)) {
      const items = [];
      while (i < lines.length && /^[-*+•]\s+/.test(lines[i].trim())) { items.push(`<li>${inlineFormat(lines[i].trim().replace(/^[-*+•]\s+/, ""))}</li>`); i++; }
      html += `<ul>${items.join("")}</ul>`;
      continue;
    }
    if (/^\d+[.)]\s+/.test(line)) {
      const items = [];
      while (i < lines.length && /^\d+[.)]\s+/.test(lines[i].trim())) { items.push(`<li>${inlineFormat(lines[i].trim().replace(/^\d+[.)]\s+/, ""))}</li>`); i++; }
      html += `<ol>${items.join("")}</ol>`;
      continue;
    }
    html += `<p>${inlineFormat(line)}</p>`;
    i++;
  }
  return html;
}

function resetThread() {
  state.activeThreadId = null;
  state.sessionId = "web-" + Math.random().toString(36).slice(2, 10);
  const container = document.getElementById("threadContainer");
  container.innerHTML = "";
  container.style.display = "none";
  document.getElementById("heroStage").style.display = "flex";
  renderThreadHistory();
}

function askPreset(text) {
  switchView("research");
  document.getElementById("queryInput").value = text;
  sendQuery();
}

function _renderCitationChipsHtml(citations, sqlRowCount = 0) {
  return (citations || []).map(c => {
    if (c.source_type === "annual_report" && c.company && c.fiscal_year && c.page_num) {
      return `<button type="button" class="source-chip" onclick="openPdfDrawer('${escHtml(c.company)}', ${c.fiscal_year}, ${c.page_num})"><span class="source-dot"></span>${escHtml(c.company)} ${c.fiscal_year}年报 · P${c.page_num}</button>`;
    }
    if (c.source_type === "live_market") {
      return c.url
        ? `<a class="source-chip live" href="${escHtml(c.url)}" target="_blank" rel="noopener noreferrer"><span class="source-dot live"></span>${escHtml(String(c.label || "").replace(/^\[|\]$/g, ""))}</a>`
        : `<span class="source-chip live"><span class="source-dot live"></span>${escHtml(String(c.label || "").replace(/^\[|\]$/g, ""))}</span>`;
    }
    return `<span class="source-chip db"><span class="source-dot db"></span>审计财务库${sqlRowCount ? ` · ${sqlRowCount}条` : ""}</span>`;
  }).join("");
}

function renderStaticTurn(container, t) {
  const turn = document.createElement("article");
  turn.className = "turn-block";
  const traceHtml = (t.traces || []).map(tr => {
    const { label, desc } = formatTraceStep(tr);
    return `<div class="stepper-item ${tr.node === "parallel_research" ? "highlight" : ""}"><div><span class="stepper-name">${escHtml(label)}</span><span class="stepper-det">${escHtml(desc)}</span></div><span class="stepper-ms">${tr.latency_ms ?? 0}ms</span></div>`;
  }).join("");
  const citHtml = _renderCitationChipsHtml(t.citations || [], t.sqlRows || 0);
  turn.innerHTML = `
    <h2 class="turn-question">${escHtml(t.question)}</h2>
    <div class="trace-disclosure">
      <button type="button" class="trace-toggle" onclick="this.parentElement.classList.toggle('open')">
        <span class="trace-summary-left"><span class="trace-ok-dot"></span><span class="trace-summary-text">${escHtml(t.summary || "历史投研记录")}</span></span>
        ${SVG.chevron}
      </button>
      <div class="trace-drawer-body">
        ${traceHtml ? `<div class="stepper-list">${traceHtml}</div>` : ""}
        <div class="sql-slot">${t.sql ? `<div class="sql-code-block">${escHtml(t.sql)}</div>` : ""}</div>
      </div>
    </div>
    ${citHtml ? `<div class="source-strip">${citHtml}</div>` : ""}
    <div class="prose">${renderMarkdown(t.answer || "")}</div>`;
  container.appendChild(turn);
}

async function sendQuery() {
  const input = document.getElementById("queryInput");
  const btn = document.getElementById("sendBtn");
  const q = input.value.trim();
  if (!q) return;

  document.getElementById("heroStage").style.display = "none";
  const container = document.getElementById("threadContainer");
  container.style.display = "flex";

  const scroll = document.getElementById("threadScroll");
  const turn = document.createElement("article");
  turn.className = "turn-block";

  const qEl = document.createElement("h2");
  qEl.className = "turn-question";
  qEl.textContent = q;

  const disclosure = document.createElement("div");
  disclosure.className = "trace-disclosure";
  disclosure.innerHTML = `
    <button type="button" class="trace-toggle" onclick="this.parentElement.classList.toggle('open')">
      <span class="trace-summary-left"><span class="trace-ok-dot"></span><span class="trace-summary-text">正在规划 LangGraph 检索路径…</span><span class="trace-summary-meta"></span></span>
      ${SVG.chevron}
    </button>
    <div class="trace-drawer-body"><div class="stepper-list"></div><div class="sql-slot"></div></div>`;

  const sourceStrip = document.createElement("div");
  sourceStrip.className = "source-strip";
  sourceStrip.style.display = "none";

  const prose = document.createElement("div");
  prose.className = "prose";
  prose.innerHTML = `<p style="color:var(--text-muted)">正在检索全市场行情、审计财务库与官方年报摘要…</p>`;

  const turnActions = document.createElement("div");
  turnActions.className = "turn-actions";
  turnActions.style.display = "none";

  const followupStrip = document.createElement("div");
  followupStrip.className = "followup-strip";
  followupStrip.style.display = "none";

  turn.appendChild(qEl);
  turn.appendChild(disclosure);
  turn.appendChild(sourceStrip);
  turn.appendChild(prose);
  turn.appendChild(turnActions);
  turn.appendChild(followupStrip);
  container.appendChild(turn);
  scroll.scrollTop = scroll.scrollHeight;

  const summaryText = disclosure.querySelector(".trace-summary-text");
  const summaryMeta = disclosure.querySelector(".trace-summary-meta");
  const statusDot = disclosure.querySelector(".trace-ok-dot");
  const stepperList = disclosure.querySelector(".stepper-list");
  const sqlSlot = disclosure.querySelector(".sql-slot");

  input.value = "";
  btn.disabled = true;

  try {
    const resp = await fetch("/api/chat/stream", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        query: q,
        session_id: state.sessionId,
        user_id: document.getElementById("userIdInput").value.trim() || "analyst_zhao",
        mode: state.mode,
        use_cache: false,
      }),
    });
    if (!resp.ok || !resp.body) throw new Error(`HTTP ${resp.status}`);

    const reader = resp.body.getReader();
    const decoder = new TextDecoder("utf-8");
    let buffer = "";
    let answerText = "";
    let curEvent = "message";
    let sqlRowCount = 0;
    let pdfCitCount = 0;
    let liveCompanies = [];
    let lastSqlText = "";
    const turnTraces = [];
    let turnCitations = [];

    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      const lines = buffer.split(/\r?\n/);
      buffer = lines.pop() || "";

      for (const line of lines) {
        if (line.startsWith("event:")) curEvent = line.slice(6).trim();
        else if (line.startsWith("data:")) {
          const raw = line.slice(5).trim();
          if (!raw) continue;
          const payload = JSON.parse(raw);

          if (curEvent === "plan") {
            liveCompanies = Array.isArray(payload.live_companies) ? payload.live_companies : [];
          } else if (curEvent === "trace") {
            turnTraces.push(payload);
            const { label, desc } = formatTraceStep(payload);
            const stepHtml = `<div class="stepper-item ${payload.node === "parallel_research" ? "highlight" : ""}"><div><span class="stepper-name">${escHtml(label)}</span><span class="stepper-det">${escHtml(desc)}</span></div><span class="stepper-ms">${payload.latency_ms}ms</span></div>`;
            stepperList.innerHTML += stepHtml;
          } else if (curEvent === "sql") {
            sqlRowCount = payload.row_count || 0;
            lastSqlText = payload.sql || "";
            const sqlHtml = `<div class="sql-audit-meta"><strong>${payload.guardrail_passed ? "只读 AST 护栏通过" : "护栏已拦截"} · 返回 ${payload.row_count} 行</strong><span class="mono">${payload.latency_ms}ms</span></div><div class="sql-code-block">${escHtml(payload.sql)}</div>`;
            sqlSlot.innerHTML = sqlHtml;
          } else if (curEvent === "citations" && payload.length) {
            turnCitations = payload;
            sourceStrip.style.display = "flex";
            pdfCitCount = payload.filter(c => c.source_type === "annual_report").length;
            sourceStrip.innerHTML = _renderCitationChipsHtml(payload, sqlRowCount);
          } else if (curEvent === "error") {
            statusDot.classList.add("guard");
            prose.innerHTML = `<p style="color:var(--semantic-down)">${escHtml(payload.message || "流式生成异常")}</p>`;
          } else if (curEvent === "token") {
            answerText += payload.delta;
            prose.innerHTML = renderMarkdown(answerText);
            scroll.scrollTop = scroll.scrollHeight;
          } else if (curEvent === "done") {
            const intentMap = {
              sql_only: "只读 SQL 精确查数完成",
              rag_only: "年报混合检索与重排完成",
              hybrid_research: "并行双引擎研究完成",
              live_market: "全市场实时行情与财报投研完成",
              out_of_scope: "安全与防幻觉护栏已拦截",
            };
            if (payload.intent === "out_of_scope") statusDot.classList.add("guard");
            const summaryStr = intentMap[payload.intent] || payload.intent;
            summaryText.textContent = summaryStr;
            summaryMeta.textContent = [
              sqlRowCount ? `SQL ${sqlRowCount}行` : "",
              pdfCitCount ? `年报 ${pdfCitCount}页` : "",
              liveCompanies.length ? `实时 ${liveCompanies.length}股` : "",
              Array.isArray(payload.recalled_memories) && payload.recalled_memories.length ? `已按画像分析` : "",
              `${payload.steps_used}步`,
              `${payload.total_latency_ms}ms`,
            ].filter(Boolean).join(" · ");

            if (answerText && payload.intent !== "out_of_scope") {
              const btns = [`<button type="button" class="turn-action-btn" data-export="1">导出研报 (.md)</button>`];
              const localCodes = new Set(state.companies.map(c => c.stock_code));
              for (const lc of liveCompanies) {
                btns.push(`<button type="button" class="turn-action-btn" onclick="openStockTerminal('${escHtml(lc.stock_code)}','${escHtml(lc.company_name || lc.stock_code)}')">查看 ${escHtml(lc.company_name || lc.stock_code)} K 线终端 →</button>`);
                if (lc.stock_code && !localCodes.has(lc.stock_code)) {
                  btns.push(`<button type="button" class="turn-action-btn accent" onclick="quickIngestStock('${escHtml(lc.stock_code)}')">+ 一键深度入库</button>`);
                }
              }
              turnActions.innerHTML = btns.join("");
              turnActions.style.display = "flex";
              const expBtn = turnActions.querySelector("[data-export]");
              if (expBtn) expBtn.addEventListener("click", () => exportResearchMemo(q, answerText, lastSqlText));

              // Dynamic Follow-up Chips
              const target = liveCompanies[0];
              const fqs = target
                ? [
                    `继续拆解 ${target.company_name} 的资产负债率、偿债能力与潜在风险`,
                    `将 ${target.company_name} 与行业核心竞争对手做估值与 ROE 对比`,
                  ]
                : [
                    `进一步分析现金流质量与净现比变化趋势`,
                    `汇总上述标的近期的核心催化剂与主要风险点`,
                  ];
              followupStrip.innerHTML = fqs.map(fq => `<button type="button" class="followup-chip" onclick='askPreset(${JSON.stringify(fq)})'>${escHtml(fq)} →</button>`).join("");
              followupStrip.style.display = "flex";

              upsertThreadTurn({ question: q, answer: answerText, summary: summaryStr, sql: lastSqlText, sqlRows: sqlRowCount, traces: turnTraces, citations: turnCitations });
            }
            refreshMemory();
          }
        }
      }
    }
  } catch (err) {
    prose.innerHTML = `<p style="color:var(--semantic-down)">请求失败：${escHtml(err)}</p>`;
  } finally {
    btn.disabled = false;
  }
}

function exportResearchMemo(question, markdownBody, sqlText) {
  const ts = new Date().toISOString().slice(0, 19).replace("T", " ");
  let md = `# FinSight 投研备忘录\n\n- **生成时间**：${ts}\n- **研究问题**：${question}\n\n---\n\n${markdownBody}\n`;
  if (sqlText) md += `\n---\n\n### 附录：只读审计 SQL\n\`\`\`sql\n${sqlText}\n\`\`\`\n`;
  const blob = new Blob(["\uFEFF" + md], { type: "text/markdown;charset=utf-8;" });
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = `finsight_memo_${Date.now()}.md`;
  a.click();
}

// ==================== BOOTSTRAP ====================
loadLocalPrefs();
loadHealth();
loadHeroScope();
refreshMarketOverview(false);
refreshMemory();
