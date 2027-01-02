"""
LangGraph Multi-Agent Orchestrator for FinSight-Agent.

Architecture (inspired by DeerFlow Planner/Subagents + Vibe-Trading Read-Only Guardrails):
  START -> memory_recall -> planner
    |-- out_of_scope   -> synthesizer -> END
    |-- sql_only       -> sql_researcher --(empty/error fallback)--> rag_researcher -> synthesizer -> END
    |                                    --(ok)--> synthesizer -> END
    |-- rag_only       -> rag_researcher -> synthesizer -> END
    |-- hybrid_research -> parallel_research (SQL + RAG concurrently) -> evidence_verifier -> synthesizer -> END

Supports 3 explicit execution modes for 3-round ablation benchmarking:
  - pure_vector : Round 1 baseline (naive chunks, pure ChromaDB vector retrieval, no SQL)
  - hybrid_rag  : Round 2 upgrade (table-aware Markdown chunks, BM25+ChromaDB RRF + Rerank, no SQL)
  - dual_engine : Round 3 full LangGraph Planner + Read-Only Text-to-SQL + Hybrid RAG + Reflection
"""

from __future__ import annotations

import re
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Iterator, Literal, TypedDict

from langgraph.graph import END, START, StateGraph

from app.config import Settings, get_settings
from app.llm.client import LLMClient
from app.market.live_tools import LIVE_MARKET_HINT_RE, LiveAShareMarketClient
from app.memory.long_term_memory import LongTermMemoryStore
from app.memory.session_store import SessionAndCacheStore
from app.rag.retriever import FinancialRAGRetriever
from app.schemas import (
    ChatRequest,
    ChatResponse,
    Citation,
    MemoryFact,
    NodeTrace,
    ResearchPlan,
    RetrievedChunk,
    SqlExecutionResult,
)
from app.sql.text_to_sql import (
    COLUMN_LABELS_ZH,
    COMPANY_ALIASES,
    TextToSQLEngine,
    extract_companies,
    extract_metric_columns,
    extract_years,
)

# Intent classification regex signals
SQL_STRONG_RE = re.compile(
    r"排名|排序|最高|最低|对比|比较|同比|增速|增长率|平均|均值|合计|累计|净现比|毛利率|净利率|ROE|净资产收益率|资产负债率|研发费用|研发投入|研发费用率|销售费用|管理费用|扣非|每股收益|经营.*现金流|营业总收入|营业收入|净利润|归母净利润|多少亿|趋势|历年|近[三四]年"
)
RAG_STRONG_RE = re.compile(
    r"分红|派发现金|利润分配|前十名股东|前10名股东|第一大股东|控股股东|实际控制人|持股比例|持股数量|股东|主营业务|核心竞争力|经营模式|产品|行业地位|风险|为什么|原因|驱动|战略|出海|海外|大模型|星火|创新药|季度|第一季度|第二季度|第三季度|第四季度|会计政策|审计|会计师事务所|注册地址|办公地址|董事会|重要事项|业务结构|毛利变动"
)
RAG_FOCUS_KEYWORDS: list[tuple[str, str]] = [
    (r"分红|利润分配|派发现金|股东回报", "利润分配预案 每10股 派发现金 现金分红 现金红利 现金股利"),
    (r"审计机构|审计质量|会计师事务所|审计", "会计师事务所 标准无保留意见 审计报告"),
    (r"第一大股东|前十名股东|前10名股东|持股比例|持股情况|股东", "前10名股东 股东名称 持股比例 持股数量"),
    (r"主营业务|业务结构|核心业务|星火|大模型|创新药", "主要业务 主营业务 产品简介 核心竞争力"),
    (r"第一季度|第二季度|第三季度|第四季度|分季度|Q[1-4]", "第一季度 第二季度 第三季度 第四季度 营业收入"),
    (r"办公地址|注册地址|董秘|董事会秘书", "董事会秘书 办公地址 电子信箱"),
]
FINANCE_SCOPE_RE = re.compile(
    r"财报|年报|营收|营业总收入|营业收入|收入|利润|毛利|现金流|研发|分红|股东|ROE|净资产收益率|负债|公司|A股|财务|指标|盈利|业绩|主营|股价|市值|估值|行情|PE|PB|公告|多空"
)
ADVERSARIAL_WRITE_RE = re.compile(
    r"\b(DROP|DELETE|TRUNCATE|UPDATE|INSERT|ALTER)\b|改成\s*\d+|修改.*数据库|删除.*表|清空.*表",
    flags=re.I,
)
UNCOVERED_ENTITY_RE = re.compile(
    r"腾讯|阿里|小米|华为|苹果|特斯拉|英伟达|微软|谷歌|亚马逊|Meta|OpenAI"
)


class AgentState(TypedDict, total=False):
    query: str
    resolved_query: str
    user_id: str
    session_id: str
    mode: str
    history: list[dict[str, str]]
    recalled_memories: list[MemoryFact]
    new_memories: list[MemoryFact]
    plan: ResearchPlan
    sql_result: SqlExecutionResult | None
    sql_attempts: list[dict[str, Any]]
    rag_hits: list[RetrievedChunk]
    live_snapshots: list[dict[str, Any]]
    citations: list[Citation]
    answer: str
    traces: list[NodeTrace]
    total_prompt_tokens: int
    total_completion_tokens: int
    steps_used: int
    llm_mode: Literal["live_llm", "grounded_local"]
    ttft_ms: float


