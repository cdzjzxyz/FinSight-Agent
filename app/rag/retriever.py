"""
Dual-index ChromaDB + BM25 + RRF + Rerank Retrieval Engine for FinSight-Agent.

Maintains two collections so 3-round ablation benchmarks are 100% reproducible:
- finsight_naive_v1: Fixed-char chunks, pure vector retrieval (Round 1 baseline)
- finsight_table_aware_v2: Table-aware Markdown chunks, BM25 + ChromaDB RRF + Rerank (Round 2 & 3)
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import chromadb
import httpx
from rank_bm25 import BM25Okapi

from app.config import Settings, get_settings
from app.rag.embeddings import EmbeddingProvider, tokenize_cn
from app.rag.pdf_parser import parse_directory
from app.schemas import DocumentChunk, RetrievedChunk

QUANT_HINT_RE = re.compile(
    r"营收|营业收入|营业总收入|净利润|扣非|毛利率|净利率|ROE|净资产收益率|研发|现金流|每股收益|负债率|股东|持股比例|第一季度|第二季度|第三季度|第四季度|亿元|万元|%"
)
QUAL_HINT_RE = re.compile(
    r"原因|为什么|驱动|战略|风险|主营业务|核心竞争力|布局|产品|行业|前景|变化|研发方向|海外|出海|大模型|创新药|分红|利润分配|派发现金|审计|会计师事务所"
)


class FinancialRAGRetriever:
    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()
        self.persist_dir = Path(self.settings.chroma_persist_dir)
        self.persist_dir.mkdir(parents=True, exist_ok=True)
        self.client = chromadb.PersistentClient(path=str(self.persist_dir))

        self.embedder_v1 = EmbeddingProvider(self.persist_dir / "embedder_v1.joblib", self.settings)
        self.embedder_v2 = EmbeddingProvider(self.persist_dir / "embedder_v2.joblib", self.settings)

        self._v2_chunks: list[DocumentChunk] = []
        self._v2_chunk_map: dict[str, DocumentChunk] = {}
        self._bm25: BM25Okapi | None = None
        self._v2_chunks_cache_path = self.persist_dir / "v2_chunks.json"

        self._load_bm25_cache_if_present()

    def _load_bm25_cache_if_present(self) -> None:
        if self._v2_chunks_cache_path.exists():
            raw = json.loads(self._v2_chunks_cache_path.read_text(encoding="utf-8"))
            self._v2_chunks = [DocumentChunk(**item) for item in raw]
            self._v2_chunk_map = {c.chunk_id: c for c in self._v2_chunks}
            tokenized = [tokenize_cn(c.content) for c in self._v2_chunks]
            if tokenized:
                self._bm25 = BM25Okapi(tokenized)

    def build_indexes(self, pdf_dir: str | Path | None = None, force_rebuild: bool = True) -> dict[str, Any]:
        target_dir = Path(pdf_dir or self.settings.pdf_dir)
        v1_chunks = parse_directory(target_dir, mode="naive")
        v2_chunks = parse_directory(target_dir, mode="table_aware")
        if not v1_chunks or not v2_chunks:
            raise FileNotFoundError(f"No readable PDFs found in {target_dir}")

        self._index_collection("finsight_naive_v1", v1_chunks, self.embedder_v1, force_rebuild)
        self._index_collection("finsight_table_aware_v2", v2_chunks, self.embedder_v2, force_rebuild)

        self._v2_chunks = v2_chunks
        self._v2_chunk_map = {c.chunk_id: c for c in v2_chunks}
        self._v2_chunks_cache_path.write_text(
            json.dumps([c.model_dump() for c in v2_chunks], ensure_ascii=False),
            encoding="utf-8",
        )
        self._bm25 = BM25Okapi([tokenize_cn(c.content) for c in v2_chunks])

        table_count = sum(1 for c in v2_chunks if c.chunk_type == "table")
        return {
            "pdf_count": len(list(target_dir.glob("*.pdf"))),
            "v1_naive_chunks": len(v1_chunks),
            "v2_table_aware_chunks": len(v2_chunks),
            "v2_table_chunks": table_count,
            "v2_text_chunks": len(v2_chunks) - table_count,
            "embedding_backend": self.embedder_v2.backend_name,
        }

    def _index_collection(
        self,
        name: str,
        chunks: list[DocumentChunk],
        embedder: EmbeddingProvider,
        force_rebuild: bool,
    ) -> None:
        if force_rebuild:
            try:
                self.client.delete_collection(name)
            except Exception:
                pass
        texts = [c.content for c in chunks]
        embedder.fit_if_needed(texts)
        embeddings = embedder.embed_documents(texts)
        embed_dim = len(embeddings[0]) if embeddings else 0
        col = self.client.get_or_create_collection(
            name=name,
            metadata={
                "hnsw:space": "cosine",
                "embedding_backend": embedder.backend_name,
                "embedding_dim": embed_dim,
            },
        )

        batch_size = 200
        for i in range(0, len(chunks), batch_size):
            sub = chunks[i : i + batch_size]
            col.upsert(
                ids=[c.chunk_id for c in sub],
                documents=[c.content for c in sub],
                embeddings=embeddings[i : i + batch_size],
                metadatas=[
                    {
                        "company": c.company,
                        "stock_code": c.stock_code,
                        "fiscal_year": c.fiscal_year,
                        "page_num": c.page_num,
                        "section": c.section,
                        "chunk_type": c.chunk_type,
                        "source_file": c.source_file,
                    }
                    for c in sub
                ],
            )

    def _is_collection_compatible(self, name: str, embedder: EmbeddingProvider) -> bool:
        try:
            col = self.client.get_collection(name)
            if col.count() == 0:
                return False
            meta = col.metadata or {}
            stored_backend = meta.get("embedding_backend")
            if stored_backend and stored_backend != embedder.backend_name:
                return False

            peek = col.peek(limit=1)
            stored_embs = peek.get("embeddings")
            stored_dim = len(stored_embs[0]) if stored_embs is not None and len(stored_embs) > 0 else 0
            if embedder._remote is None:
                if embedder._local is None or embedder._local.svd is None:
                    return False
                local_dim = int(embedder._local.svd.n_components)
                if stored_dim and stored_dim != local_dim:
                    return False
            else:
                # Legacy collections without metadata built by local TF-IDF (<=256d) cannot match remote 1024d+ models
                if stored_backend is None and stored_dim and stored_dim <= 256:
                    return False
            return True
        except Exception:
            return False

    def ensure_ready(self) -> None:
        existing = {c.name for c in self.client.list_collections()}
        if (
            "finsight_naive_v1" not in existing
            or "finsight_table_aware_v2" not in existing
            or self._bm25 is None
            or not self._is_collection_compatible("finsight_naive_v1", self.embedder_v1)
            or not self._is_collection_compatible("finsight_table_aware_v2", self.embedder_v2)
        ):
            self.build_indexes(force_rebuild=True)

    @staticmethod
    def _build_where_filter(companies: list[str] | None, years: list[int] | None) -> dict[str, Any] | None:
        clauses: list[dict[str, Any]] = []
        if companies:
            if len(companies) == 1:
                clauses.append({"company": companies[0]})
            else:
                clauses.append({"company": {"$in": companies}})
        if years:
            if len(years) == 1:
                clauses.append({"fiscal_year": years[0]})
            else:
                clauses.append({"fiscal_year": {"$in": years}})
        if not clauses:
            return None
        return clauses[0] if len(clauses) == 1 else {"$and": clauses}

    def retrieve_pure_vector(
        self,
        query: str,
        top_k: int = 5,
        companies: list[str] | None = None,
        years: list[int] | None = None,
    ) -> list[RetrievedChunk]:
        """Round 1 Baseline: Pure ChromaDB cosine retrieval on naive fixed-char chunks."""
        self.ensure_ready()
        col = self.client.get_collection("finsight_naive_v1")
        q_emb = self.embedder_v1.embed_query(query)
        # Note: Baseline v1 intentionally searches without metadata filter or BM25 to reflect naive RAG
        n_results = min(top_k, max(1, col.count()))
        try:
            res = col.query(query_embeddings=[q_emb], n_results=n_results, include=["documents", "metadatas", "distances"])
        except Exception as exc:
            if "dimension" in str(exc).lower():
                self.build_indexes(force_rebuild=True)
                col = self.client.get_collection("finsight_naive_v1")
                q_emb = self.embedder_v1.embed_query(query)
                res = col.query(
                    query_embeddings=[q_emb],
                    n_results=min(top_k, max(1, col.count())),
                    include=["documents", "metadatas", "distances"],
                )
            else:
                raise
        out: list[RetrievedChunk] = []
        ids = res["ids"][0]
        docs = res["documents"][0]
        metas = res["metadatas"][0]
        dists = res["distances"][0]
        for cid, doc, meta, dist in zip(ids, docs, metas, dists):
            sim = max(0.0, 1.0 - float(dist))
            chunk = DocumentChunk(
                chunk_id=cid,
                company=str(meta.get("company", "")),
                stock_code=str(meta.get("stock_code", "")),
                fiscal_year=int(meta.get("fiscal_year", 2024)),
                page_num=int(meta.get("page_num", 1)),
                section=str(meta.get("section", "正文")),
                chunk_type=meta.get("chunk_type", "text"),
                content=doc,
                source_file=str(meta.get("source_file", "")),
            )
            out.append(RetrievedChunk(chunk=chunk, vector_score=round(sim, 4), fused_score=round(sim, 4), rerank_score=round(sim, 4)))
        return out

    def retrieve_hybrid_rerank(
        self,
        query: str,
        top_k: int = 5,
        companies: list[str] | None = None,
        years: list[int] | None = None,
        candidate_k: int = 24,
    ) -> list[RetrievedChunk]:
        """
        Round 2 & 3 Production Retriever:
        1. Table-aware Markdown chunks with metadata filtering (fallback to unfiltered if year absent in PDFs)
        2. ChromaDB dense vector search + BM25Okapi sparse search
        3. Reciprocal Rank Fusion (RRF, k=60)
        4. API Reranker (if configured) or Multi-Signal Cross-Feature Reranker
        """
        self.ensure_ready()
        col = self.client.get_collection("finsight_table_aware_v2")
        q_emb = self.embedder_v2.embed_query(query)

        # Restrict year filter only to fiscal years actually indexed in PDF corpus
        indexed_years = {c.fiscal_year for c in self._v2_chunks}
        effective_years = [y for y in (years or []) if y in indexed_years] or None
        where = self._build_where_filter(companies, effective_years)

        # 1) Dense vector retrieval from ChromaDB (with automatic rebuild on embedding dimension mismatch)
        try:
            vec_res = col.query(
                query_embeddings=[q_emb],
                n_results=min(candidate_k, max(1, col.count())),
                where=where,
                include=["documents", "metadatas", "distances"],
            )
            if not vec_res["ids"][0] and where is not None:
                vec_res = col.query(
                    query_embeddings=[q_emb],
                    n_results=min(candidate_k, max(1, col.count())),
                    include=["documents", "metadatas", "distances"],
                )
        except Exception as exc:
            if "dimension" in str(exc).lower():
                self.build_indexes(force_rebuild=True)
                col = self.client.get_collection("finsight_table_aware_v2")
                q_emb = self.embedder_v2.embed_query(query)
                vec_res = col.query(
                    query_embeddings=[q_emb],
                    n_results=min(candidate_k, max(1, col.count())),
                    where=where,
                    include=["documents", "metadatas", "distances"],
                )
            else:
                vec_res = col.query(
                    query_embeddings=[q_emb],
                    n_results=min(candidate_k, max(1, col.count())),
                    include=["documents", "metadatas", "distances"],
                )

        vec_rank: dict[str, tuple[int, float]] = {}
        for rank_idx, (cid, dist) in enumerate(zip(vec_res["ids"][0], vec_res["distances"][0]), start=1):
            vec_rank[cid] = (rank_idx, max(0.0, 1.0 - float(dist)))

        # 2) Sparse BM25 retrieval with optional company/year filter
        assert self._bm25 is not None
        q_tokens = tokenize_cn(query)
        bm25_scores = self._bm25.get_scores(q_tokens)
        bm25_candidates: list[tuple[str, float]] = []
        for idx, score in enumerate(bm25_scores):
            c = self._v2_chunks[idx]
            if companies and c.company not in companies:
                continue
            if effective_years and c.fiscal_year not in effective_years:
                continue
            bm25_candidates.append((c.chunk_id, float(score)))
        if not bm25_candidates:
            bm25_candidates = [(self._v2_chunks[i].chunk_id, float(s)) for i, s in enumerate(bm25_scores)]
        bm25_candidates.sort(key=lambda x: x[1], reverse=True)
        bm25_rank: dict[str, tuple[int, float]] = {
            cid: (rank_idx, score) for rank_idx, (cid, score) in enumerate(bm25_candidates[:candidate_k], start=1)
        }

        # 3) Reciprocal Rank Fusion (RRF)
        rrf_k = 60.0
        candidate_ids = set(vec_rank.keys()) | set(bm25_rank.keys())
        fused_items: list[RetrievedChunk] = []
        max_bm25 = max((s for _, s in bm25_rank.values()), default=1.0) or 1.0

        for cid in candidate_ids:
            chunk = self._v2_chunk_map.get(cid)
            if chunk is None:
                continue
            v_r, v_s = vec_rank.get(cid, (candidate_k + 20, 0.0))
            b_r, b_s = bm25_rank.get(cid, (candidate_k + 20, 0.0))
            rrf = (1.0 / (rrf_k + v_r)) + (1.25 / (rrf_k + b_r))
            fused_items.append(
                RetrievedChunk(
                    chunk=chunk,
                    vector_score=round(v_s, 4),
                    bm25_score=round(b_s / max_bm25, 4),
                    fused_score=round(rrf, 5),
                )
            )

        fused_items.sort(key=lambda x: x.fused_score, reverse=True)
        shortlist = fused_items[: min(16, len(fused_items))]

        # 4) Rerank stage (Remote Reranker API if configured, else Multi-Signal Cross-Feature Reranker)
        reranked = self._rerank(query, shortlist, companies=companies, years=effective_years)
        return reranked[:top_k]

    def _rerank(
        self,
        query: str,
        candidates: list[RetrievedChunk],
        companies: list[str] | None,
        years: list[int] | None,
    ) -> list[RetrievedChunk]:
        if not candidates:
            return []
        if self.settings.rerank_api_key and self.settings.rerank_base_url:
            try:
                resp = httpx.post(
                    self.settings.rerank_base_url,
                    headers={"Authorization": f"Bearer {self.settings.rerank_api_key}"},
                    json={
                        "model": self.settings.rerank_model,
                        "query": query,
                        "documents": [c.chunk.content for c in candidates],
                        "top_n": len(candidates),
                    },
                    timeout=15.0,
                )
                resp.raise_for_status()
                results = resp.json().get("results", [])
                for r in results:
                    idx = int(r["index"])
                    candidates[idx].rerank_score = round(float(r["relevance_score"]), 4)
                candidates.sort(key=lambda x: x.rerank_score, reverse=True)
                return candidates
            except Exception:
                pass

        # Deterministic multi-signal cross-feature reranker
        q_tokens = [t for t in tokenize_cn(query) if len(t) >= 2]
        q_set = set(q_tokens)
        is_quant = bool(QUANT_HINT_RE.search(query))
        is_qual = bool(QUAL_HINT_RE.search(query))
        # High-value domain anchors that strongly disambiguate target sections
        anchor_terms = [
            t for t in [
                "星火大模型", "讯飞星火", "认知智能", "分红", "现金分红", "现金红利", "现金股利",
                "每10股", "会计师事务所", "审计报告", "前10名股东", "持股比例", "厦门瑞庭投资",
                "美的控股", "第一季度", "第四季度", "新能源汽车", "动力电池", "创新药", "分拆上市",
            ]
            if t in query
        ]

        for item in candidates:
            c = item.chunk
            text_lower = c.content.lower()
            exact_hits = sum(1 for tok in q_set if tok in text_lower)
            coverage = exact_hits / max(1, len(q_set))

            # Pairwise term proximity / phrase bonus
            phrase_bonus = 0.0
            for phrase in re.findall(r"[\u4e00-\u9fff]{3,8}", query):
                if phrase in c.content:
                    phrase_bonus += 0.12
            phrase_bonus = min(phrase_bonus, 0.36)

            anchor_bonus = min(0.45, sum(0.28 for a in anchor_terms if a in c.content))

            meta_bonus = 0.0
            if companies and c.company in companies:
                meta_bonus += 0.25
            if years and c.fiscal_year in years:
                meta_bonus += 0.18
                # When user asks multi-year range (e.g. 2022-2025), gently prefer the latest annual report (2025)
                if len(years) > 1 and c.fiscal_year == max(years):
                    meta_bonus += 0.14

            # Prefer structured Markdown tables for financial numbers, narrative prose for risk/strategy
            type_bonus = 0.0
            if is_quant and c.chunk_type == "table":
                type_bonus += 0.16
            elif is_qual and not is_quant and c.chunk_type == "text":
                type_bonus += 0.10

            score = (
                0.35 * item.vector_score
                + 0.30 * item.bm25_score
                + 0.45 * coverage
                + phrase_bonus
                + anchor_bonus
                + meta_bonus
                + type_bonus
            )
            item.rerank_score = round(score, 4)

        candidates.sort(key=lambda x: x.rerank_score, reverse=True)
        return candidates
