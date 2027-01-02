"""Centralized Pydantic settings for FinSight-Agent."""

from functools import lru_cache
from pathlib import Path
from pydantic_settings import BaseSettings, SettingsConfigDict


BASE_DIR = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(BASE_DIR / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # LLM configuration (OpenAI-compatible: DeepSeek / Qwen / OpenAI / Ollama)
    llm_api_key: str = ""
    llm_base_url: str = "https://api.deepseek.com"
    llm_model: str = "deepseek-chat"
    llm_timeout_seconds: int = 90
    llm_temperature: float = 0.1
    llm_max_tokens: int = 3600

    # Optional external embedding / rerank API
    embedding_api_key: str = ""
    embedding_base_url: str = ""
    embedding_model: str = "BAAI/bge-m3"
    rerank_api_key: str = ""
    rerank_base_url: str = ""
    rerank_model: str = "BAAI/bge-reranker-v2-m3"

    # Storage
    database_url: str = f"sqlite:///{(BASE_DIR / 'data' / 'finsight.db').as_posix()}"
    redis_url: str = "redis://localhost:6379/0"
    redis_ttl_seconds: int = 3600
    chroma_persist_dir: str = str(BASE_DIR / "data" / "chroma_db")
    memory_db_path: str = str(BASE_DIR / "data" / "memory.db")
    pdf_dir: str = str(BASE_DIR / "data" / "pdfs")

    # Agent guardrails & live market hot-layer toggle
    max_agent_steps: int = 6
    max_sql_retries: int = 2
    sql_row_limit: int = 50
    rag_top_k: int = 5
    enable_live_market: bool = True

    @property
    def has_live_llm(self) -> bool:
        key = (self.llm_api_key or "").strip()
        return bool(key) and not key.startswith("sk-your")

    def ensure_dirs(self) -> None:
        (BASE_DIR / "data").mkdir(parents=True, exist_ok=True)
        Path(self.pdf_dir).mkdir(parents=True, exist_ok=True)
        Path(self.chroma_persist_dir).mkdir(parents=True, exist_ok=True)
        Path(self.memory_db_path).parent.mkdir(parents=True, exist_ok=True)
        (BASE_DIR / "eval" / "results").mkdir(parents=True, exist_ok=True)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    settings = Settings()
    settings.ensure_dirs()
    return settings
