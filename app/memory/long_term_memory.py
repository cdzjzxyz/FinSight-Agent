"""Mem0-inspired persistent long-term user preference memory with conflict updates."""

from __future__ import annotations

from contextlib import closing
import hashlib
import re
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Literal

from app.config import Settings, get_settings
from app.schemas import MemoryFact

KNOWN_COMPANIES = ["贵州茅台", "宁德时代", "比亚迪", "美的集团", "科大讯飞", "恒瑞医药"]
METRIC_PREF_KEYWORDS = {
    "毛利率": "毛利率",
    "净利率": "净利率",
    "ROE": "净资产收益率(ROE)",
    "净资产收益率": "净资产收益率(ROE)",
    "研发": "研发投入与研发费用率",
    "现金流": "经营活动现金流净额",
    "负债": "资产负债率与偿债能力",
    "分红": "分红与股东回报",
    "增速": "营收与净利润增速",
}
RISK_PATTERNS: list[tuple[str, str]] = [
    (r"保守|稳健|低风险|高股息|防御", "偏好稳健防御型标的，注重现金流与低负债"),
    (r"成长|激进|高弹性|科技|高增长", "偏好高成长科技/新能源标的，注重研发投入与增速"),
    (r"均衡|价值成长|GARP", "偏好价值成长均衡配置，兼顾盈利质量与成长性"),
]


class LongTermMemoryStore:
    """
    Lightweight persistent memory layer inspired by Mem0:
    - Extracts user investment preferences (watchlist, favorite metrics, risk profile)
    - Performs conflict resolution / upsert per (user_id, category, slot_key)
    - Recalls relevant facts scoped strictly by user_id
    """

    def __init__(self, db_path: str | Path | None = None, settings: Settings | None = None) -> None:
        cfg = settings or get_settings()
        self.db_path = Path(db_path or cfg.memory_db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        with closing(self._connect()) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS user_memories (
                    fact_id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    category TEXT NOT NULL,
                    slot_key TEXT NOT NULL,
                    content TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(user_id, category, slot_key)
                )
                """
            )
            conn.commit()

    def upsert_fact(
        self,
        user_id: str,
        category: Literal["watchlist", "metric_preference", "risk_profile", "general"],
        content: str,
        slot_key: str | None = None,
    ) -> MemoryFact:
        slot = slot_key or hashlib.md5(content.encode("utf-8")).hexdigest()[:12]
        fact_id = hashlib.sha256(f"{user_id}|{category}|{slot}".encode("utf-8")).hexdigest()[:16]
        now = datetime.now().isoformat(timespec="seconds")
        with closing(self._connect()) as conn:
            conn.execute(
                """
                INSERT INTO user_memories (fact_id, user_id, category, slot_key, content, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_id, category, slot_key)
                DO UPDATE SET content = excluded.content, updated_at = excluded.updated_at
                """,
                (fact_id, user_id, category, slot, content.strip(), now),
            )
            conn.commit()
        return MemoryFact(
            fact_id=fact_id,
            user_id=user_id,
            category=category,
            content=content.strip(),
            updated_at=now,
        )

    def extract_and_store_from_utterance(self, user_id: str, text: str) -> list[MemoryFact]:
        """Automatically extracts durable user preferences (never pollutes with one-off questions)."""
        saved: list[MemoryFact] = []
        pref_trigger = bool(re.search(r"我(长期|平时|主要|更|比较|一直)?(关注|看重|偏好|持有|喜欢|习惯|只看)", text))
        if not pref_trigger:
            return saved

        mentioned_companies = [c for c in KNOWN_COMPANIES if c in text]
        if mentioned_companies and re.search(r"关注|持有|跟踪|自选", text):
            fact = self.upsert_fact(
                user_id=user_id,
                category="watchlist",
                slot_key="primary_watchlist",
                content=f"用户重点关注标的：{ '、'.join(mentioned_companies) }",
            )
            saved.append(fact)

        matched_metrics = []
        for k, label in METRIC_PREF_KEYWORDS.items():
            if k.lower() in text.lower() and label not in matched_metrics:
                matched_metrics.append(label)
        if matched_metrics and re.search(r"看重|关注|偏好|优先|习惯", text):
            fact = self.upsert_fact(
                user_id=user_id,
                category="metric_preference",
                slot_key="core_metrics",
                content=f"用户核心关注财务指标：{ '、'.join(matched_metrics) }",
            )
            saved.append(fact)

        for pattern, desc in RISK_PATTERNS:
            if re.search(pattern, text):
                fact = self.upsert_fact(
                    user_id=user_id,
                    category="risk_profile",
                    slot_key="risk_style",
                    content=desc,
                )
                saved.append(fact)
                break

        return saved

    def list_facts(self, user_id: str) -> list[MemoryFact]:
        with closing(self._connect()) as conn:
            rows = conn.execute(
                """
                SELECT fact_id, user_id, category, content, updated_at
                FROM user_memories
                WHERE user_id = ?
                ORDER BY updated_at DESC
                """,
                (user_id,),
            ).fetchall()
        return [MemoryFact(**dict(r)) for r in rows]

    def recall(self, user_id: str, query: str, limit: int = 4) -> list[MemoryFact]:
        facts = self.list_facts(user_id)
        if not facts:
            return []
        q_lower = query.lower()
        scored: list[tuple[float, MemoryFact]] = []
        for f in facts:
            score = 0.2  # base recency relevance
            if f.category == "risk_profile":
                score += 0.35
            if f.category == "metric_preference":
                score += 0.30
            for token in KNOWN_COMPANIES + list(METRIC_PREF_KEYWORDS.keys()):
                if token.lower() in q_lower and token.lower() in f.content.lower():
                    score += 1.0
            scored.append((score, f))
        scored.sort(key=lambda item: item[0], reverse=True)
        return [f for _, f in scored[:limit]]

    def delete_fact(self, user_id: str, fact_id: str) -> bool:
        with closing(self._connect()) as conn:
            cur = conn.execute(
                "DELETE FROM user_memories WHERE user_id = ? AND fact_id = ?",
                (user_id, fact_id),
            )
            conn.commit()
            return cur.rowcount > 0

    def clear_user(self, user_id: str) -> None:
        with closing(self._connect()) as conn:
            conn.execute("DELETE FROM user_memories WHERE user_id = ?", (user_id,))
            conn.commit()
