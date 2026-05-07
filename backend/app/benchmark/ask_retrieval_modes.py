from __future__ import annotations

from enum import Enum
import sqlite3
from typing import TYPE_CHECKING

from app.config import Settings
from app.contracts.workflow import RetrievalSearchResponse
from app.retrieval.embeddings import (
    EmbeddingProviderTarget,
    resolve_exact_embedding_provider_target,
)
from app.retrieval.strategy import (
    ChunkingStrategy,
    RetrievalMode,
    search_retrieval,
)

if TYPE_CHECKING:
    from app.retrieval.rerank import RerankProvider


RETRIEVAL_BENCHMARK_LIMIT = 10


class RetrievalBenchmarkMode(str, Enum):
    FTS_ONLY = "fts_only"
    VECTOR_ONLY = "vector_only"
    HYBRID_RRF = "hybrid_rrf"


class RetrievalBenchmarkModeError(RuntimeError):
    pass


def run_retrieval_mode(
    connection: sqlite3.Connection,
    query: str,
    settings: Settings,
    mode: RetrievalBenchmarkMode | str,
    *,
    chunking_strategy: ChunkingStrategy | str | None = None,
    request_metadata: dict[str, object] | None = None,
    limit: int = RETRIEVAL_BENCHMARK_LIMIT,
    rerank_override: bool = False,
) -> RetrievalSearchResponse:
    normalized_mode = _normalize_mode(mode)

    # Auto-create rerank provider when override is active and no provider injected
    rerank_provider = None
    if rerank_override:
        from app.retrieval.rerank import HuggingFaceRerankProvider

        hv = HuggingFaceRerankProvider(
            settings.rerank.model,
            use_fp16=settings.rerank.use_fp16,
        )
        if hv.probe():
            rerank_provider = hv

    try:
        response = _dispatch_retrieval_mode(
            connection=connection,
            query=query,
            settings=settings,
            mode=normalized_mode,
            chunking_strategy=chunking_strategy,
            request_metadata=request_metadata,
            limit=limit,
            rerank_override=rerank_override,
            rerank_provider=rerank_provider,
        )
    except RetrievalBenchmarkModeError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise RetrievalBenchmarkModeError(
            f"Retrieval mode {normalized_mode.value} failed: {exc}"
        ) from exc

    if response.disabled:
        reason = response.disabled_reason or "disabled"
        raise RetrievalBenchmarkModeError(
            f"Retrieval mode {normalized_mode.value} is disabled: {reason}"
        )

    return response


def _normalize_mode(mode: RetrievalBenchmarkMode | str) -> RetrievalBenchmarkMode:
    if isinstance(mode, RetrievalBenchmarkMode):
        return mode
    try:
        return RetrievalBenchmarkMode(mode)
    except ValueError as exc:
        raise RetrievalBenchmarkModeError(f"Unsupported retrieval benchmark mode: {mode!r}") from exc


def _dispatch_retrieval_mode(
    *,
    connection: sqlite3.Connection,
    query: str,
    settings: Settings,
    mode: RetrievalBenchmarkMode,
    chunking_strategy: ChunkingStrategy | str | None,
    request_metadata: dict[str, object] | None = None,
    limit: int = RETRIEVAL_BENCHMARK_LIMIT,
    rerank_override: bool = False,
    rerank_provider: RerankProvider | None = None,
) -> RetrievalSearchResponse:
    match mode:
        case RetrievalBenchmarkMode.FTS_ONLY:
            return search_retrieval(
                connection,
                query,
                settings=settings,
                mode=RetrievalMode.FTS_ONLY,
                limit=limit,
                chunking_strategy=chunking_strategy,
                request_metadata=request_metadata,
                rerank_override=rerank_override,
                rerank_provider=rerank_provider,
            )
        case RetrievalBenchmarkMode.VECTOR_ONLY:
            local_target = _require_local_embedding_target(
                settings=settings,
                mode=mode,
            )
            return search_retrieval(
                connection,
                query,
                settings=settings,
                mode=RetrievalMode.VECTOR_ONLY,
                limit=limit,
                provider_targets=[local_target],
                chunking_strategy=chunking_strategy,
                request_metadata=request_metadata,
                rerank_override=rerank_override,
                rerank_provider=rerank_provider,
            )
        case RetrievalBenchmarkMode.HYBRID_RRF:
            local_target = _require_local_embedding_target(
                settings=settings,
                mode=mode,
            )
            return search_retrieval(
                connection,
                query,
                settings=settings,
                mode=RetrievalMode.HYBRID_RRF,
                limit=limit,
                provider_targets=[local_target],
                chunking_strategy=chunking_strategy,
                require_vector_branch=True,
                request_metadata=request_metadata,
                rerank_override=rerank_override,
                rerank_provider=rerank_provider,
            )

    raise RetrievalBenchmarkModeError(f"Unsupported retrieval benchmark mode: {mode.value}")


def _require_local_embedding_target(
    *,
    settings: Settings,
    mode: RetrievalBenchmarkMode,
) -> EmbeddingProviderTarget:
    local_target = resolve_exact_embedding_provider_target(
        settings=settings,
        provider_key="local",
    )
    if local_target is None:
        raise RetrievalBenchmarkModeError(
            f"Retrieval mode {mode.value} is disabled: local_embedding_provider_not_configured"
        )
    return local_target
