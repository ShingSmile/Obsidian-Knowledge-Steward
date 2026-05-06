from __future__ import annotations

from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Literal
import os

from pydantic import BaseModel, Field


ROOT_DIR = Path(__file__).resolve().parents[2]


class RerankConfig(BaseModel):
    enabled: bool = False
    provider: Literal["huggingface"] = "huggingface"
    model: str = "BAAI/bge-reranker-v2-m3"
    top_k: int = Field(default=50, gt=0)
    max_length: int = Field(default=1024, gt=0)
    request_timeout_seconds: float = Field(default=8.0, gt=0.0)
    fail_soft: bool = True  # reserved for future use; rerank_candidates always fail-soft per spec §6
    use_fp16: bool = False


def _build_rerank_config() -> RerankConfig:
    return RerankConfig(
        enabled=os.getenv("KS_RETRIEVAL_RERANK_ENABLED", "false").lower() == "true",
        provider=os.getenv("KS_RERANK_PROVIDER", "huggingface"),
        model=os.getenv("KS_RERANK_MODEL", "BAAI/bge-reranker-v2-m3"),
        top_k=int(os.getenv("KS_RETRIEVAL_RERANK_TOP_K", "50")),
        max_length=int(os.getenv("KS_RERANK_MAX_LENGTH", "1024")),
        request_timeout_seconds=float(os.getenv("KS_RERANK_TIMEOUT_SECONDS", "8.0")),
        use_fp16=os.getenv("KS_RERANK_USE_FP16", "false").lower() == "true",
    )


@dataclass(frozen=True)
class Settings:
    service_name: str = "knowledge-steward-backend"
    version: str = "0.1.0"
    host: str = os.getenv("KS_HOST", "127.0.0.1")
    port: int = int(os.getenv("KS_PORT", "8787"))
    default_model_provider: str = os.getenv("KS_DEFAULT_MODEL_PROVIDER", "cloud")
    cloud_provider_name: str = os.getenv("KS_CLOUD_PROVIDER_NAME", "openai-compatible")
    cloud_base_url: str = os.getenv("KS_CLOUD_BASE_URL", "")
    cloud_api_key: str = os.getenv("KS_CLOUD_API_KEY", "")
    cloud_chat_model: str = os.getenv("KS_CLOUD_CHAT_MODEL", "")
    cloud_embedding_model: str = os.getenv("KS_CLOUD_EMBEDDING_MODEL", "")
    judge_provider_name: str = os.getenv("KS_JUDGE_PROVIDER_NAME", "")
    judge_base_url: str = os.getenv("KS_JUDGE_BASE_URL", "")
    judge_api_key: str = os.getenv("KS_JUDGE_API_KEY", "")
    judge_model: str = os.getenv("KS_JUDGE_MODEL", "")
    local_provider_name: str = os.getenv("KS_LOCAL_PROVIDER_NAME", "ollama")
    local_base_url: str = os.getenv("KS_LOCAL_BASE_URL", "http://127.0.0.1:11434")
    local_chat_model: str = os.getenv("KS_LOCAL_CHAT_MODEL", "")
    local_embedding_model: str = os.getenv("KS_LOCAL_EMBEDDING_MODEL", "")
    sample_vault_dir: Path = ROOT_DIR / "sample_vault"
    data_dir: Path = ROOT_DIR / "data"
    index_db_path: Path = Path(
        os.getenv("KS_INDEX_DB_PATH", str(ROOT_DIR / "data" / "knowledge_steward.sqlite3"))
    )
    ask_runtime_trace_path: Path = Path(
        os.getenv(
            "KS_ASK_RUNTIME_TRACE_PATH",
            str(ROOT_DIR / "data" / "traces" / "ask_runtime.jsonl"),
        )
    )
    retrieval_chunking_strategy: str = os.getenv(
        "KS_RETRIEVAL_CHUNKING_STRATEGY",
        "v1_heading",
    )
    rerank: RerankConfig = field(default_factory=_build_rerank_config)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
