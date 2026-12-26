"""
Dense embedding engine for ChromaDB:
1. Uses external OpenAI-compatible Embedding API (e.g. BAAI/bge-m3) when EMBEDDING_API_KEY is configured.
2. Otherwise uses a fast, deterministic Chinese-aware TF-IDF + TruncatedSVD 256-dim dense embedder
   persisted alongside ChromaDB (100% offline reproducible, zero HuggingFace download bottlenecks).
"""

from __future__ import annotations

from pathlib import Path
from typing import Sequence

import jieba
import joblib
import numpy as np
from openai import OpenAI
from sklearn.decomposition import TruncatedSVD
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.preprocessing import normalize

from app.config import Settings, get_settings

FINANCIAL_TERMS = [
    "营业收入", "营业总收入", "净利润", "归属于上市公司股东的净利润",
    "扣除非经常性损益", "扣非净利润", "经营活动产生的现金流量净额",
    "销售毛利率", "销售净利率", "净资产收益率", "资产负债率",
    "研发费用", "研发投入", "分红预案", "利润分配", "现金分红",
    "前十名股东", "主营业务", "动力电池", "储能电池", "新能源汽车",
    "茅台酒", "系列酒", "智能家居", "工业技术", "星火大模型",
    "创新药", "海外业务", "毛利率", "现金流", "基本每股收益",
    "贵州茅台", "宁德时代", "比亚迪", "美的集团", "科大讯飞", "恒瑞医药",
]
for _term in FINANCIAL_TERMS:
    jieba.add_word(_term)


def tokenize_cn(text: str) -> list[str]:
    return [tok.strip().lower() for tok in jieba.cut_for_search(text) if tok.strip()]


class LocalDenseEmbedder:
    """Deterministic Chinese word + char-ngram TF-IDF + TruncatedSVD dense embedder."""

    def __init__(self, dim: int = 256) -> None:
        self.dim = dim
        self.word_vec = TfidfVectorizer(
            tokenizer=tokenize_cn,
            token_pattern=None,
            ngram_range=(1, 2),
            max_features=12000,
            sublinear_tf=True,
        )
        self.char_vec = TfidfVectorizer(
            analyzer="char_wb",
            ngram_range=(2, 3),
            max_features=12000,
            sublinear_tf=True,
        )
        self.svd: TruncatedSVD | None = None
        self._fitted = False

    def fit(self, texts: Sequence[str]) -> "LocalDenseEmbedder":
        from scipy.sparse import hstack

        w = self.word_vec.fit_transform(texts)
        c = self.char_vec.fit_transform(texts)
        combined = hstack([w * 0.7, c * 0.3]).tocsr()
        n_comp = min(self.dim, max(2, min(combined.shape) - 1))
        self.svd = TruncatedSVD(n_components=n_comp, random_state=42)
        self.svd.fit(combined)
        self._fitted = True
        return self

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        if not self._fitted or self.svd is None:
            raise RuntimeError("LocalDenseEmbedder must be fitted before embed().")
        from scipy.sparse import hstack

        w = self.word_vec.transform(texts)
        c = self.char_vec.transform(texts)
        combined = hstack([w * 0.7, c * 0.3]).tocsr()
        dense = self.svd.transform(combined)
        dense = normalize(dense, norm="l2")
        return dense.astype(np.float32).tolist()

    def save(self, path: str | Path) -> None:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        joblib.dump(self, path)

    @classmethod
    def load(cls, path: str | Path) -> "LocalDenseEmbedder":
        return joblib.load(path)


class EmbeddingProvider:
    """Unified embedding facade: remote OpenAI-compatible API or persisted LocalDenseEmbedder."""

    def __init__(self, model_path: str | Path, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()
        self.model_path = Path(model_path)
        self._remote: OpenAI | None = None
        if self.settings.embedding_api_key and self.settings.embedding_base_url:
            self._remote = OpenAI(
                api_key=self.settings.embedding_api_key,
                base_url=self.settings.embedding_base_url,
                timeout=30,
            )
        self._local: LocalDenseEmbedder | None = None
        if self._remote is None and self.model_path.exists():
            self._local = LocalDenseEmbedder.load(self.model_path)

    @property
    def backend_name(self) -> str:
        return f"remote:{self.settings.embedding_model}" if self._remote else "local:cn_tfidf_svd_256d"

    def fit_if_needed(self, texts: Sequence[str]) -> None:
        if self._remote is not None:
            return
        self._local = LocalDenseEmbedder(dim=256).fit(texts)
        self._local.save(self.model_path)

    def embed_documents(self, texts: Sequence[str], batch_size: int = 32) -> list[list[float]]:
        if not texts:
            return []
        if self._remote is not None:
            vectors: list[list[float]] = []
            for i in range(0, len(texts), batch_size):
                resp = self._remote.embeddings.create(
                    model=self.settings.embedding_model,
                    input=list(texts[i : i + batch_size]),
                )
                vectors.extend([d.embedding for d in resp.data])
            return vectors
        if self._local is None:
            self.fit_if_needed(texts)
        assert self._local is not None
        return self._local.embed(texts)

    def embed_query(self, query: str) -> list[float]:
        return self.embed_documents([query])[0]