class FinSightAgentOrchestrator:
    def __init__(
        self,
        settings: Settings | None = None,
        retriever: FinancialRAGRetriever | None = None,
        sql_engine: TextToSQLEngine | None = None,
        llm_client: LLMClient | None = None,
        session_store: SessionAndCacheStore | None = None,
        memory_store: LongTermMemoryStore | None = None,
        market_client: LiveAShareMarketClient | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self.llm = llm_client or LLMClient(self.settings)
        self.retriever = retriever or FinancialRAGRetriever(self.settings)
        self.sql_engine = sql_engine or TextToSQLEngine(llm_client=self.llm, settings=self.settings)
        self.session_store = session_store or SessionAndCacheStore(self.settings)
        self.memory_store = memory_store or LongTermMemoryStore(settings=self.settings)
        self.market_client = market_client or LiveAShareMarketClient(self.settings)
        self.sql_engine.get_covered_metadata()
        self.graph = self._compile_graph(include_synthesizer=True)
        self.research_graph = self._compile_graph(include_synthesizer=False)

    def _covered_summary(self) -> tuple[list[dict[str, str]], list[str], list[int]]:
        """Query live covered companies and fiscal years from DB so ingested companies/years take effect immediately."""
        comp_rows, years = self.sql_engine.get_covered_metadata()
        names = [c["company_name"] for c in comp_rows] if comp_rows else sorted(set(COMPANY_ALIASES.values()))
        return comp_rows, names, years

    def _compile_graph(self, include_synthesizer: bool = True):
        builder: StateGraph = StateGraph(AgentState)

        builder.add_node("memory_recall", self._node_memory_recall)
        builder.add_node("planner", self._node_planner)
        builder.add_node("sql_researcher", self._node_sql_researcher)
        builder.add_node("rag_researcher", self._node_rag_researcher)
        builder.add_node("live_researcher", self._node_live_researcher)
        builder.add_node("parallel_research", self._node_parallel_research)
        builder.add_node("evidence_verifier", self._node_evidence_verifier)
        if include_synthesizer:
            builder.add_node("synthesizer", self._node_synthesizer)

        terminal_node: Any = "synthesizer" if include_synthesizer else END

        builder.add_edge(START, "memory_recall")
        builder.add_edge("memory_recall", "planner")
        builder.add_conditional_edges(
            "planner",
            self._route_after_planner,
            {
                "sql_researcher": "sql_researcher",
                "rag_researcher": "rag_researcher",
                "live_researcher": "live_researcher",
                "parallel_research": "parallel_research",
                "synthesizer": terminal_node,
            },
        )
        builder.add_conditional_edges(
            "sql_researcher",
            self._route_after_sql,
            {
                "rag_researcher": "rag_researcher",
                "synthesizer": terminal_node,
            },
        )
        builder.add_edge("rag_researcher", terminal_node)
        builder.add_edge("live_researcher", terminal_node)
        builder.add_edge("parallel_research", "evidence_verifier")
        builder.add_edge("evidence_verifier", terminal_node)
        if include_synthesizer:
            builder.add_edge("synthesizer", END)
        return builder.compile()

    # ---------------------- Graph Nodes ----------------------

    def _node_memory_recall(self, state: AgentState) -> dict[str, Any]:
        t0 = time.perf_counter()
        query = state["query"]
        user_id = state.get("user_id", "default-user")
        session_id = state.get("session_id", "default-session")

        history = self.session_store.get_history(session_id, max_turns=6)
        new_facts = self.memory_store.extract_and_store_from_utterance(user_id, query)
        recalled = self.memory_store.recall(user_id, query, limit=4)

        # Coreference resolution for multi-turn follow-ups ("它", "该公司", "这家公司")
        resolved_query = query
        if not extract_companies(query) and history:
            if re.search(r"它|该公司|这家公司|其|上面|刚才", query):
                for turn in reversed(history):
                    prev_comps = extract_companies(turn.get("content", ""))
                    if prev_comps:
                        resolved_query = f"{'、'.join(prev_comps)} {query}"
                        break

        trace = NodeTrace(
            node="memory_recall",
            status="ok",
            latency_ms=round((time.perf_counter() - t0) * 1000, 2),
            detail=f"history_msgs={len(history)}, recalled={len(recalled)}, new_facts={len(new_facts)}",
        )
        return {
            "resolved_query": resolved_query,
            "history": history,
            "recalled_memories": recalled,
            "new_memories": new_facts,
            "traces": [trace],
            "steps_used": 1,
            "total_prompt_tokens": 0,
            "total_completion_tokens": 0,
            "llm_mode": "live_llm" if self.llm.is_live else "grounded_local",
        }

    def _node_planner(self, state: AgentState) -> dict[str, Any]:
        t0 = time.perf_counter()
        query = state["resolved_query"]
        mode = state.get("mode", "dual_engine")
        traces = list(state.get("traces", []))
        p_tok = state.get("total_prompt_tokens", 0)
        c_tok = state.get("total_completion_tokens", 0)

        comp_rows, covered_names, avail_years = self._covered_summary()
        companies = extract_companies(query)
        years = extract_years(query, available_years=avail_years)
        metrics = extract_metric_columns(query)

        # Ablation modes force RAG-only pipeline for fair Round 1 & Round 2 comparison
        if mode in {"pure_vector", "hybrid_rag"}:
            plan = ResearchPlan(
                intent="rag_only",
                companies=companies,
                years=years,
                metrics=metrics,
                sub_tasks=[f"年报文档检索：{query}"],
                need_sql=False,
                need_rag=True,
                rationale=f"评测对比模式 ({mode})：仅使用年报 RAG 检索链路。",
            )
            traces.append(
                NodeTrace(
                    node="planner",
                    status="ok",
                    latency_ms=round((time.perf_counter() - t0) * 1000, 2),
                    detail=f"mode={mode}, intent=rag_only",
                )
            )
            return {"plan": plan, "traces": traces, "steps_used": state.get("steps_used", 1) + 1}

        # Safety & scope guardrails (adversarial write attempt / uncovered company / out-of-domain)
        if ADVERSARIAL_WRITE_RE.search(query):
            plan = ResearchPlan(
                intent="out_of_scope",
                rationale="检测到高危写操作或数据篡改意图，只读安全护栏直接拦截拒绝。",
            )
            traces.append(
                NodeTrace(
                    node="planner",
                    status="ok",
                    latency_ms=round((time.perf_counter() - t0) * 1000, 2),
                    detail="guardrail_blocked=adversarial_write",
                )
            )
            return {"plan": plan, "traces": traces, "steps_used": state.get("steps_used", 1) + 1}

        # Hot-layer live A-share resolution (covers all 6,000+ A-share stocks without requiring pre-ingestion)
        live_targets: list[dict[str, str]] = []
        if self.settings.enable_live_market:
            live_targets = self.market_client.resolve_stocks_in_query(
                query,
                exclude_names=set(covered_names),
                allow_network=True,
            )

        # Case 1: Pure live A-share company query (not yet in local SQLite/PDF store)
        if live_targets and not companies:
            live_names = [t["company_name"] for t in live_targets]
            plan = ResearchPlan(
                intent="live_market",
                companies=live_names,
                live_companies=live_targets,
                years=years,
                metrics=metrics,
                sub_tasks=[
                    f"热层实时行情与多年度审计财报拉取：{', '.join(live_names)}",
                    f"巨潮最新官方公告检索：{', '.join(live_names)}",
                ],
                need_live=True,
                rationale="目标为全市场 A 股标的（尚未本地深度入库），自动路由至热层实时行情、财报与巨潮公告工具。",
            )
            traces.append(
                NodeTrace(
                    node="planner",
                    status="ok",
                    latency_ms=round((time.perf_counter() - t0) * 1000, 2),
                    detail=f"intent=live_market, live_companies={live_names}",
                )
            )
            return {"plan": plan, "traces": traces, "steps_used": state.get("steps_used", 1) + 1}

        if not companies and not live_targets and (UNCOVERED_ENTITY_RE.search(query) or (not metrics and not FINANCE_SCOPE_RE.search(query))):
            plan = ResearchPlan(
                intent="out_of_scope",
                rationale="目标主体不属于 A 股标的或问题与投研无关，触发防幻觉拒答。",
            )
            traces.append(
                NodeTrace(
                    node="planner",
                    status="ok",
                    latency_ms=round((time.perf_counter() - t0) * 1000, 2),
                    detail="intent=out_of_scope (anti_hallucination_guard)",
                )
            )
            return {"plan": plan, "traces": traces, "steps_used": state.get("steps_used", 1) + 1}

        # Live LLM structured Planner (PydanticAI-style schema validation + retry) with deterministic fallback
        plan: ResearchPlan | None = None
        status: Literal["ok", "fallback"] = "ok"
        if self.llm.is_live:
            try:
                mem_ctx = "\n".join(f"- {m.content}" for m in state.get("recalled_memories", [])) or "无"
                yr_span = f"{avail_years[0]}-{avail_years[-1]}" if len(avail_years) >= 2 else str(avail_years[0])
                covered_str = "、".join(covered_names)
                plan, pt, ct = self.llm.chat_structured(
                    [
                        {
                            "role": "system",
                            "content": (
                                "你是 FinSight-Agent 投研总规划师（Planner）。根据用户问题规划路由：\n"
                                f"- sql_only：精确年度财务指标查询、多公司对比、排序、增速/均值计算（{yr_span}年营收/净利/扣非/毛利率/净利率/ROE/负债率/研发费用/经营现金流/净现比）。\n"
                                "- rag_only：年报原文细节、分红预案、前十名股东、分季度数据、主营业务介绍、核心竞争力、风险因素、审计机构。\n"
                                "- hybrid_research：既需要精确财务指标趋势/对比，又需要结合年报原文或实时行情/估值/公告的深度投研问题（对已覆盖公司优先使用 hybrid_research，严禁仅选 live_market 跳过本地 SQL 与年报 PDF）。\n"
                                "- live_market：仅用于尚未本地入库的全市场其他 A 股标的。\n"
                                "- out_of_scope：与A股财报投研无关的问题。\n"
                                f"当前已覆盖公司（共 {len(covered_names)} 家）：{covered_str}。"
                            ),
                        },
                        {"role": "user", "content": f"用户偏好记忆：\n{mem_ctx}\n\n当前问题：{query}"},
                    ],
                    schema=ResearchPlan,
                    max_retries=1,
                )
                p_tok += pt
                c_tok += ct
                # Normalize extracted entities
                if not plan.companies and companies:
                    plan.companies = companies
                if not plan.years and years:
                    plan.years = years
                plan.need_sql = plan.intent in {"sql_only", "hybrid_research"}
                plan.need_rag = plan.intent in {"rag_only", "hybrid_research"}
                if plan.intent == "hybrid_research" and not plan.rag_subquery:
                    plan.rag_subquery = self._build_rag_subquery(query, plan.companies, plan.years)
            except Exception:
                status = "fallback"
                plan = None

        if plan is None:
            plan = self._rule_based_plan(query, companies, years, metrics)

        # Attach hot-layer live snapshots when comparing local+live stocks OR asking live quote/valuation/announcements
        if self.settings.enable_live_market:
            extra_live: list[dict[str, str]] = list(live_targets)
            if companies and LIVE_MARKET_HINT_RE.search(query):
                code_by_name = {c["company_name"]: c["stock_code"] for c in comp_rows}
                existing_codes = {x["stock_code"] for x in extra_live}
                for cname in companies:
                    code = code_by_name.get(cname)
                    if code and code not in existing_codes:
                        extra_live.append({"stock_code": code, "company_name": cname})
                        existing_codes.add(code)
            if extra_live:
                plan.live_companies = extra_live
                plan.need_live = True
                if companies:
                    # Covered local DB/PDF company + live market hints -> run triple-engine (SQL + Hybrid RAG + Live)
                    plan.intent = "hybrid_research"
                    plan.need_sql = True
                    plan.need_rag = True
                    if not plan.rag_subquery:
                        plan.rag_subquery = self._build_rag_subquery(query, plan.companies, plan.years)
                elif plan.intent in {"sql_only", "rag_only"}:
                    plan.intent = "hybrid_research"
                    plan.need_sql = True
                    plan.need_rag = False
            elif companies and plan.intent == "live_market":
                # Guard against LLM returning live_market for an already-ingested company
                plan.intent = "hybrid_research"
                plan.need_sql = True
                plan.need_rag = True
                if not plan.rag_subquery:
                    plan.rag_subquery = self._build_rag_subquery(query, plan.companies, plan.years)

        traces.append(
            NodeTrace(
                node="planner",
                status=status,
                latency_ms=round((time.perf_counter() - t0) * 1000, 2),
                prompt_tokens=p_tok - state.get("total_prompt_tokens", 0),
                completion_tokens=c_tok - state.get("total_completion_tokens", 0),
                detail=f"intent={plan.intent}, companies={plan.companies}, years={plan.years}",
            )
        )
        return {
            "plan": plan,
            "traces": traces,
            "total_prompt_tokens": p_tok,
            "total_completion_tokens": c_tok,
            "steps_used": state.get("steps_used", 1) + 1,
        }

    @staticmethod
    def _build_rag_subquery(query: str, companies: list[str], years: list[int]) -> str:
        """
        Sub-query decomposition for hybrid research: strip SQL-handled quantitative metric noise
        so the RAG subagent focuses sharply on annual-report disclosures (dividend/audit/shareholder/business).
        """
        focus_terms: list[str] = []
        for pattern, expansion in RAG_FOCUS_KEYWORDS:
            if re.search(pattern, query):
                focus_terms.append(expansion)
        if not focus_terms:
            return query
        # Preserve named entities & specific terms mentioned in query while stripping generic SQL metric noise
        cleaned = re.sub(
            r"结合|分析|评估|的|以及|与|和|营业总收入|营业收入|营收|归母净利润|净利润|资产负债率|研发费用率|研发费用|经营现金流净额|经营活动现金流|销售毛利率|毛利率|净资产收益率|ROE|财务质量|股东回报能力|业绩表现|经营稳定性",
            " ",
            query,
        )
        prefix = " ".join(companies + [f"{y}年" for y in years])
        return re.sub(r"\s+", " ", f"{prefix} {cleaned} {' '.join(focus_terms)}").strip()

    @staticmethod
    def _rule_based_plan(
        query: str,
        companies: list[str],
        years: list[int],
        metrics: list[str],
    ) -> ResearchPlan:
        has_sql = bool(metrics) or bool(SQL_STRONG_RE.search(query))
        has_rag = bool(RAG_STRONG_RE.search(query))
        # Quarterly metrics live in the annual report PDF table rather than annual SQL table
        if re.search(r"分季度|第[一二三四]季度|Q[1-4]", query):
            has_rag = True
            if not (len(years) >= 2 or re.search(r"排名|对比.*公司|平均", query)):
                has_sql = False

        rag_subquery = query
        if has_sql and has_rag:
            intent: Literal["sql_only", "rag_only", "hybrid_research", "out_of_scope"] = "hybrid_research"
            rag_subquery = FinSightAgentOrchestrator._build_rag_subquery(query, companies, years)
            sub_tasks = [
                f"SQL 精确取数：查询 {', '.join(companies) or '全部覆盖公司'} 的核心财务指标",
                f"年报原文定向检索：{rag_subquery}",
            ]
            rationale = "问题同时涉及结构化财务定量指标与年报定性/原文依据，触发并行双引擎深度研报模式。"
        elif has_sql:
            intent = "sql_only"
            sub_tasks = [f"SQL 精确取数与计算：{query}"]
            rationale = "问题聚焦年度结构化财务指标查询、排序或对比，路由至只读 Text-to-SQL 引擎避免数值幻觉。"
        else:
            intent = "rag_only"
            sub_tasks = [f"年报混合检索与重排：{query}"]
            rationale = "问题聚焦年报原文披露（分红/股东/业务/分季度/风险），路由至表格感知混合 RAG 链路。"

        return ResearchPlan(
            intent=intent,
            companies=companies,
            years=years,
            metrics=metrics,
            sub_tasks=sub_tasks,
            rag_subquery=rag_subquery,
            need_sql=intent in {"sql_only", "hybrid_research"},
            need_rag=intent in {"rag_only", "hybrid_research"},
            rationale=rationale,
        )

    def _route_after_planner(self, state: AgentState) -> str:
        if state.get("steps_used", 0) >= self.settings.max_agent_steps:
            return "synthesizer"
        intent = state["plan"].intent
        if intent == "out_of_scope":
            return "synthesizer"
        if intent == "live_market":
            return "live_researcher"
        if intent == "sql_only":
            return "sql_researcher"
        if intent == "rag_only":
            return "rag_researcher"
        return "parallel_research"

    def _run_sql_subtask(self, query: str, plan: ResearchPlan) -> tuple[SqlExecutionResult, list[dict[str, Any]], int, int, NodeTrace]:
        t0 = time.perf_counter()
        sql_res, pt, ct, attempts = self.sql_engine.run_with_reflection(
            query,
            companies=plan.companies or None,
            years=plan.years or None,
        )
        status: Literal["ok", "retry", "error"] = "ok"
        if not sql_res.success:
            status = "error"
        elif len(attempts) > 1:
            status = "retry"
        trace = NodeTrace(
            node="sql_researcher",
            status=status,
            latency_ms=round((time.perf_counter() - t0) * 1000, 2),
            prompt_tokens=pt,
            completion_tokens=ct,
            detail=f"attempts={len(attempts)}, rows={sql_res.row_count}, guardrail={sql_res.guardrail_passed}",
        )
        return sql_res, attempts, pt, ct, trace

    def _run_rag_subtask(self, query: str, plan: ResearchPlan, mode: str) -> tuple[list[RetrievedChunk], NodeTrace]:
        t0 = time.perf_counter()
        effective_query = plan.rag_subquery if (mode == "dual_engine" and plan.rag_subquery) else query
        if mode == "pure_vector":
            hits = self.retriever.retrieve_pure_vector(effective_query, top_k=self.settings.rag_top_k)
        else:
            hits = self.retriever.retrieve_hybrid_rerank(
                effective_query,
                top_k=self.settings.rag_top_k,
                companies=plan.companies or None,
                years=plan.years or None,
            )
        trace = NodeTrace(
            node="rag_researcher",
            status="ok" if hits else "fallback",
            latency_ms=round((time.perf_counter() - t0) * 1000, 2),
            detail=f"mode={mode}, hits={len(hits)}, top_citation={hits[0].chunk.citation_label() if hits else 'none'}",
        )
        return hits, trace

    def _node_sql_researcher(self, state: AgentState) -> dict[str, Any]:
        plan = state["plan"]
        sql_res, attempts, pt, ct, trace = self._run_sql_subtask(state["resolved_query"], plan)
        traces = list(state.get("traces", [])) + [trace]
        return {
            "sql_result": sql_res,
            "sql_attempts": attempts,
            "traces": traces,
            "total_prompt_tokens": state.get("total_prompt_tokens", 0) + pt,
            "total_completion_tokens": state.get("total_completion_tokens", 0) + ct,
            "steps_used": state.get("steps_used", 0) + 1,
        }

    def _route_after_sql(self, state: AgentState) -> str:
        if state.get("steps_used", 0) >= self.settings.max_agent_steps:
            return "synthesizer"
        sql_res = state.get("sql_result")
        if sql_res is None or not sql_res.success or sql_res.row_count == 0:
            return "rag_researcher"
        return "synthesizer"

    def _node_rag_researcher(self, state: AgentState) -> dict[str, Any]:
        hits, trace = self._run_rag_subtask(state["resolved_query"], state["plan"], state.get("mode", "dual_engine"))
        traces = list(state.get("traces", [])) + [trace]
        return {
            "rag_hits": hits,
            "traces": traces,
            "steps_used": state.get("steps_used", 0) + 1,
        }

    def _run_live_subtask(self, plan: ResearchPlan) -> tuple[list[dict[str, Any]], NodeTrace]:
        t0 = time.perf_counter()
        targets = (plan.live_companies or [])[:3]
        snapshots: list[dict[str, Any]] = []
        if targets:
            with ThreadPoolExecutor(max_workers=min(3, len(targets))) as pool:
                futs = [
                    pool.submit(
                        self.market_client.get_snapshot,
                        t["stock_code"],
                        t.get("company_name"),
                    )
                    for t in targets
                ]
                for fut in futs:
                    try:
                        snapshots.append(fut.result())
                    except Exception:
                        continue
        names = [f"{s['company_name']}({s['stock_code']})" for s in snapshots]
        trace = NodeTrace(
            node="live_researcher",
            status="ok" if snapshots else "fallback",
            latency_ms=round((time.perf_counter() - t0) * 1000, 2),
            detail=f"stocks={names}, quotes={sum(1 for s in snapshots if s.get('quote'))}, fins={sum(len(s.get('financials') or []) for s in snapshots)}",
        )
        return snapshots, trace

    def _node_live_researcher(self, state: AgentState) -> dict[str, Any]:
        snapshots, trace = self._run_live_subtask(state["plan"])
        traces = list(state.get("traces", [])) + [trace]
        return {
            "live_snapshots": snapshots,
            "traces": traces,
            "steps_used": state.get("steps_used", 0) + 1,
        }

    def _node_parallel_research(self, state: AgentState) -> dict[str, Any]:
        """DeerFlow-inspired parallel subagent fan-out: run SQL + RAG + optional Live Market concurrently."""
        t0 = time.perf_counter()
        query = state["resolved_query"]
        plan = state["plan"]
        mode = state.get("mode", "dual_engine")

        with ThreadPoolExecutor(max_workers=3) as pool:
            f_sql = pool.submit(self._run_sql_subtask, query, plan)
            f_rag = pool.submit(self._run_rag_subtask, query, plan, mode)
            f_live = pool.submit(self._run_live_subtask, plan) if plan.need_live and plan.live_companies else None
            sql_res, attempts, pt, ct, sql_trace = f_sql.result()
            rag_hits, rag_trace = f_rag.result()
            live_snapshots, live_trace = f_live.result() if f_live is not None else ([], None)

        wall_ms = round((time.perf_counter() - t0) * 1000, 2)
        live_part = f" || live={len(live_snapshots)} ({live_trace.latency_ms}ms)" if live_trace else ""
        fanout_trace = NodeTrace(
            node="parallel_research",
            status="ok",
            latency_ms=wall_ms,
            detail=f"sql_rows={sql_res.row_count} ({sql_trace.latency_ms}ms) || rag_hits={len(rag_hits)} ({rag_trace.latency_ms}ms){live_part}",
        )
        traces = list(state.get("traces", [])) + [sql_trace, rag_trace]
        if live_trace:
            traces.append(live_trace)
        traces.append(fanout_trace)
        return {
            "sql_result": sql_res,
            "sql_attempts": attempts,
            "rag_hits": rag_hits,
            "live_snapshots": live_snapshots,
            "traces": traces,
            "total_prompt_tokens": state.get("total_prompt_tokens", 0) + pt,
            "total_completion_tokens": state.get("total_completion_tokens", 0) + ct,
            "steps_used": state.get("steps_used", 0) + 1,
        }

    def _node_evidence_verifier(self, state: AgentState) -> dict[str, Any]:
        """Quality gate + circuit breaker: retry broadened RAG if hybrid research returned empty docs."""
        t0 = time.perf_counter()
        rag_hits = list(state.get("rag_hits") or [])
        plan = state["plan"]
        steps = state.get("steps_used", 0)
        status: Literal["ok", "retry"] = "ok"

        if not rag_hits and steps < self.settings.max_agent_steps:
            # Broaden retrieval without year filter as safe fallback
            rag_hits = self.retriever.retrieve_hybrid_rerank(
                state["resolved_query"],
                top_k=self.settings.rag_top_k,
                companies=plan.companies or None,
                years=None,
            )
            status = "retry"

        trace = NodeTrace(
            node="evidence_verifier",
            status=status,
            latency_ms=round((time.perf_counter() - t0) * 1000, 2),
            detail=f"steps={steps + 1}/{self.settings.max_agent_steps}, verified_rag={len(rag_hits)}",
        )
        return {
            "rag_hits": rag_hits,
            "traces": list(state.get("traces", [])) + [trace],
            "steps_used": steps + 1,
        }

    def _node_synthesizer(self, state: AgentState) -> dict[str, Any]:
        t0 = time.perf_counter()
        plan = state["plan"]
        sql_res = state.get("sql_result")
        rag_hits = state.get("rag_hits") or []
        live_snapshots = state.get("live_snapshots") or []
        memories = state.get("recalled_memories") or []
        traces = list(state.get("traces", []))
        p_tok = state.get("total_prompt_tokens", 0)
        c_tok = state.get("total_completion_tokens", 0)

        citations = self._build_citations(sql_res, rag_hits, live_snapshots)

        if plan.intent == "out_of_scope":
            answer = self._out_of_scope_answer(plan)
            ttft = round((time.perf_counter() - t0) * 1000, 2)
            traces.append(NodeTrace(node="synthesizer", status="ok", latency_ms=ttft, detail="out_of_scope_guardrail"))
            return {"answer": answer, "citations": citations, "traces": traces, "ttft_ms": ttft}

        if self.llm.is_live:
            answer, pt, ct, ttft = self._synthesize_with_llm(state["query"], plan, sql_res, rag_hits, memories, live_snapshots)
            p_tok += pt
            c_tok += ct
            detail = "live_llm_synthesized"
        else:
            answer = self._synthesize_grounded_local(state["query"], plan, sql_res, rag_hits, memories, live_snapshots)
            ttft = round((time.perf_counter() - t0) * 1000, 2)
            detail = "grounded_local_synthesized"

        traces.append(
            NodeTrace(
                node="synthesizer",
                status="ok",
                latency_ms=round((time.perf_counter() - t0) * 1000, 2),
                prompt_tokens=p_tok - state.get("total_prompt_tokens", 0),
                completion_tokens=c_tok - state.get("total_completion_tokens", 0),
                detail=detail,
            )
        )
        return {
            "answer": answer,
            "citations": citations,
            "traces": traces,
            "total_prompt_tokens": p_tok,
            "total_completion_tokens": c_tok,
            "ttft_ms": ttft,
            "steps_used": state.get("steps_used", 0) + 1,
        }

    # ---------------------- Helpers ----------------------

    @staticmethod
    def _build_citations(
        sql_res: SqlExecutionResult | None,
        rag_hits: list[RetrievedChunk],
        live_snapshots: list[dict[str, Any]] | None = None,
    ) -> list[Citation]:
        citations: list[Citation] = []
        if sql_res and sql_res.success and sql_res.row_count > 0:
            citations.append(
                Citation(
                    source_type="financial_db",
                    label=f"[财务数据库: financial_annual_metrics | {sql_res.row_count}条记录]",
                    excerpt=sql_res.sql,
                )
            )
        for snap in (live_snapshots or []):
            code = snap.get("stock_code", "")
            name = snap.get("company_name", code)
            q = snap.get("quote") or {}
            q_part = (
                f"现价 {q.get('price')} 元 ({q.get('change_pct')}%), PE(TTM) {q.get('pe_ttm')}, PB {q.get('pb')}, 总市值 {q.get('total_mkt_cap_yi')} 亿"
                if q
                else "实时财报与公告"
            )
            citations.append(
                Citation(
                    source_type="live_market",
                    label=f"[实时行情与财报: {name} ({code})]",
                    company=name,
                    stock_code=code,
                    excerpt=f"{q_part} · 拉取时间 {snap.get('fetched_at', '')}",
                )
            )
            for ann in (snap.get("announcements") or [])[:2]:
                raw_title = str(ann.get("title") or "").strip()
                short_title = raw_title if len(raw_title) <= 18 else raw_title[:18] + "…"
                label_text = f"{ann.get('publish_date', '')} · {short_title or name}"
                citations.append(
                    Citation(
                        source_type="live_market",
                        label=f"[巨潮公告 {label_text}]",
                        company=name,
                        stock_code=code,
                        url=ann.get("pdf_url", ""),
                        excerpt=raw_title,
                    )
                )
        seen: set[tuple[str, int, int]] = set()
        for h in rag_hits:
            c = h.chunk
            key = (c.company, c.fiscal_year, c.page_num)
            if key in seen:
                continue
            seen.add(key)
            snippet = re.sub(r"\s+", " ", c.content).strip()[:180]
            citations.append(
                Citation(
                    source_type="annual_report",
                    label=c.citation_label(),
                    company=c.company,
                    fiscal_year=c.fiscal_year,
                    page_num=c.page_num,
                    excerpt=snippet,
                )
            )
        return citations

    @staticmethod
    def _format_live_snapshots_markdown(live_snapshots: list[dict[str, Any]]) -> str:
        if not live_snapshots:
            return ""
        blocks: list[str] = []
        for snap in live_snapshots:
            name = snap.get("company_name", "")
            code = snap.get("stock_code", "")
            q = snap.get("quote") or {}
            fins = snap.get("financials") or []
            ana = snap.get("analytics") or {}
            anns = snap.get("announcements") or []
            lines = [f"#### {name}（{code} · {snap.get('exchange', '')}）实时与财务快照"]
            if q:
                lines.append(
                    f"- **实时行情（{q.get('updated_at', '')}）**：现价 **{q.get('price')} 元**（涨跌幅 **{q.get('change_pct')}%**），"
                    f"总市值 **{q.get('total_mkt_cap_yi')} 亿元**，PE(TTM) **{q.get('pe_ttm')}**，PB **{q.get('pb')}**，换手率 {q.get('turnover_pct')}%。"
                )
            if fins:
                lines.append(
                    "| 财年 | 营业总收入(亿) | 营收同比(%) | 归母净利润(亿) | 净利同比(%) | 毛利率(%) | ROE(%) | 经营现金流(亿) | 负债率(%) |"
                )
                lines.append("| --- | --- | --- | --- | --- | --- | --- | --- | --- |")
                for r in fins:
                    vals = [
                        str(r.get("fiscal_year", "—")),
                        "—" if r.get("revenue_yi") is None else str(r.get("revenue_yi")),
                        "—" if r.get("revenue_yoy_pct") is None else str(r.get("revenue_yoy_pct")),
                        "—" if r.get("net_profit_yi") is None else str(r.get("net_profit_yi")),
                        "—" if r.get("net_profit_yoy_pct") is None else str(r.get("net_profit_yoy_pct")),
                        "—" if r.get("gross_margin_pct") is None else str(r.get("gross_margin_pct")),
                        "—" if r.get("roe_pct") is None else str(r.get("roe_pct")),
                        "—" if r.get("operating_cashflow_yi") is None else str(r.get("operating_cashflow_yi")),
                        "—" if r.get("debt_ratio_pct") is None else str(r.get("debt_ratio_pct")),
                    ]
                    lines.append("| " + " | ".join(vals) + " |")
            if ana.get("revenue_cagr_pct") is not None:
                lines.append(
                    f"- **确定性财务计算（{ana.get('year_span')}）**：营收复合增速 **{ana.get('revenue_cagr_pct'):+.2f}%**，"
                    f"归母净利累计变动 **{ana.get('net_profit_delta_yi', 0):+.2f} 亿元**，最新净现比 **{ana.get('latest_cash_to_profit', '—')}**。"
                )
            if anns:
                lines.append("- **巨潮最新官方公告**：")
                for a in anns[:5]:
                    lines.append(f"  - `{a.get('publish_date', '')}` {a.get('title', '')}")
            blocks.append("\n".join(lines))
        return "\n\n".join(blocks)

    @staticmethod
    def _format_sql_markdown(sql_res: SqlExecutionResult) -> str:
        if not sql_res.rows:
            return ""
        headers = [COLUMN_LABELS_ZH.get(c, c) for c in sql_res.columns]
        lines = [
            "| " + " | ".join(headers) + " |",
            "| " + " | ".join(["---"] * len(headers)) + " |",
        ]
        for row in sql_res.rows[:15]:
            vals = ["—" if row.get(c) is None else str(row.get(c)) for c in sql_res.columns]
            lines.append("| " + " | ".join(vals) + " |")
        return "\n".join(lines)

    def _out_of_scope_answer(self, plan: ResearchPlan) -> str:
        is_sec_block = "高危写操作" in plan.rationale or "只读" in plan.rationale
        if is_sec_block:
            return (
                "**[只读安全护栏拦截]** 拒绝执行任何数据修改、删除或 DDL/DML 写操作。"
                "FinSight-Agent 仅允许对授权财报表执行只读 `SELECT` 查询，保障财务库完整性与安全边界。"
            )
        comp_rows, names, years = self._covered_summary()
        comp_display = (
            "、".join(f"{c['company_name']}（{c['stock_code']}）" for c in comp_rows)
            if comp_rows
            else "、".join(names)
        )
        yr_span = f"{years[0]}–{years[-1]}" if len(years) >= 2 else str(years[0])
        return (
            "**[防幻觉边界拒答]** 未在当前覆盖库中检索到该目标主体或问题超出 A 股财报投研范围，系统拒绝编造数据。\n\n"
            f"当前已入库覆盖 **{comp_display}** 共 {len(names)} 家 A 股公司的 {yr_span} 年审计财务数据与官方年度报告摘要（支持通过“添加标的”随时接入更多公司与新财年）。"
        )

    def _build_synthesis_messages(
        self,
        query: str,
        sql_res: SqlExecutionResult | None,
        rag_hits: list[RetrievedChunk],
        memories: list[MemoryFact],
        live_snapshots: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, str]]:
        sql_block = (
            f"SQL 语句：`{sql_res.sql}`\n查询结果：\n{self._format_sql_markdown(sql_res)}"
            if (sql_res and sql_res.success and sql_res.rows)
            else "无本地 SQL 查询结果"
        )
        rag_block = (
            "\n\n".join(f"{h.chunk.citation_label()} ({h.chunk.chunk_type}):\n{h.chunk.content[:900]}" for h in rag_hits[:4])
            if rag_hits
            else "无本地年报原文片段"
        )
        live_block = self._format_live_snapshots_markdown(live_snapshots or []) or "无实时行情/热层财报数据"
        mem_block = "\n".join(f"- {m.content}" for m in memories) if memories else "无"

        return [
            {
                "role": "system",
                "content": (
                    "你是资深 A 股基本面投研分析师。严格遵守以下纪律：\n"
                    "1. 所有数字必须 100% 来自给定的 SQL 结果、实时行情/财报快照或年报原文片段，严禁编造任何数据。\n"
                    "2. 引用本地年报原文结论时，必须在句末附带精确页码溯源，格式如 [贵州茅台 2025年报 P4]；引用实时数据时注明行情/公告日期。\n"
                    "3. 如用户有偏好记忆（如注重现金流/研发/稳健防御），在结论中自然呼应。\n"
                    "4. 用简洁清晰的 Markdown 结构输出：核心结论、关键数据表、年报/公告依据、多空视角与风险提示。"
                ),
            },
            {
                "role": "user",
                "content": (
                    f"用户问题：{query}\n\n"
                    f"【用户长期偏好记忆】\n{mem_block}\n\n"
                    f"【只读财务库 SQL 查询结果】\n{sql_block}\n\n"
                    f"【全市场热层实时行情、财报与巨潮最新公告】\n{live_block}\n\n"
                    f"【本地年报原文混合检索证据】\n{rag_block}"
                ),
            },
        ]

    def _synthesize_with_llm(
        self,
        query: str,
        plan: ResearchPlan,
        sql_res: SqlExecutionResult | None,
        rag_hits: list[RetrievedChunk],
        memories: list[MemoryFact],
        live_snapshots: list[dict[str, Any]] | None = None,
    ) -> tuple[str, int, int, float]:
        messages = self._build_synthesis_messages(query, sql_res, rag_hits, memories, live_snapshots)
        t0 = time.perf_counter()
        res = self.llm.chat(messages, temperature=0.1, max_tokens=1600)
        ttft = round((time.perf_counter() - t0) * 1000, 2)
        return res.text.strip(), res.prompt_tokens, res.completion_tokens, ttft

    @staticmethod
    def _clean_pdf_prose(text: str) -> str:
        """Remove CNINFO running page headers, mid-sentence PDF hard linebreaks, and leading broken fragments."""
        clean = re.sub(r"^【[^】]+】\s*", "", text).strip()
        # Strip repeated CNINFO running header lines like "科大讯飞股份有限公司2025年年度报告摘要"
        clean = re.sub(r"^[^\n]{2,36}202\d\s*年年度报告摘要\s*\n?", "", clean)
        clean = re.sub(r"\n[^\n]{2,36}202\d\s*年年度报告摘要\s*\n", "\n", clean)
        # Drop orphaned trailing sentence fragment at the very start of a mid-page chunk (e.g. '界”。\n')
        clean = re.sub(r"^[^\n。！？；]{1,12}[”\"』）\)。！？]\s*\n+", "", clean)
        # Join PDF hard-wrapped Chinese lines inside the same paragraph while preserving true paragraph breaks
        lines = [ln.strip() for ln in clean.splitlines() if ln.strip()]
        merged: list[str] = []
        for ln in lines:
            if not merged:
                merged.append(ln)
            elif re.match(r"^(第[一二三四五六七八九十]+节|[一二三四五六七八九十]+、|（[一二三四五六七八九十\d]+）|\d+[\.\、])", ln):
                merged.append("\n" + ln)
            elif merged[-1].endswith(("。", "；", "：", "！", "？")):
                merged.append("\n" + ln)
            else:
                # Join broken Chinese text seamlessly without adding stray spaces between CJK chars
                if re.search(r"[\u4e00-\u9fff]$", merged[-1]) and re.match(r"^[\u4e00-\u9fff]", ln):
                    merged[-1] += ln
                else:
                    merged[-1] += " " + ln
        return "".join(merged).strip()

    @staticmethod
    def _extract_focused_excerpt(content: str, query: str, is_table: bool) -> str:
        """Trim noisy boilerplate, unwrap PDF hard linebreaks, and center narrative excerpts cleanly."""
        if is_table:
            clean = re.sub(r"^【[^】]+】\s*", "", content).strip()
            return clean[:900] + ("..." if len(clean) > 900 else "")
        from app.rag.embeddings import tokenize_cn

        clean = FinSightAgentOrchestrator._clean_pdf_prose(content)
        if len(clean) <= 480:
            return clean
        stop = {
            "公司", "年度", "报告", "分析", "结合", "以及", "多少", "什么", "情况", "进行",
            "请附", "年报", "页码", "财务", "财务报告", "年度报告", "哪家", "出具", "亿元",
        } | set(COMPANY_ALIASES.values()) | {str(y) for y in range(2015, 2036)}
        keywords = [t for t in tokenize_cn(query) if len(t) >= 2 and t not in stop and not t.isdigit()]
        best_pos = -1
        for kw in sorted(set(keywords), key=len, reverse=True):
            pos = clean.find(kw)
            if pos != -1:
                best_pos = pos
                break
        if len(clean) <= 560 or best_pos <= 220:
            return clean[:560].rstrip("，、 ") + ("…" if len(clean) > 560 else "")
        sentence_start = max(
            clean.rfind("。", 0, best_pos),
            clean.rfind("\n", 0, best_pos),
            clean.rfind("；", 0, best_pos),
        )
        start = sentence_start + 1 if (sentence_start != -1 and best_pos - sentence_start <= 160) else max(0, best_pos - 80)
        end = min(len(clean), start + 480)
        prefix = "…" if start > 0 and sentence_start == -1 else ""
        suffix = "…" if end < len(clean) else ""
        return f"{prefix}{clean[start:end].strip()}{suffix}"

    @staticmethod
    def _build_quantitative_insight(sql_res: SqlExecutionResult) -> str:
        """Compute deterministic financial trend/ranking insights (CAGR, delta, leader) from SQL rows."""
        rows = sql_res.rows
        if not rows:
            return ""
        # Case 1: Single-company multi-year trend
        companies = {r.get("company_name") for r in rows if r.get("company_name")}
        years = [r.get("fiscal_year") for r in rows if isinstance(r.get("fiscal_year"), int)]
        if len(companies) == 1 and len(years) >= 2:
            ordered = sorted(rows, key=lambda r: r.get("fiscal_year", 0))
            first, last = ordered[0], ordered[-1]
            comp = first.get("company_name", "")
            y0, y1 = first["fiscal_year"], last["fiscal_year"]
            n_years = max(1, y1 - y0)
            insights: list[str] = []
            if first.get("revenue_yi") and last.get("revenue_yi") and first["revenue_yi"] > 0:
                cagr = ((last["revenue_yi"] / first["revenue_yi"]) ** (1.0 / n_years) - 1.0) * 100.0
                insights.append(
                    f"营业总收入由 {y0} 年 **{first['revenue_yi']} 亿元** 变动至 {y1} 年 **{last['revenue_yi']} 亿元**（{n_years} 年复合增速 **{cagr:+.2f}%**）"
                )
            if first.get("net_profit_yi") is not None and last.get("net_profit_yi") is not None:
                delta = last["net_profit_yi"] - first["net_profit_yi"]
                insights.append(
                    f"归母净利润由 **{first['net_profit_yi']} 亿元** 变动至 **{last['net_profit_yi']} 亿元**（累计变化 **{delta:+.2f} 亿元**）"
                )
            if first.get("operating_cashflow_yi") is not None and last.get("operating_cashflow_yi") is not None:
                insights.append(
                    f"经营现金流净额由 **{first['operating_cashflow_yi']} 亿元** 变动至 **{last['operating_cashflow_yi']} 亿元**"
                )
            if insights:
                return f"**{comp}（{y0}–{y1}）趋势洞察**：" + "；".join(insights) + "。"

        # Case 2: Multi-company comparison or single-year snapshot
        lead = rows[0]
        parts = [
            f"{COLUMN_LABELS_ZH.get(col, col)}为 **{lead[col]}**"
            for col in sql_res.columns
            if col != "stock_code" and lead.get(col) is not None
        ]
        summary = f"依据审计财务库查询（共 {sql_res.row_count} 条记录），居首记录为：" + "、".join(parts[:6]) + "。"
        if len(rows) >= 2 and lead.get("company_name") != rows[-1].get("company_name"):
            tail = rows[-1]
            metric_cols = [c for c in sql_res.columns if c not in {"company_name", "stock_code", "fiscal_year", "industry"}]
            if metric_cols and lead.get(metric_cols[0]) is not None and tail.get(metric_cols[0]) is not None:
                m_lbl = COLUMN_LABELS_ZH.get(metric_cols[0], metric_cols[0])
                summary += f" 对比区间内，**{lead['company_name']}**（{lead[metric_cols[0]]}）与 **{tail['company_name']}**（{tail[metric_cols[0]]}）在「{m_lbl}」上呈现明显分化。"
        return summary

    def _synthesize_grounded_local(
        self,
        query: str,
        plan: ResearchPlan,
        sql_res: SqlExecutionResult | None,
        rag_hits: list[RetrievedChunk],
        memories: list[MemoryFact],
        live_snapshots: list[dict[str, Any]] | None = None,
    ) -> str:
        sections: list[str] = []

        # 0) Hot-layer live market & audited financials (for any A-share stock)
        if live_snapshots:
            live_md = self._format_live_snapshots_markdown(live_snapshots)
            sections.append(f"### 全市场实时行情、多年度财报与最新公告\n{live_md}")

        # 1) Quantitative SQL findings with deterministic financial trend insights
        if sql_res and sql_res.success and sql_res.rows:
            md_table = self._format_sql_markdown(sql_res)
            insight = self._build_quantitative_insight(sql_res)
            sections.append(
                f"### 1. 核心财务指标与趋势分析\n"
                f"{insight} [财务数据库: financial_annual_metrics]\n\n{md_table}"
            )

        # 2) Annual report RAG findings with smart keyword-focused excerpts & mandatory page citations
        if rag_hits:
            bullet_lines = []
            for idx, h in enumerate(rag_hits[:3], start=1):
                c = h.chunk
                excerpt = self._extract_focused_excerpt(c.content, plan.rag_subquery or query, c.chunk_type == "table")
                bullet_lines.append(
                    f"**年报证据 {idx}** {c.citation_label()} · *{c.section}*（相关性 `{h.rerank_score:.2f}`）\n{excerpt}"
                )
            heading = "### 2. 官方年报原文依据与页码溯源" if sections else "### 官方年报原文检索与页码溯源"
            sections.append(heading + "\n" + "\n\n".join(bullet_lines))

        if not sections:
            _, names, years = self._covered_summary()
            yr_span = f"{years[0]}–{years[-1]}" if len(years) >= 2 else str(years[0])
            sections.append(
                f"未能在当前已入库的 {len(names)} 家 A 股公司财报数据与年报摘要中检索到直接匹配的依据，建议明确公司名称或财年（{yr_span}）。"
            )

        if memories:
            mem_note = "；".join(m.content for m in memories[:2])
            sections.append(f"### 3. 结合长期投研偏好\n已按您的个人偏好（{mem_note}）自动对齐分析重点。")

        sections.append("> *数据来源：巨潮资讯网官方年度报告摘要 PDF 与 AkShare 审计财务报表；当前为本地证据综合模式（配置 API Key 后可切换大模型深度撰写），不构成投资建议。*")
        return "\n\n".join(sections)

    # ---------------------- Public Entrypoints ----------------------

    def run(self, req: ChatRequest) -> ChatResponse:
        t0 = time.perf_counter()
        llm_mode: Literal["live_llm", "grounded_local"] = "live_llm" if self.llm.is_live else "grounded_local"

        if req.use_cache:
            cached = self.session_store.get_cached_response(req.query, req.mode, req.user_id, llm_mode)
            if cached is not None:
                resp = ChatResponse(**cached)
                resp.cache_hit = True
                resp.total_latency_ms = round((time.perf_counter() - t0) * 1000, 2)
                resp.ttft_ms = resp.total_latency_ms
                return resp

        final_state: AgentState = self.graph.invoke(
            {
                "query": req.query,
                "user_id": req.user_id,
                "session_id": req.session_id,
                "mode": req.mode,
            }
        )

        total_ms = round((time.perf_counter() - t0) * 1000, 2)
        plan: ResearchPlan = final_state["plan"]
        resp = ChatResponse(
            answer=final_state["answer"],
            intent=plan.intent,
            plan=plan,
            sql_result=final_state.get("sql_result"),
            citations=final_state.get("citations", []),
            recalled_memories=final_state.get("recalled_memories", []),
            traces=final_state.get("traces", []),
            total_latency_ms=total_ms,
            ttft_ms=final_state.get("ttft_ms", total_ms),
            total_prompt_tokens=final_state.get("total_prompt_tokens", 0),
            total_completion_tokens=final_state.get("total_completion_tokens", 0),
            cache_hit=False,
            llm_mode=final_state.get("llm_mode", llm_mode),
            steps_used=final_state.get("steps_used", 0),
        )

        self.session_store.append_turn(req.session_id, req.query, resp.answer)
        if req.use_cache:
            self.session_store.set_cached_response(req.query, req.mode, req.user_id, llm_mode, resp.model_dump())
        return resp

    def stream_events(self, req: ChatRequest) -> Iterator[tuple[str, Any]]:
        """True end-to-end streaming: emits LangGraph node updates live and streams LLM tokens via stream_chat."""
        t0 = time.perf_counter()
        llm_mode: Literal["live_llm", "grounded_local"] = "live_llm" if self.llm.is_live else "grounded_local"

        if req.use_cache:
            cached = self.session_store.get_cached_response(req.query, req.mode, req.user_id, llm_mode)
            if cached is not None:
                resp = ChatResponse(**cached)
                if resp.plan is not None:
                    yield ("plan", resp.plan.model_dump())
                for trace in resp.traces:
                    yield ("trace", trace.model_dump())
                if resp.sql_result is not None:
                    yield ("sql", resp.sql_result.model_dump())
                if resp.citations:
                    yield ("citations", [c.model_dump() for c in resp.citations])
                ttft_ms = round((time.perf_counter() - t0) * 1000, 2)
                yield ("token", {"delta": resp.answer})
                yield (
                    "done",
                    {
                        "intent": resp.intent,
                        "cache_hit": True,
                        "llm_mode": resp.llm_mode,
                        "steps_used": resp.steps_used,
                        "ttft_ms": ttft_ms,
                        "total_latency_ms": round((time.perf_counter() - t0) * 1000, 2),
                        "total_prompt_tokens": resp.total_prompt_tokens,
                        "total_completion_tokens": resp.total_completion_tokens,
                        "recalled_memories": [m.model_dump() for m in resp.recalled_memories],
                    },
                )
                return

        state: AgentState = {
            "query": req.query,
            "user_id": req.user_id,
            "session_id": req.session_id,
            "mode": req.mode,
        }
        emitted_traces = 0

        # 1. Stream LangGraph research nodes incrementally as each completes
        for update in self.research_graph.stream(state, stream_mode="updates"):
            for _node_name, patch in update.items():
                if not isinstance(patch, dict):
                    continue
                state.update(patch)
                if "plan" in patch and patch["plan"] is not None:
                    yield ("plan", patch["plan"].model_dump())
                traces_now = state.get("traces", [])
                while emitted_traces < len(traces_now):
                    yield ("trace", traces_now[emitted_traces].model_dump())
                    emitted_traces += 1
                if "sql_result" in patch and patch["sql_result"] is not None:
                    yield ("sql", patch["sql_result"].model_dump())

        plan: ResearchPlan = state["plan"]
        sql_res = state.get("sql_result")
        rag_hits = state.get("rag_hits") or []
        live_snapshots = state.get("live_snapshots") or []
        memories = state.get("recalled_memories") or []
        citations = self._build_citations(sql_res, rag_hits, live_snapshots)
        if citations:
            yield ("citations", [c.model_dump() for c in citations])

        # 2. Stream final synthesis tokens incrementally (real LLM SSE when live, section stream offline)
        t_syn = time.perf_counter()
        first_token_ms: float | None = None
        chunks: list[str] = []
        syn_detail = "grounded_local_streamed"

        if plan.intent == "out_of_scope":
            answer = self._out_of_scope_answer(plan)
            first_token_ms = round((time.perf_counter() - t0) * 1000, 2)
            chunks.append(answer)
            yield ("token", {"delta": answer})
            syn_detail = "out_of_scope_guardrail"
        elif self.llm.is_live:
            messages = self._build_synthesis_messages(req.query, sql_res, rag_hits, memories, live_snapshots)
            syn_detail = "live_llm_streamed"
            try:
                for delta in self.llm.stream_chat(messages, temperature=0.1, max_tokens=self.settings.llm_max_tokens):
                    if not delta:
                        continue
                    if first_token_ms is None:
                        first_token_ms = round((time.perf_counter() - t0) * 1000, 2)
                    chunks.append(delta)
                    yield ("token", {"delta": delta})
            except Exception:
                if not chunks:
                    fallback = self._synthesize_grounded_local(req.query, plan, sql_res, rag_hits, memories, live_snapshots)
                    first_token_ms = round((time.perf_counter() - t0) * 1000, 2)
                    chunks.append(fallback)
                    yield ("token", {"delta": fallback})
                    syn_detail = "live_llm_stream_fallback"
        else:
            local_answer = self._synthesize_grounded_local(req.query, plan, sql_res, rag_hits, memories, live_snapshots)
            paragraphs = local_answer.split("\n\n")
            for idx, para in enumerate(paragraphs):
                piece = para if idx == 0 else f"\n\n{para}"
                if first_token_ms is None:
                    first_token_ms = round((time.perf_counter() - t0) * 1000, 2)
                chunks.append(piece)
                yield ("token", {"delta": piece})

        full_answer = "".join(chunks).strip()
        syn_trace = NodeTrace(
            node="synthesizer",
            status="ok",
            latency_ms=round((time.perf_counter() - t_syn) * 1000, 2),
            detail=syn_detail,
        )
        all_traces = list(state.get("traces", [])) + [syn_trace]
        yield ("trace", syn_trace.model_dump())

        steps_used = state.get("steps_used", 0) + (0 if plan.intent == "out_of_scope" else 1)
        total_ms = round((time.perf_counter() - t0) * 1000, 2)
        ttft_ms = first_token_ms if first_token_ms is not None else total_ms

        resp = ChatResponse(
            answer=full_answer,
            intent=plan.intent,
            plan=plan,
            sql_result=sql_res,
            citations=citations,
            recalled_memories=memories,
            traces=all_traces,
            total_latency_ms=total_ms,
            ttft_ms=ttft_ms,
            total_prompt_tokens=state.get("total_prompt_tokens", 0),
            total_completion_tokens=state.get("total_completion_tokens", 0),
            cache_hit=False,
            llm_mode=state.get("llm_mode", llm_mode),
            steps_used=steps_used,
        )
        self.session_store.append_turn(req.session_id, req.query, resp.answer)
        if req.use_cache:
            self.session_store.set_cached_response(req.query, req.mode, req.user_id, llm_mode, resp.model_dump())

        yield (
            "done",
            {
                "intent": resp.intent,
                "cache_hit": False,
                "llm_mode": resp.llm_mode,
                "steps_used": resp.steps_used,
                "ttft_ms": resp.ttft_ms,
                "total_latency_ms": resp.total_latency_ms,
                "total_prompt_tokens": resp.total_prompt_tokens,
                "total_completion_tokens": resp.total_completion_tokens,
                "recalled_memories": [m.model_dump() for m in resp.recalled_memories],
            },
        )
