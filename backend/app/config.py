from __future__ import annotations

from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Literal
import os

from pydantic import BaseModel, Field


ROOT_DIR = Path(__file__).resolve().parents[2]


@dataclass(frozen=True, slots=True)
class QueryParserConfig:
    """Configuration for the LLM query parser (spec §4.5).

    Reads from ``KS_QUERY_PARSER_*`` env vars with documented defaults.
    ``base_url`` / ``api_key`` / ``model`` fall back to ``KS_CLOUD_*``
    when their specific env var is empty.  ``temperature`` and
    ``timeout_seconds`` do NOT fall back.
    """

    enabled: bool = os.getenv("KS_QUERY_PARSER_ENABLED", "").lower() == "true"
    base_url: str = (
        os.getenv("KS_QUERY_PARSER_BASE_URL") or os.getenv("KS_CLOUD_BASE_URL") or ""
    )
    api_key: str = (
        os.getenv("KS_QUERY_PARSER_API_KEY") or os.getenv("KS_CLOUD_API_KEY") or ""
    )
    model: str = (
        os.getenv("KS_QUERY_PARSER_MODEL") or os.getenv("KS_CLOUD_CHAT_MODEL") or ""
    )
    temperature: float = float(os.getenv("KS_QUERY_PARSER_TEMPERATURE", "0.0"))
    timeout_seconds: float = float(os.getenv("KS_QUERY_PARSER_TIMEOUT_SECONDS", "5.0"))
    prompt_version: str = os.getenv("KS_QUERY_PARSER_PROMPT_VERSION", "2026-05-05-v2")
    hard_filter_threshold: float = float(
        os.getenv("KS_QUERY_PARSER_HARD_FILTER_THRESHOLD", "0.7")
    )
    multi_query_threshold: float = float(
        os.getenv("KS_QUERY_PARSER_MULTI_QUERY_THRESHOLD", "0.5")
    )
    paraphrase_n: int = int(os.getenv("KS_QUERY_PARSER_PARAPHRASE_N", "3"))
    sub_question_max_n: int = int(os.getenv("KS_QUERY_PARSER_SUB_QUESTION_MAX_N", "4"))
    boost_weight_note_type: float = float(
        os.getenv("KS_QUERY_PARSER_BOOST_WEIGHT_NOTE_TYPE", "0.30")
    )
    boost_weight_tags: float = float(
        os.getenv("KS_QUERY_PARSER_BOOST_WEIGHT_TAGS", "0.40")
    )
    boost_weight_date: float = float(
        os.getenv("KS_QUERY_PARSER_BOOST_WEIGHT_DATE", "0.20")
    )
    per_query_top_k: int = int(os.getenv("KS_QUERY_PARSER_PER_QUERY_TOP_K", "50"))
    cache_capacity: int = int(os.getenv("KS_QUERY_PARSER_CACHE_CAPACITY", "256"))
    cache_ttl_seconds: int = int(os.getenv("KS_QUERY_PARSER_CACHE_TTL_SECONDS", "3600"))

    def __post_init__(self) -> None:
        """Fail-closed: raise RuntimeError if enabled but essential fields are empty."""
        if self.enabled and (not self.base_url or not self.api_key or not self.model):
            raise RuntimeError(
                "QueryParser is enabled but base_url, api_key, or model is empty. "
                "Set KS_QUERY_PARSER_BASE_URL, KS_QUERY_PARSER_API_KEY, "
                "and KS_QUERY_PARSER_MODEL env vars (or their KS_CLOUD_* fallbacks)."
            )


class RerankConfig(BaseModel):
    enabled: bool = False
    provider: Literal["huggingface"] = "huggingface"
    model: str = "BAAI/bge-reranker-v2-m3"
    top_k: int = Field(default=50, gt=0)
    max_length: int = Field(default=1024, gt=0)
    request_timeout_seconds: float = Field(default=8.0, gt=0.0)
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
    # 关系提案写回用的库目录（KS_VAULT_DIR）。构造 Settings 时才读环境变量，空串按没设处理；
    # 默认和 sample_vault_dir 一样。旧流程继续用 sample_vault_dir。
    vault_dir: Path = field(
        default_factory=lambda: Path(os.getenv("KS_VAULT_DIR") or str(ROOT_DIR / "sample_vault"))
    )
    data_dir: Path = ROOT_DIR / "data"
    # 线上关系分析的数据目录（KS_RELATION_LIVE_DIR，W6b）：章节索引、向量缓存、每次分析的账本和
    # 含原文的 traces 都只落在这里，不进产品库。构造 Settings 时才读环境变量，空串按没设处理。
    relation_live_dir: Path = field(
        default_factory=lambda: Path(
            os.getenv("KS_RELATION_LIVE_DIR") or str(ROOT_DIR / "data" / "runtime" / "relation")
        )
    )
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
    query_parser: QueryParserConfig = QueryParserConfig()
    rerank: RerankConfig = field(default_factory=_build_rerank_config)


# NOTE: Settings fields use os.getenv() at class-definition time.
# After changing os.environ in tests, call get_settings.cache_clear()
# to get a fresh Settings instance.
@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
