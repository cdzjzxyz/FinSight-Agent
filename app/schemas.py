"""Strongly-typed Pydantic models for FinSight-Agent API, RAG, SQL, Memory & Observability."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal
from pydantic import BaseModel, Field


class DocumentChunk(BaseModel):
    """A single parsed unit from an A-share annual report PDF."""

    chunk_id: str
    company: str
    stock_code: str
    fiscal_year: int
    page_num: int
    section: str = "正文"
    chunk_type: Literal["text", "table"] = "text"
    content: str
    source_file: str = ""

    def citation_label(self) -> str:
        return f"[{self.company} {self.fiscal_year}年报 P{self.page_num}]"


class RetrievedChunk(BaseModel):
    chunk: DocumentChunk
    vector_score: float = 0.0
    bm25_score: float = 0.0
    fused_score: float = 0.0
    rerank_score: float = 0.0


class SqlExecutionResult(BaseModel):
    sql: str
    success: bool
    columns: list[str] = Field(default_factory=list)
    rows: list[dict[str, Any]] = Field(default_factory=list)
    row_count: int = 0
    error: str = ""
    latency_ms: float = 0.0
    attempt: int = 1
    guardrail_passed: bool = True


class NodeTrace(BaseModel):
    node: str
    status: Literal["ok", "fallback", "retry", "error"] = "ok"
    latency_ms: float
    prompt_tokens: int = 0
    completion_tokens: int = 0
    detail: str = ""


class ResearchPlan(BaseModel):
    """DeerFlow-inspired structured research plan produced by Planner."""

    intent: Literal["sql_only", "rag_only", "hybrid_research", "live_market", "out_of_scope"]
    companies: list[str] = Field(default_factory=list)
    live_companies: list[dict[str, str]] = Field(default_factory=list)
    years: list[int] = Field(default_factory=list)
    metrics: list[str] = Field(default_factory=list)
    sub_tasks: list[str] = Field(default_factory=list)
    rag_subquery: str = ""
    need_sql: bool = False
    need_rag: bool = False
    need_live: bool = False
    rationale: str = ""


class Citation(BaseModel):
    source_type: Literal["annual_report", "financial_db", "live_market"]
    label: str
    company: str = ""
    stock_code: str = ""
    fiscal_year: int | None = None
    page_num: int | None = None
    url: str = ""
    excerpt: str = ""


class MemoryFact(BaseModel):
    fact_id: str
    user_id: str
    category: Literal["watchlist", "metric_preference", "risk_profile", "general"] = "general"
    content: str
    updated_at: str = Field(default_factory=lambda: datetime.now().isoformat(timespec="seconds"))


class ChatRequest(BaseModel):
    query: str = Field(..., min_length=1, max_length=2000)
    session_id: str = Field(default="default-session", max_length=128)
    user_id: str = Field(default="default-user", max_length=128)
    mode: Literal["auto", "dual_engine", "hybrid_rag", "pure_vector"] = "dual_engine"
    use_cache: bool = True


class ChatResponse(BaseModel):
    answer: str
    intent: str
    plan: ResearchPlan | None = None
    sql_result: SqlExecutionResult | None = None
    citations: list[Citation] = Field(default_factory=list)
    recalled_memories: list[MemoryFact] = Field(default_factory=list)
    traces: list[NodeTrace] = Field(default_factory=list)
    total_latency_ms: float = 0.0
    ttft_ms: float = 0.0
    total_prompt_tokens: int = 0
    total_completion_tokens: int = 0
    cache_hit: bool = False
    llm_mode: Literal["live_llm", "grounded_local"] = "grounded_local"
    steps_used: int = 0
