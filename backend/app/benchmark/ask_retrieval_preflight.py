from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import sqlite3

from app.config import Settings
from app.indexing.store import connect_sqlite, initialize_index_db
from app.retrieval.embeddings import (
    embed_texts,
    resolve_exact_embedding_provider_target,
)
from app.retrieval.query_parser_provider import OpenAICompatibleQueryParserProvider
from app.retrieval.rerank import HuggingFaceRerankProvider
from app.retrieval.strategy import ChunkingStrategy


@dataclass(frozen=True)
class AskRetrievalPreflightResult:
    status: str
    provider_key: str | None
    provider_name: str | None
    model_name: str | None
    message: str


def run_local_retrieval_preflight(
    *,
    settings: Settings,
    db_path: Path | None = None,
) -> AskRetrievalPreflightResult:
    local_target = resolve_exact_embedding_provider_target(
        settings=settings,
        provider_key="local",
    )
    if local_target is None:
        return AskRetrievalPreflightResult(
            status="provider_not_configured",
            provider_key=None,
            provider_name=None,
            model_name=None,
            message=(
                "Local embedding provider is not configured. "
                "Set KS_LOCAL_BASE_URL and KS_LOCAL_EMBEDDING_MODEL."
            ),
        )

    probe = embed_texts(
        ["task-058 benchmark preflight"],
        settings=settings,
        provider_targets=[local_target],
    )
    if probe.disabled:
        failure_reason = probe.disabled_reason or "probe_failed"
        return AskRetrievalPreflightResult(
            status="provider_unreachable_or_model_unavailable",
            provider_key=local_target.provider_key,
            provider_name=local_target.provider_name,
            model_name=local_target.model_name,
            message=(
                "Local embedding provider probe failed for "
                f"{local_target.provider_name}/{local_target.model_name}: {failure_reason}"
            ),
        )

    initialized_db_path = initialize_index_db(db_path or settings.index_db_path, settings=settings)
    connection = connect_sqlite(initialized_db_path)
    try:
        chunk_count = connection.execute("SELECT COUNT(*) FROM chunk;").fetchone()[0]
        embedding_count = connection.execute(
            """
            SELECT COUNT(*)
            FROM chunk_embedding
            WHERE provider_key = ? AND model_name = ?;
            """,
            (local_target.provider_key, local_target.model_name),
        ).fetchone()[0]
    finally:
        connection.close()

    if chunk_count <= 0 or embedding_count != chunk_count:
        return AskRetrievalPreflightResult(
            status="vector_index_not_ready",
            provider_key=local_target.provider_key,
            provider_name=local_target.provider_name,
            model_name=local_target.model_name,
            message=(
                "Vector index is not ready for local provider "
                f"{local_target.provider_name}/{local_target.model_name}. "
                "Run ingest to build chunk embeddings before benchmarking."
            ),
        )

    return AskRetrievalPreflightResult(
        status="ok",
        provider_key=local_target.provider_key,
        provider_name=local_target.provider_name,
        model_name=local_target.model_name,
        message=(
            "Local embedding preflight passed for "
            f"{local_target.provider_name}/{local_target.model_name}."
        ),
    )


class QueryParserPreflightError(RuntimeError):
    """Raised when query parser preflight check fails."""


def preflight_query_parser(settings: Settings) -> None:
    """Verify query parser is configured and reachable before benchmark."""
    cfg = settings.query_parser
    if not cfg.base_url or not cfg.api_key or not cfg.model:
        raise QueryParserPreflightError(
            "Query parser preflight failed: base_url, api_key, or model is not configured. "
            "Check KS_QUERY_PARSER_* or KS_CLOUD_* env vars."
        )
    provider = OpenAICompatibleQueryParserProvider(
        base_url=cfg.base_url,
        api_key=cfg.api_key,
        model=cfg.model,
        temperature=cfg.temperature,
        timeout=5.0,
    )
    if not provider.probe():
        raise QueryParserPreflightError(
            "Query parser preflight failed: provider probe returned False. "
            "Check your LLM endpoint and network connectivity."
        )


# ---------------------------------------------------------------------------
# TDD-09: Vector index population check
# ---------------------------------------------------------------------------

_EMBEDDING_TABLE_BY_STRATEGY: dict[str, str] = {
    "v1_heading": "chunk_embedding",
    "v2_section_chunk": "chunk_embedding_v2",
}


def _assert_vector_index_populated(
    connection: sqlite3.Connection,
    chunking_strategy: str,
) -> AskRetrievalPreflightResult:
    embedding_table = _EMBEDDING_TABLE_BY_STRATEGY.get(chunking_strategy)
    if embedding_table is None:
        raise ValueError(f"Unknown chunking strategy: {chunking_strategy!r}")

    row_count = connection.execute(
        f"SELECT COUNT(*) FROM {embedding_table};"
    ).fetchone()[0]

    if row_count <= 0:
        return AskRetrievalPreflightResult(
            status="vector_index_not_populated",
            provider_key=None,
            provider_name=None,
            model_name=None,
            message=(
                f"Vector index table '{embedding_table}' has {row_count} rows. "
                "Please rebuild the vector index before benchmarking. "
                "Run: python -m app.indexing.ingest --rebuild"
            ),
        )

    return AskRetrievalPreflightResult(
        status="ok",
        provider_key=None,
        provider_name=None,
        model_name=None,
        message=(
            f"Vector index table '{embedding_table}' is populated ({row_count} rows)."
        ),
    )


# ---------------------------------------------------------------------------
# TDD-09: Rerank provider probe preflight
# ---------------------------------------------------------------------------


def check_rerank_provider_preflight() -> AskRetrievalPreflightResult:
    """Probe the rerank provider (HuggingFace cross-encoder).

    Returns ``ok`` if the provider is available, or ``rerank_provider_unavailable``
    with a clear error message otherwise.
    """
    provider = HuggingFaceRerankProvider()
    if provider.probe():
        return AskRetrievalPreflightResult(
            status="ok",
            provider_key="huggingface",
            provider_name="huggingface",
            model_name=provider.model_name,
            message=(
                f"Rerank provider preflight passed: "
                f"huggingface/{provider.model_name}."
            ),
        )

    return AskRetrievalPreflightResult(
        status="rerank_provider_unavailable",
        provider_key="huggingface",
        provider_name="huggingface",
        model_name=provider.model_name,
        message=(
            "Rerank provider probe failed: FlagEmbedding is not available. "
            "Install with: pip install FlagEmbedding"
        ),
    )
