/* FinSight · Obsidian Minimal Controller */

const state = {
  sessionId: "web-" + Math.random().toString(36).slice(2, 10),
  mode: "dual_engine",
  companies: [],
  metrics: [],
  quotes: {},
  pdfs: [],
  currentPdf: null,
  currentPdfPage: 1,
  evalSummary: null,
  evalDataset: [],
  sortKey: "revenue_yi",
  sortAsc: false,
  lastRun: { traces: [], sql: null, citations: [] },
};

let _trendChart = null;
let _barChart = null;
let _chartResizeObserver = null;
let _chartResizeRaf = null;
let _searchDebounceTimer = null;
let _searchItems = [];

const COMP_COLORS = {
  "贵州茅台": "#f87171",
  "宁德时代": "#34d399",
  "比亚迪": "#60a5fa",
  "美的集团": "#c084fc",
  "科大讯飞": "#fbbf24",
  "恒瑞医药": "#22d3ee",
};

const FALLBACK_COLORS = ["#f472b6", "#a3e635", "#fb923c", "#818cf8", "#2dd4bf", "#e879f9"];

function getCompanyColor(name, idx = 0) {
  if (COMP_COLORS[name]) return COMP_COLORS[name];
  let hash = idx;
  for (const ch of String(name || "")) hash = (hash * 31 + ch.charCodeAt(0)) % FALLBACK_COLORS.length;
  return FALLBACK_COLORS[Math.abs(hash) % FALLBACK_COLORS.length];
}

const VIEW_TITLES = {
  research: "智能投研",
  analytics: "数据看板",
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

// ==================== NAVIGATION & OVERLAYS ====================

function switchView(view) {
  document.querySelectorAll(".view-pane").forEach(el => el.classList.remove("active"));
  document.getElementById(`view-${view}`).classList.add("active");
  document.querySelectorAll(".nav-btn").forEach(b => b.classList.toggle("active", b.dataset.view === view));
  document.getElementById("topPageTitle").textContent = VIEW_TITLES[view] || "FinSight";

  if (view === "analytics") {
    if (!state.metrics.length) loadAnalyticsData();
    else requestAnimationFrame(() => { _trendChart && _trendChart.resize(); _barChart && _barChart.resize(); });
  }
  if (view === "pdflab" && !state.pdfs.length) loadPdfList();
  if (view === "evallab" && !state.evalSummary) loadEvalData();
}

function setMode(mode) {
  state.mode = mode;
  document.querySelectorAll(".seg-btn").forEach(b => b.classList.toggle("active", b.dataset.mode === mode));
}

function toggleSidebar() {
  document.querySelector(".app-shell").classList.toggle("sidebar-collapsed");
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

function closeOverlays() {
  document.getElementById("backdrop").classList.remove("open");
  document.getElementById("pdfDrawer").classList.remove("open");
  document.getElementById("inspectorDrawer").classList.remove("open");
  document.getElementById("memoryDrawer").classList.remove("open");
  document.getElementById("llmModal").classList.remove("open");
  const stockDrawer = document.getElementById("stockDrawer");
  if (stockDrawer) stockDrawer.classList.remove("open");
  const ingestModal = document.getElementById("ingestModal");
  if (ingestModal) ingestModal.classList.remove("open");
}

// ==================== GLOBAL 6,000+ A-SHARE SEARCH & LIVE SNAPSHOT DRAWER ====================

function onStockSearchInput(raw) {
  const q = String(raw || "").trim();
  const drop = document.getElementById("stockSearchDrop");
  if (!drop) return;
  if (!q) {
    _searchItems = [];
    drop.classList.remove("open");
    drop.innerHTML = "";
    return;
  }
  if (_searchDebounceTimer) clearTimeout(_searchDebounceTimer);
  _searchDebounceTimer = setTimeout(async () => {
    try {
      const r = await fetch(`/api/market/search?q=${encodeURIComponent(q)}&limit=8`);
      const d = await r.json();
      _searchItems = d.items || [];
      if (!_searchItems.length) {
        drop.innerHTML = `<div class="search-empty">未找到匹配的 A 股标的</div>`;
      } else {
        const localSet = new Set((state.companies || []).map(c => c.stock_code));
        drop.innerHTML = _searchItems.map(item => `
          <button type="button" class="search-item" onclick="selectSearchStock('${escHtml(item.stock_code)}','${escHtml(item.company_name)}')">
            <span class="search-item-main">
              <code class="mono">${escHtml(item.stock_code)}</code>
              <strong>${escHtml(item.company_name)}</strong>
            </span>
            <span class="search-item-meta">${localSet.has(item.stock_code) ? "已入库 · " : ""}${escHtml(item.exchange || "A股")}</span>
          </button>`).join("");
      }
      drop.classList.add("open");
    } catch (_) {}
  }, 150);
}

function onStockSearchKeydown(evt) {
  if (evt.key === "Enter" && _searchItems.length) {
    evt.preventDefault();
    const first = _searchItems[0];
    selectSearchStock(first.stock_code, first.company_name);
  } else if (evt.key === "Escape") {
    const drop = document.getElementById("stockSearchDrop");
    if (drop) drop.classList.remove("open");
  }
}

function selectSearchStock(code, name) {
  const drop = document.getElementById("stockSearchDrop");
  if (drop) drop.classList.remove("open");
  const inp = document.getElementById("globalStockSearch");
  if (inp) inp.value = "";
  openStockDrawer(code, name);
}

async function openStockDrawer(code, name = "") {
  closeOverlays();
  document.getElementById("backdrop").classList.add("open");
  document.getElementById("stockDrawer").classList.add("open");
  document.getElementById("stockDrawerTitle").textContent = name ? `${name} (${code})` : `个股快照 (${code})`;
  document.getElementById("stockDrawerSub").textContent = "正在拉取实时行情、近四年审计财报与巨潮最新公告…";
  const body = document.getElementById("stockDrawerBody");
  body.innerHTML = `<div style="font-size:12.5px;color:var(--text-muted);padding:12px 0;">实时数据拉取中…</div>`;

  try {
    const r = await fetch(`/api/market/snapshot/${encodeURIComponent(code)}`);
    if (!r.ok) throw new Error(`HTTP ${r.status}`);
    const snap = await r.json();
    const compName = snap.company_name || name || code;
    const q = snap.quote || {};
    const fins = snap.financials || [];
    const ana = snap.analytics || {};
    const anns = snap.announcements || [];
    const isLocal = (state.companies || []).some(c => c.stock_code === code);

    document.getElementById("stockDrawerTitle").textContent = `${compName} (${code})`;
    document.getElementById("stockDrawerSub").textContent = `${snap.exchange || "A股"} · 行情更新 ${q.updated_at || snap.fetched_at || "实时"}`;

    const chgPct = q.change_pct;
    const chgCls = chgPct > 0 ? "cn-up" : (chgPct < 0 ? "cn-down" : "");
    const chgSign = chgPct > 0 ? "+" : "";

    const quoteHero = `
      <div class="stock-quote-hero">
        <div class="sq-price-row">
          <span class="sq-price tabular">${q.price ?? "—"}</span>
          <span class="sq-chg tabular ${chgCls}">${chgPct !== null && chgPct !== undefined ? `${chgSign}${chgPct}%` : "—"} ${q.change !== null && q.change !== undefined ? `(${chgSign}${q.change})` : ""}</span>
        </div>
        <div class="sq-metrics-grid">
          <div class="sq-metric"><span>总市值</span><strong class="tabular">${q.total_mkt_cap_yi ? `${q.total_mkt_cap_yi} 亿` : "—"}</strong></div>
          <div class="sq-metric"><span>PE (TTM)</span><strong class="tabular">${q.pe_ttm ?? "—"}</strong></div>
          <div class="sq-metric"><span>市净率 PB</span><strong class="tabular">${q.pb ?? "—"}</strong></div>
          <div class="sq-metric"><span>换手率</span><strong class="tabular">${q.turnover_pct !== null && q.turnover_pct !== undefined ? `${q.turnover_pct}%` : "—"}</strong></div>
        </div>
        <div class="sq-actions">
          <button type="button" class="btn-white" style="flex:1;" onclick="launchStockResearch('${escHtml(code)}','${escHtml(compName)}')">AI 生成深度研报</button>
          <button type="button" class="ghost-btn" style="height:36px;padding:0 12px;" onclick="quickIngestStock('${escHtml(code)}')">${isLocal ? "更新最新财年" : "+ 纳入本地年报库"}</button>
        </div>
      </div>`;

    let finSection = "";
    if (fins.length) {
      const trs = [...fins].reverse().map(f => `
        <tr>
          <td class="mono">${f.fiscal_year}</td>
          <td class="num-col">${f.revenue_yi ?? "—"}</td>
          <td class="num-col ${f.revenue_yoy_pct > 0 ? "val-up" : (f.revenue_yoy_pct < 0 ? "val-down" : "")}">${f.revenue_yoy_pct !== null && f.revenue_yoy_pct !== undefined ? `${f.revenue_yoy_pct}%` : "—"}</td>
          <td class="num-col">${f.net_profit_yi ?? "—"}</td>
          <td class="num-col">${f.gross_margin_pct !== null && f.gross_margin_pct !== undefined ? `${f.gross_margin_pct}%` : "—"}</td>
          <td class="num-col">${f.roe_pct !== null && f.roe_pct !== undefined ? `${f.roe_pct}%` : "—"}</td>
        </tr>`).join("");
      const cagrNote = ana.revenue_cagr_pct !== undefined
        ? `<div class="sq-cagr">${ana.year_span} 营收复合增速 <strong>${ana.revenue_cagr_pct >= 0 ? "+" : ""}${ana.revenue_cagr_pct}%</strong> · 最新净现比 <strong>${ana.latest_cash_to_profit ?? "—"}</strong></div>`
        : "";
      finSection = `
        <div class="sq-section">
          <div class="sq-sec-title">近四年审计核心财务（亿元）</div>
          ${cagrNote}
          <div class="table-wrap" style="margin:6px 0 0;">
            <table class="fin-table">
              <thead><tr><th>财年</th><th class="num-col">营收</th><th class="num-col">同比</th><th class="num-col">归母净利</th><th class="num-col">毛利率</th><th class="num-col">ROE</th></tr></thead>
              <tbody>${trs}</tbody>
            </table>
          </div>
        </div>`;
    }

    let annSection = "";
    if (anns.length) {
      const items = anns.map(a => `
        <a class="sq-ann-row" href="${escHtml(a.pdf_url || "#")}" target="_blank" rel="noopener noreferrer">
          <span class="sq-ann-date mono">${escHtml(a.publish_date || "")}</span>
          <span class="sq-ann-title">${escHtml(a.title || "")}</span>
        </a>`).join("");
      annSection = `
        <div class="sq-section">
          <div class="sq-sec-title">巨潮最新官方公告</div>
          <div class="sq-ann-list">${items}</div>
        </div>`;
    }

    body.innerHTML = quoteHero + finSection + annSection;
  } catch (err) {
    body.innerHTML = `<div style="color:var(--semantic-down);font-size:13px;">实时快照拉取失败：${escHtml(err.message)}</div>`;
  }
}

function launchStockResearch(code, name) {
  closeOverlays();
  askPreset(`分析 ${code} ${name} 的最新实时行情、估值（PE/PB）、近四年财务业绩与巨潮最新公告，并给出多空视角与风险提示`);
}

let _ingestPollTimer = null;

function openIngestModal() {
  closeOverlays();
  document.getElementById("backdrop").classList.add("open");
  document.getElementById("ingestModal").classList.add("open");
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
    statusBox.textContent = "请输入 6 位数字 A 股代码（例如 601318）。";
    return;
  }

  const reqPayload = { stock_code: code };
  if (yearsRaw) {
    const parsedYears = yearsRaw
      .split(/[,，\s]+/)
      .map(s => Number(s.trim()))
      .filter(y => Number.isInteger(y) && y >= 2015 && y <= 2099);
    if (!parsedYears.length) {
      statusBox.style.color = "#f87171";
      statusBox.textContent = "财年格式无效，请填写 4 位年份（例如 2025,2026）或留空自动拉取近两年。";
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
        await Promise.all([
          loadHealth(),
          loadHeroScope(),
          loadAnalyticsData(),
          loadPdfList(),
        ]);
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

function openInspectorDrawer(tab = "trace") {
  closeOverlays();
  document.getElementById("backdrop").classList.add("open");
  document.getElementById("inspectorDrawer").classList.add("open");
  switchInspectorTab(tab);
}

function switchInspectorTab(tab) {
  document.querySelectorAll(".drawer-tab").forEach(b => b.classList.toggle("active", b.dataset.itab === tab));
  document.querySelectorAll(".drawer-tab-pane").forEach(p => p.classList.toggle("active", p.id === `itab-${tab}`));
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

// ==================== SYSTEM HEALTH & LLM ====================

async function loadHealth() {
  try {
    const r = await fetch("/api/health");
    const d = await r.json();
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
      heroSub.textContent = `热层实时覆盖全市场 6,000+ 只 A 股（免入库即问行情 / 财报 / 公告）；冷层已深度入库 ${d.company_count} 家标的（${yrSpan}）与 ${d.pdf_count || 0} 份巨潮年报 PDF 原页溯源。`;
    }
  } catch (e) {
    document.getElementById("sysStatusText").textContent = "服务离线";
  }
}

async function loadHeroScope() {
  const row = document.getElementById("heroTickerRow");
  if (!row) return;
  try {
    const [compR, quoteR] = await Promise.all([
      fetch("/api/companies"),
      fetch("/api/market/quotes").catch(() => null),
    ]);
    const d = await compR.json();
    const companies = d.companies || [];
    state.companies = companies;
    if (quoteR && quoteR.ok) {
      const qd = await quoteR.json();
      state.quotes = qd.quotes || {};
    }

    const cards = companies.map(c => {
      const q = state.quotes[c.stock_code] || {};
      const chg = q.change_pct;
      const cls = chg > 0 ? "cn-up" : (chg < 0 ? "cn-down" : "");
      const chgText = chg !== null && chg !== undefined ? `${chg > 0 ? "+" : ""}${chg}%` : "实时";
      const priceText = q.price !== null && q.price !== undefined ? q.price.toFixed(2) : "—";
      const capText = q.total_mkt_cap_yi ? `市值 ${Math.round(q.total_mkt_cap_yi)}亿` : (c.exchange || "A股");
      const peText = q.pe_ttm ? `PE ${q.pe_ttm}` : (q.pb ? `PB ${q.pb}` : "");
      return `
        <button type="button" class="watch-card" onclick="openStockDrawer('${escHtml(c.stock_code)}','${escHtml(c.company_name)}')" title="点击查看 ${escHtml(c.company_name)} 实时快照与最新公告">
          <div class="wc-top">
            <span class="wc-name">${escHtml(c.company_name)}</span>
            <code class="wc-code mono">${escHtml(c.stock_code)}</code>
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
  } catch (_) {}
}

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
    const rec = det.match(/recalled=(\d+)/)?.[1] || "0";
    const hist = det.match(/history_msgs=(\d+)/)?.[1] || "0";
    desc = `召回 ${rec} 条长期偏好 · ${hist} 条历史消息`;
  } else if (payload.node === "planner") {
    const intentMap = { sql_only: "SQL 精确查数", rag_only: "年报混合检索", hybrid_research: "并行双引擎", live_market: "全市场实时投研", out_of_scope: "边界护栏拦截" };
    const intent = intentMap[det.match(/intent=([a-z_]+)/)?.[1]] || "安全护栏";
    const comps = (det.match(/companies=\[([^\]]*)\]/)?.[1] || det.match(/live_companies=\[([^\]]*)\]/)?.[1] || "").replace(/'/g, "");
    desc = comps ? `${intent} · 目标：${comps}` : intent;
  } else if (payload.node === "live_researcher") {
    const qs = det.match(/quotes=(\d+)/)?.[1] || "0";
    const fs = det.match(/fins=(\d+)/)?.[1] || "0";
    desc = `实时行情 ${qs} 只 · 多年度财报 ${fs} 条 + 巨潮最新公告`;
  } else if (payload.node === "sql_researcher") {
    const rows = det.match(/rows=(\d+)/)?.[1] || "0";
    const att = det.match(/attempts=(\d+)/)?.[1] || "1";
    const ok = det.includes("guardrail=True") ? "AST 护栏通过" : "护栏拦截";
    desc = `${ok} · 返回 ${rows} 条${Number(att) > 1 ? `（反思重试 ${att} 次）` : ""}`;
  } else if (payload.node === "rag_researcher") {
    const hits = det.match(/hits=(\d+)/)?.[1] || "0";
    const top = det.match(/top_citation=(\[[^\]]+\])/)?.[1] || "";
    desc = `命中 ${hits} 段年报${top ? ` · 首条 ${top}` : ""}`;
  } else if (payload.node === "parallel_research") {
    const sRows = det.match(/sql_rows=(\d+)/)?.[1] || "0";
    const rHits = det.match(/rag_hits=(\d+)/)?.[1] || "0";
    desc = `并发完成 SQL ${sRows} 条与年报 ${rHits} 段检索`;
  } else if (payload.node === "evidence_verifier") {
    const vRag = det.match(/verified_rag=(\d+)/)?.[1] || "0";
    desc = `步数未触熔断 · 核验 ${vRag} 段年报依据`;
  } else if (payload.node === "synthesizer") {
    desc = det.includes("live_llm") ? "在线大模型深度撰写完成" : (det.includes("guardrail") ? "安全边界拒答" : "本地结构化证据综合完成");
  }
  return { label, desc };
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

// ==================== MARKDOWN RENDERER ====================

function escHtml(s) {
  return String(s).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
}

function cleanExcerptPreview(raw) {
  let s = String(raw || "").replace(/^【[^】]+】\s*/, "");
  // Convert raw Markdown pipe tables in inspector preview into clean readable separators
  s = s.replace(/^\s*\|?[\s:|-]+\|?\s*$/gm, "");
  s = s.replace(/\|/g, " · ").replace(/(?:\s*·\s*){2,}/g, " · ").replace(/\s+/g, " ").trim();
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

  // Keep citation chip attached to any immediate trailing Chinese/ASCII punctuation to prevent orphan punctuation lines
  out = out.replace(
    /\[([^\[\]\s]+)\s+(\d{4})年报\s+P(\d+)\]([。，；：！？、.,;:]?)/g,
    (_, comp, yr, pg, punct) =>
      `<span class="cite-keep"><button type="button" class="inline-cite" onclick="openPdfDrawer('${comp}', ${yr}, ${pg})" title="点击核验原版 PDF 第${pg}页">${SVG.doc}<span>${comp} ${yr}年报 P${pg}</span></button>${punct || ""}</span>`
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

    // 1. Fenced code block (handles unclosed block while streaming)
    const fence = line.match(/^```([\w-]*)$/);
    if (fence) {
      const lang = escHtml(fence[1] || "");
      const codeLines = [];
      i++;
      while (i < lines.length && !lines[i].trim().startsWith("```")) {
        codeLines.push(lines[i]);
        i++;
      }
      if (i < lines.length && lines[i].trim().startsWith("```")) i++;
      const badge = lang ? `<div class="md-code-lang">${lang}</div>` : "";
      html += `<div class="md-code-block">${badge}<pre><code>${escHtml(codeLines.join("\n"))}</code></pre></div>`;
      continue;
    }

    // 2. GFM Pipe Table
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
          const isNumericCol = idx >= 1 && /^-?[\d.,]+[%x倍]?$/.test(c.replace(/\*\*/g, "").trim());
          const classes = [];
          if (isNumericCol) classes.push("num-col");
          if (h.includes("同比")) {
            const num = parseFloat(c.replace(/\*\*/g, ""));
            if (!isNaN(num)) classes.push(num > 0 ? "val-up" : (num < 0 ? "val-down" : ""));
          }
          return `<td class="${classes.join(" ")}">${inlineFormat(c)}</td>`;
        }).join("") + "</tr>";
        i++;
      }
      const thHtml = headers.map((h, idx) => {
        const numTh = idx >= 1 && (h.includes("亿") || h.includes("%") || h.includes("财年") || h.includes("元") || h.includes("净现比") || /^20\d{2}/.test(h));
        return `<th class="${numTh ? "num-col" : ""}">${inlineFormat(h)}</th>`;
      }).join("");
      html += `<div class="table-wrap"><table><thead><tr>${thHtml}</tr></thead><tbody>${rowsHtml}</tbody></table></div>`;
      continue;
    }

    // 3. Headings (# .. ####)
    const hMatch = line.match(/^(#{1,4})\s+(.+)$/);
    if (hMatch) {
      const lvl = hMatch[1].length;
      html += `<h${lvl}>${inlineFormat(hMatch[2])}</h${lvl}>`;
      i++;
      continue;
    }

    // 4. Horizontal rule
    if (/^([-*_])\1{2,}$/.test(line)) {
      html += `<hr class="md-hr"/>`;
      i++;
      continue;
    }

    // 5. Blockquote
    if (line.startsWith("> ")) {
      const qLines = [];
      while (i < lines.length && lines[i].trim().startsWith("> ")) {
        qLines.push(lines[i].trim().slice(2));
        i++;
      }
      html += `<blockquote>${qLines.map(inlineFormat).join("<br/>")}</blockquote>`;
      continue;
    }

    // 6. Unordered list (- / * / •)
    if (/^[-*+•]\s+/.test(line)) {
      const items = [];
      while (i < lines.length && /^[-*+•]\s+/.test(lines[i].trim())) {
        items.push(`<li>${inlineFormat(lines[i].trim().replace(/^[-*+•]\s+/, ""))}</li>`);
        i++;
      }
      html += `<ul>${items.join("")}</ul>`;
      continue;
    }

    // 7. Ordered list (1. / 2.)
    if (/^\d+[.)]\s+/.test(line)) {
      const items = [];
      while (i < lines.length && /^\d+[.)]\s+/.test(lines[i].trim())) {
        items.push(`<li>${inlineFormat(lines[i].trim().replace(/^\d+[.)]\s+/, ""))}</li>`);
        i++;
      }
      html += `<ol>${items.join("")}</ol>`;
      continue;
    }

    // 8. Paragraph
    html += `<p>${inlineFormat(line)}</p>`;
    i++;
  }
  return html;
}

// ==================== VIEW 1: IMMERSIVE SSE RESEARCH ====================

function resetThread() {
  state.sessionId = "web-" + Math.random().toString(36).slice(2, 10);
  const container = document.getElementById("threadContainer");
  container.innerHTML = "";
  container.style.display = "none";
  document.getElementById("heroStage").style.display = "flex";
}

function askPreset(text) {
  switchView("research");
  document.getElementById("queryInput").value = text;
  sendQuery();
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

  // Collapsible Single-Line Execution Trace Capsule
  const disclosure = document.createElement("div");
  disclosure.className = "trace-disclosure";
  disclosure.innerHTML = `
    <button type="button" class="trace-toggle" onclick="this.parentElement.classList.toggle('open')">
      <span class="trace-summary-left">
        <span class="trace-ok-dot"></span>
        <span class="trace-summary-text">正在规划 LangGraph 检索路径…</span>
        <span class="trace-summary-meta"></span>
      </span>
      ${SVG.chevron}
    </button>
    <div class="trace-drawer-body">
      <div class="stepper-list"></div>
      <div class="sql-slot"></div>
    </div>`;

  const sourceStrip = document.createElement("div");
  sourceStrip.className = "source-strip";
  sourceStrip.style.display = "none";

  const prose = document.createElement("div");
  prose.className = "prose";
  prose.innerHTML = `<p style="color:var(--text-muted)">正在检索全市场行情、审计财务库与官方年报摘要…</p>`;

  const turnActions = document.createElement("div");
  turnActions.className = "turn-actions";
  turnActions.style.display = "none";

  turn.appendChild(qEl);
  turn.appendChild(disclosure);
  turn.appendChild(sourceStrip);
  turn.appendChild(prose);
  turn.appendChild(turnActions);
  container.appendChild(turn);
  scroll.scrollTop = scroll.scrollHeight;

  const summaryText = disclosure.querySelector(".trace-summary-text");
  const summaryMeta = disclosure.querySelector(".trace-summary-meta");
  const statusDot = disclosure.querySelector(".trace-ok-dot");
  const stepperList = disclosure.querySelector(".stepper-list");
  const sqlSlot = disclosure.querySelector(".sql-slot");

  state.lastRun = { traces: [], sql: null, citations: [] };
  document.getElementById("inspTraceList").innerHTML = "";
  document.getElementById("inspCitList").innerHTML = `<div style="font-size:12.5px;color:var(--text-muted);">检索中…</div>`;
  document.getElementById("inspSqlBox").innerHTML = `<div style="font-size:12.5px;color:var(--text-muted);">等待 SQL 子代理…</div>`;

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

    if (!resp.ok || !resp.body) {
      throw new Error(`HTTP ${resp.status}`);
    }

    const reader = resp.body.getReader();
    const decoder = new TextDecoder("utf-8");
    let buffer = "";
    let answerText = "";
    let curEvent = "message";
    let sqlRowCount = 0;
    let pdfCitCount = 0;
    let liveCompanies = [];
    let lastSqlText = "";

    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      const lines = buffer.split(/\r?\n/);
      buffer = lines.pop() || "";

      for (const line of lines) {
        if (line.startsWith("event:")) {
          curEvent = line.slice(6).trim();
        } else if (line.startsWith("data:")) {
          const raw = line.slice(5).trim();
          if (!raw) continue;
          const payload = JSON.parse(raw);

          if (curEvent === "plan") {
            liveCompanies = Array.isArray(payload.live_companies) ? payload.live_companies : [];
          } else if (curEvent === "trace") {
            const hl = payload.node === "parallel_research" ? "highlight" : "";
            const { label, desc } = formatTraceStep(payload);
            const stepHtml = `
              <div class="stepper-item ${hl}">
                <div><span class="stepper-name">${escHtml(label)}</span><span class="stepper-det">${escHtml(desc)}</span></div>
                <span class="stepper-ms">${payload.latency_ms}ms</span>
              </div>`;
            stepperList.innerHTML += stepHtml;
            document.getElementById("inspTraceList").innerHTML += stepHtml;
          } else if (curEvent === "sql") {
            sqlRowCount = payload.row_count || 0;
            lastSqlText = payload.sql || "";
            const sqlHtml = `
              <div class="sql-audit-meta">
                <strong>${payload.guardrail_passed ? "只读 AST 护栏通过" : "护栏已拦截"} · 返回 ${payload.row_count} 行</strong>
                <span class="mono">${payload.latency_ms}ms</span>
              </div>
              <div class="sql-code-block">${escHtml(payload.sql)}</div>`;
            sqlSlot.innerHTML = sqlHtml;
            document.getElementById("inspSqlBox").innerHTML = sqlHtml;
          } else if (curEvent === "citations" && payload.length) {
            sourceStrip.style.display = "flex";
            pdfCitCount = payload.filter(c => c.source_type === "annual_report").length;
            sourceStrip.innerHTML = payload.map(c => {
              const isPdf = c.source_type === "annual_report" && c.company && c.fiscal_year && c.page_num;
              if (isPdf) {
                return `<button type="button" class="source-chip" onclick="openPdfDrawer('${c.company}', ${c.fiscal_year}, ${c.page_num})"><span class="source-dot"></span>${escHtml(c.company)} ${c.fiscal_year}年报 · P${c.page_num}</button>`;
              }
              if (c.source_type === "live_market") {
                if (c.url) {
                  return `<a class="source-chip live" href="${escHtml(c.url)}" target="_blank" rel="noopener noreferrer"><span class="source-dot live"></span>${escHtml(c.label.replace(/^\[|\]$/g, ""))}</a>`;
                }
                return `<span class="source-chip live"><span class="source-dot live"></span>${escHtml(c.label.replace(/^\[|\]$/g, ""))}</span>`;
              }
              return `<span class="source-chip db"><span class="source-dot db"></span>审计财务库 · ${sqlRowCount || ""}条</span>`;
            }).join("");
            document.getElementById("inspCitList").innerHTML = payload.map(c => {
              const isPdf = c.source_type === "annual_report" && c.company && c.fiscal_year && c.page_num;
              const onclick = isPdf ? `onclick="openPdfDrawer('${c.company}', ${c.fiscal_year}, ${c.page_num})"` : "";
              return `
                <div class="chunk-entry" style="${isPdf ? "cursor:pointer;" : ""}" ${onclick}>
                  <div class="chunk-meta">
                    <span style="color:var(--text-primary);font-weight:500;">${escHtml(c.label)}</span>
                    <span>${isPdf ? "查看原页 →" : "财务库"}</span>
                  </div>
                  <div style="font-size:12px;color:var(--text-secondary);line-height:1.55;">${escHtml(cleanExcerptPreview(c.excerpt))}</div>
                </div>`;
            }).join("");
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
            summaryText.textContent = intentMap[payload.intent] || payload.intent;
            const parts = [];
            if (sqlRowCount) parts.push(`SQL ${sqlRowCount}行`);
            if (pdfCitCount) parts.push(`年报 ${pdfCitCount}页`);
            if (liveCompanies.length) parts.push(`实时 ${liveCompanies.length}股`);
            parts.push(`${payload.steps_used}步`);
            parts.push(`${payload.total_latency_ms}ms`);
            summaryMeta.textContent = parts.join(" · ");

            // Render export memo button + one-click deep ingest button for live-queried A-share stocks
            if (answerText && payload.intent !== "out_of_scope") {
              const btns = [];
              btns.push(`<button type="button" class="turn-action-btn" data-export="1">导出研报 (.md)</button>`);
              const localCodes = new Set((state.companies || []).map(c => c.stock_code));
              for (const lc of liveCompanies) {
                if (lc.stock_code && !localCodes.has(lc.stock_code)) {
                  btns.push(`<button type="button" class="turn-action-btn accent" onclick="quickIngestStock('${escHtml(lc.stock_code)}')">+ 一键深度入库 ${escHtml(lc.company_name || lc.stock_code)} (${escHtml(lc.stock_code)})</button>`);
                }
              }
              turnActions.innerHTML = btns.join("");
              turnActions.style.display = "flex";
              const expBtn = turnActions.querySelector("[data-export]");
              if (expBtn) {
                expBtn.addEventListener("click", () => exportResearchMemo(q, answerText, lastSqlText));
              }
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

function quickIngestStock(code) {
  openIngestModal();
  const codeInput = document.getElementById("ingestStockCode");
  const yrInput = document.getElementById("ingestYears");
  if (codeInput) codeInput.value = code;
  if (yrInput) yrInput.value = "";
  submitCompanyIngest();
}

function exportResearchMemo(question, markdownBody, sqlText) {
  const ts = new Date().toISOString().slice(0, 19).replace("T", " ");
  let md = `# FinSight 投研备忘录\n\n- **生成时间**：${ts}\n- **研究问题**：${question}\n\n---\n\n${markdownBody}\n`;
  if (sqlText) {
    md += `\n---\n\n### 附录：只读审计 SQL\n\`\`\`sql\n${sqlText}\n\`\`\`\n`;
  }
  const blob = new Blob(["\uFEFF" + md], { type: "text/markdown;charset=utf-8;" });
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = `finsight_memo_${Date.now()}.md`;
  a.click();
}

// ==================== LONG-TERM MEMORY ====================

async function refreshMemory() {
  const uid = document.getElementById("userIdInput").value.trim() || "analyst_zhao";
  try {
    const r = await fetch(`/api/memory/${encodeURIComponent(uid)}`);
    const d = await r.json();
    const facts = d.facts || [];
    document.getElementById("memCountTag").textContent = String(facts.length);
    const box = document.getElementById("memoryList");
    if (!facts.length) {
      box.innerHTML = `<div style="font-size:12.5px;color:var(--text-muted);line-height:1.6;">暂无长期记忆。在对话中说“我长期关注宁德时代，更看重现金流”即可自动抽取，或在下方手动添加。</div>`;
      return;
    }
    box.innerHTML = facts.map(f => `
      <div class="mem-row">
        <div>
          <div class="mem-cat">${escHtml(f.category)}</div>
          <div style="font-size:13px;color:var(--text-primary);line-height:1.5;">${escHtml(f.content)}</div>
        </div>
        <button class="mem-del" onclick="deleteMemoryFact('${f.fact_id}')" aria-label="删除">✕</button>
      </div>`).join("");
  } catch (e) {}
}

async function addMemoryFact() {
  const uid = document.getElementById("userIdInput").value.trim() || "analyst_zhao";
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
  const uid = document.getElementById("userIdInput").value.trim() || "analyst_zhao";
  await fetch(`/api/memory/${encodeURIComponent(uid)}/${encodeURIComponent(factId)}`, { method: "DELETE" });
  refreshMemory();
}

// ==================== GLOBAL PDF CITATION DRAWER ====================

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

// ==================== VIEW 2: ANALYTICS ====================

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
    state.quotes = qd.quotes || {};
  }

  const sel = document.getElementById("tblCompFilter");
  sel.innerHTML = `<option value="">全部 ${state.companies.length} 家公司</option>` +
    state.companies.map(c => `<option value="${c.company_name}">${c.company_name} (${c.stock_code})</option>`).join("");

  const yearsDesc = [...new Set(state.metrics.map(m => Number(m.fiscal_year)).filter(Boolean))].sort((a, b) => b - a);
  if (yearsDesc.length) {
    const barYrSel = document.getElementById("barYearSel");
    const prevYr = Number(barYrSel.value);
    barYrSel.innerHTML = yearsDesc.map(y => `<option value="${y}">${y}</option>`).join("");
    barYrSel.value = yearsDesc.includes(prevYr) ? String(prevYr) : String(yearsDesc[0]);
    const minYr = yearsDesc[yearsDesc.length - 1];
    const maxYr = yearsDesc[0];
    const trendTitle = document.getElementById("trendPanelTitle");
    const tableTitle = document.getElementById("finTablePanelTitle");
    if (trendTitle) trendTitle.textContent = `${minYr}–${maxYr} 核心财务指标趋势`;
    if (tableTitle) tableTitle.textContent = `${minYr}–${maxYr} 审计财务总表`;
  }

  renderAnalyticsKpis();
  renderAnalyticsCharts();
  renderFinancialTable();
}

function renderAnalyticsKpis() {
  const allYears = state.metrics.map(m => Number(m.fiscal_year || 0)).filter(Boolean);
  if (!allYears.length) return;
  const latestYear = Math.max(...allYears);
  const mLatest = state.metrics.filter(m => Number(m.fiscal_year) === latestYear);
  if (!mLatest.length) return;
  const topRev = [...mLatest].sort((a, b) => (b.revenue_yi || 0) - (a.revenue_yi || 0))[0];
  const topNp = [...mLatest].sort((a, b) => (b.net_profit_yi || 0) - (a.net_profit_yi || 0))[0];
  const topRd = [...mLatest].sort((a, b) => (b.rd_ratio_pct || 0) - (a.rd_ratio_pct || 0))[0];
  const topOcf = [...mLatest].sort((a, b) => (b.operating_cashflow_yi || 0) - (a.operating_cashflow_yi || 0))[0];

  document.getElementById("analyticsKpis").innerHTML = `
    <div class="kpi-tile">
      <div class="kpi-label">${latestYear} 营收榜首</div>
      <div class="kpi-num tabular">${topRev.revenue_yi} 亿</div>
      <div class="kpi-foot">${topRev.company_name} · <span class="val-up">${topRev.revenue_yoy_pct >= 0 ? "+" : ""}${topRev.revenue_yoy_pct}%</span></div>
    </div>
    <div class="kpi-tile">
      <div class="kpi-label">${latestYear} 归母净利榜首</div>
      <div class="kpi-num tabular">${topNp.net_profit_yi} 亿</div>
      <div class="kpi-foot">${topNp.company_name} · 毛利率 ${topNp.gross_margin_pct}%</div>
    </div>
    <div class="kpi-tile">
      <div class="kpi-label">${latestYear} 研发强度榜首</div>
      <div class="kpi-num tabular">${topRd.rd_ratio_pct}%</div>
      <div class="kpi-foot">${topRd.company_name} · 研发 ${topRd.rd_expense_yi} 亿</div>
    </div>
    <div class="kpi-tile">
      <div class="kpi-label">${latestYear} 经营现金流榜首</div>
      <div class="kpi-num tabular">${topOcf.operating_cashflow_yi} 亿</div>
      <div class="kpi-foot">${topOcf.company_name} · 净现比 ${(topOcf.net_profit_yi ? (topOcf.operating_cashflow_yi / topOcf.net_profit_yi).toFixed(2) : "—")}x</div>
    </div>`;
}

function _ensureAnalyticsResizeObserver() {
  if (_chartResizeObserver || typeof ResizeObserver === "undefined") return;
  _chartResizeObserver = new ResizeObserver(() => {
    if (_chartResizeRaf !== null) cancelAnimationFrame(_chartResizeRaf);
    _chartResizeRaf = requestAnimationFrame(() => {
      _chartResizeRaf = null;
      _trendChart && _trendChart.resize();
      _barChart && _barChart.resize();
    });
  });
  const tEl = document.getElementById("trendChartBox");
  const bEl = document.getElementById("barChartBox");
  if (tEl) _chartResizeObserver.observe(tEl);
  if (bEl) _chartResizeObserver.observe(bEl);
}

function renderAnalyticsCharts() {
  const metricKey = document.getElementById("trendMetricSel").value;
  const years = [...new Set(state.metrics.map(m => Number(m.fiscal_year)).filter(Boolean))].sort((a, b) => a - b);
  if (!years.length) return;
  const comps = state.companies.map(c => c.company_name);

  document.getElementById("trendLegend").innerHTML = comps.map((name, idx) =>
    `<span class="legend-item"><span class="legend-dot" style="background:${getCompanyColor(name, idx)}"></span>${escHtml(name)}</span>`
  ).join("");

  const trendEl = document.getElementById("trendChartBox");
  const barEl = document.getElementById("barChartBox");
  if (typeof echarts !== "undefined" && trendEl && barEl) {
    if (!_trendChart) _trendChart = echarts.init(trendEl, null, { renderer: "canvas" });
    if (!_barChart) _barChart = echarts.init(barEl, null, { renderer: "canvas" });
    _ensureAnalyticsResizeObserver();

    const series = comps.map((comp, cIdx) => {
      const color = getCompanyColor(comp, cIdx);
      return {
        name: comp,
        type: "line",
        smooth: 0.25,
        symbol: "circle",
        symbolSize: 6,
        lineStyle: { width: 2.2, color },
        itemStyle: { color, borderColor: "#111114", borderWidth: 1.5 },
        data: years.map(yr => {
          const rec = state.metrics.find(m => m.company_name === comp && Number(m.fiscal_year) === yr);
          return rec && rec[metricKey] !== null && rec[metricKey] !== undefined ? Number(rec[metricKey]) : null;
        }),
      };
    });

    _trendChart.setOption({
      backgroundColor: "transparent",
      tooltip: {
        trigger: "axis",
        backgroundColor: "#141418",
        borderColor: "rgba(255,255,255,0.14)",
        textStyle: { color: "#fafafa", fontSize: 12 },
        axisPointer: { type: "line", lineStyle: { color: "rgba(255,255,255,0.22)", type: "dashed" } },
      },
      grid: { left: 48, right: 18, top: 18, bottom: 28, containLabel: false },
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
      series,
    }, true);

    const barYr = Number(document.getElementById("barYearSel").value);
    const barKey = document.getElementById("barMetricSel").value;
    let ranked = [];
    if (barKey.startsWith("live:")) {
      const qField = barKey.slice(5);
      ranked = state.companies.map(c => {
        const q = state.quotes[c.stock_code] || {};
        return { company_name: c.company_name, val: q[qField] !== null && q[qField] !== undefined ? Number(q[qField]) : 0 };
      }).sort((a, b) => b.val - a.val);
    } else {
      ranked = state.metrics
        .filter(m => Number(m.fiscal_year) === barYr)
        .map(m => ({ company_name: m.company_name, val: Number(m[barKey] || 0) }))
        .sort((a, b) => b.val - a.val);
    }

    const chartH = Math.max(250, 32 + ranked.length * 36);
    barEl.style.height = `${chartH}px`;
    _barChart.resize();
    _barChart.setOption({
      backgroundColor: "transparent",
      tooltip: {
        trigger: "axis",
        axisPointer: { type: "shadow" },
        backgroundColor: "#141418",
        borderColor: "rgba(255,255,255,0.14)",
        textStyle: { color: "#fafafa", fontSize: 12 },
      },
      grid: { left: 74, right: 54, top: 10, bottom: 16 },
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
        barWidth: 14,
        showBackground: true,
        backgroundStyle: { color: "rgba(255,255,255,0.035)", borderRadius: 4 },
        label: {
          show: true,
          position: "right",
          color: "#fafafa",
          fontFamily: "JetBrains Mono, monospace",
          fontSize: 11.5,
        },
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
  renderFinancialTable();
}

function renderFinancialTable() {
  const filterComp = document.getElementById("tblCompFilter").value;
  let rows = state.metrics.filter(m => !filterComp || m.company_name === filterComp);
  rows.sort((a, b) => {
    const av = a[state.sortKey] ?? -999999;
    const bv = b[state.sortKey] ?? -999999;
    return state.sortAsc ? (av > bv ? 1 : -1) : (av < bv ? 1 : -1);
  });

  const cols = [
    ["company_name", "公司", false],
    ["fiscal_year", "财年", true],
    ["live_price", "最新价", true],
    ["live_pe", "PE(TTM)", true],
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
  const trs = rows.map(r => {
    const q = state.quotes[r.stock_code] || {};
    return `<tr>${cols.map(([k, _, isNum]) => {
      if (k === "company_name") {
        return `<td><button type="button" class="tbl-stock-link" onclick="openStockDrawer('${escHtml(r.stock_code)}','${escHtml(r.company_name)}')">${escHtml(r.company_name)}</button></td>`;
      }
      if (k === "live_price") {
        const chg = q.change_pct;
        const cls = chg > 0 ? "num-col cn-up" : (chg < 0 ? "num-col cn-down" : "num-col");
        return `<td class="${cls}">${q.price !== undefined && q.price !== null ? q.price.toFixed(2) : "—"}</td>`;
      }
      if (k === "live_pe") {
        return `<td class="num-col">${q.pe_ttm ?? "—"}</td>`;
      }
      const v = r[k];
      const cls = [];
      if (isNum) cls.push("num-col");
      if (k.includes("yoy") && v !== null) cls.push(v > 0 ? "val-up" : (v < 0 ? "val-down" : ""));
      return `<td class="${cls.join(" ")}">${v === null || v === undefined ? "—" : v}</td>`;
    }).join("")}</tr>`;
  }).join("");

  document.getElementById("financialTableWrap").innerHTML = `<table class="fin-table"><thead><tr>${th}</tr></thead><tbody>${trs}</tbody></table>`;
}

function exportFinancialCsv() {
  if (!state.metrics.length) return;
  const headers = Object.keys(state.metrics[0]);
  const lines = [headers.join(",")].concat(state.metrics.map(r => headers.map(h => JSON.stringify(r[h] ?? "")).join(",")));
  const blob = new Blob(["\uFEFF" + lines.join("\n")], { type: "text/csv;charset=utf-8;" });
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  const yrs = state.metrics.map(m => Number(m.fiscal_year)).filter(Boolean);
  const span = yrs.length ? `${Math.min(...yrs)}_${Math.max(...yrs)}` : "all";
  a.download = `finsight_a_share_financials_${span}.csv`;
  a.click();
}

// ==================== VIEW 3: PDF & SQL LAB ====================

async function loadPdfList() {
  const r = await fetch("/api/pdfs");
  const d = await r.json();
  state.pdfs = d.pdfs || [];
  const sel = document.getElementById("pdfDocSelect");
  sel.innerHTML = state.pdfs.map((p, idx) =>
    `<option value="${idx}">${p.company} (${p.stock_code}) · ${p.fiscal_year}年报摘要 (${p.page_count}页)</option>`
  ).join("");
  if (state.pdfs.length) {
    state.currentPdf = state.pdfs[0];
    state.currentPdfPage = 1;
    renderPdfLabPage();
  }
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

// ==================== VIEW 4: EVAL LAB ====================

async function loadEvalData() {
  const [sumR, dsR] = await Promise.all([fetch("/api/eval/summary"), fetch("/api/eval/dataset")]);
  state.evalSummary = await sumR.json();
  state.evalDataset = (await dsR.json()).items || [];
  renderEvalView();
  renderEvalDatasetTable();
}

function renderEvalView() {
  const rep = state.evalSummary;
  if (!rep || !rep.summary) return;
  const [r1, r2, r3] = rep.summary;

  document.getElementById("evalMetaLine").textContent =
    `${rep.generated_at} · ${rep.llm_mode} · 12 份官方年报 PDF + 24 条审计记录`;

  document.getElementById("evalKpiGrid").innerHTML = `
    <div class="kpi-tile">
      <div class="kpi-label">Round 1 · 朴素纯向量</div>
      <div class="kpi-num tabular">${r1.overall_accuracy_pct}%</div>
      <div class="kpi-foot">${r1.passed} / ${r1.total_questions} · 文档类 ${r1.by_category.C_annual_report_rag.accuracy_pct}%</div>
    </div>
    <div class="kpi-tile">
      <div class="kpi-label">Round 2 · 表格混合重排</div>
      <div class="kpi-num tabular">${r2.overall_accuracy_pct}%</div>
      <div class="kpi-foot">文档类跃升至 <span class="val-up">${r2.by_category.C_annual_report_rag.accuracy_pct}%</span></div>
    </div>
    <div class="kpi-tile">
      <div class="kpi-label">Round 3 · LangGraph 双引擎</div>
      <div class="kpi-num tabular val-up">${r3.overall_accuracy_pct}%</div>
      <div class="kpi-foot">初版 85.0% → 归因优化 ${r3.passed}/${r3.total_questions}</div>
    </div>
    <div class="kpi-tile">
      <div class="kpi-label">链路平均 / P95 延迟</div>
      <div class="kpi-num tabular">${r3.avg_latency_ms} ms</div>
      <div class="kpi-foot">P95 ${r3.p95_latency_ms} ms · 溯源率 ${r3.citation_rate_pct}%</div>
    </div>`;

  const cats = [
    ["A_single_metric", "A: 单公司指标"],
    ["B_compare_rank", "B: 对比排行"],
    ["C_annual_report_rag", "C: 年报原文"],
    ["D_hybrid_research", "D: 混合研报"],
    ["E_safety_guardrail", "E: 安全护栏"],
  ];
  const W = 820, H = 248, padL = 44, padR = 20, padT = 24, padB = 38;
  const chartH = H - padT - padB;
  const groupW = (W - padL - padR) / cats.length;
  const barW = 24, barGap = 12;
  const totalGroupW = 3 * barW + 2 * barGap;

  let svg = "";
  [0, 25, 50, 75, 100].forEach(pct => {
    const y = padT + chartH * (1 - pct / 100);
    svg += `<line x1="${padL}" y1="${y}" x2="${W - padR}" y2="${y}" stroke="rgba(255,255,255,0.06)"/>`;
    svg += `<text x="${padL - 8}" y="${y + 4}" text-anchor="end" font-size="10.5" fill="#71717a" font-family="JetBrains Mono, monospace">${pct}%</text>`;
  });

  const colors = ["#52525b", "#60a5fa", "#34d399"];
  cats.forEach(([key, label], gi) => {
    const gx = padL + gi * groupW + groupW / 2;
    const startX = gx - totalGroupW / 2;
    [r1, r2, r3].forEach((rd, ri) => {
      const pct = rd.by_category[key]?.accuracy_pct || 0;
      const h = (pct / 100) * chartH;
      const x = startX + ri * (barW + barGap);
      const y = padT + chartH - h;
      svg += `<rect x="${x.toFixed(1)}" y="${y.toFixed(1)}" width="${barW}" height="${Math.max(2, h).toFixed(1)}" rx="4" fill="${colors[ri]}"><title>${label} Round ${ri + 1}: ${pct}%</title></rect>`;
      if (pct > 0) {
        svg += `<text x="${(x + barW / 2).toFixed(1)}" y="${(y - 6).toFixed(1)}" text-anchor="middle" font-size="10" font-family="JetBrains Mono, monospace" fill="#a1a1aa">${Math.round(pct)}%</text>`;
      }
    });
    svg += `<text x="${gx.toFixed(1)}" y="${H - 12}" text-anchor="middle" font-size="11.5" fill="#d4d4d8">${label}</text>`;
  });
  document.getElementById("evalChartBox").innerHTML = `<svg viewBox="0 0 ${W} ${H}" style="width:100%;height:auto;">${svg}</svg>`;
}

function renderEvalDatasetTable() {
  const cat = document.getElementById("evalCatFilter").value;
  const rows = state.evalDataset.filter(item => !cat || item.category === cat);
  const trs = rows.map(item => `
    <tr>
      <td class="mono" style="color:var(--text-primary);font-weight:600;">${item.id}</td>
      <td class="mono" style="color:var(--text-muted);font-size:11.5px;">${item.category}</td>
      <td style="white-space:normal;min-width:340px;color:var(--text-prose);">${escHtml(item.query)}</td>
      <td style="white-space:normal;font-size:12px;color:var(--text-muted);">${escHtml(item.expected_facts.map(g => g[0]).join(" / "))}</td>
      <td><button class="ghost-btn" onclick="askPreset(${JSON.stringify(item.query).replace(/"/g, "&quot;")})">实测 →</button></td>
    </tr>`).join("");
  document.getElementById("evalDatasetTableWrap").innerHTML =
    `<table class="fin-table"><thead><tr><th>ID</th><th>分类</th><th>考题内容</th><th>核验锚点</th><th>操作</th></tr></thead><tbody>${trs}</tbody></table>`;
}

// ==================== BOOTSTRAP ====================
loadHealth();
loadHeroScope();
refreshMemory();
