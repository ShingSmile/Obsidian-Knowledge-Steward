from __future__ import annotations

from enum import Enum
import json
from pathlib import Path
import sqlite3
import time
from typing import Sequence

from app.config import RerankConfig, Settings, get_settings
from app.retrieval.rerank import RerankProvider
from app.contracts.workflow import (
    RetrievalMetadataFilter,
    RetrievalSearchResponse,
    RetrievedChunkCandidate,
    RoutingDecisions,
)
from app.indexing.store import (
    connect_sqlite,
    initialize_index_db,
    rebuild_chunk_fts_v2_index,
)
from app.retrieval.embeddings import EmbeddingProviderTarget, embed_texts
from app.retrieval.hybrid import HYBRID_BRANCH_MIN_LIMIT, _fuse_candidates, search_hybrid_chunks
from app.retrieval.query_parser import (
    ExecutionPlan,
    HardFilters,
    QueryParser,
    QueryParserError,
    QueryRouter,
    _compile_hard_filter_clauses,
    apply_fuzzy_boost,
    fuse_multi_query,
)
from app.retrieval.sqlite_fts import (
    _build_filter_sql,
    _compute_hint_boost,
    _compute_normalized_query_boost,
    _escape_like_contains,
    _extract_query_hints,
    _merge_candidate_rows,
    _normalize_metadata_filter,
    _normalize_query,
    search_chunks,
)
from app.retrieval.sqlite_vector import (
    _build_snippet,
    _cosine_similarity,
    _parse_embedding,
    _vector_norm,
    search_chunk_vectors,
)


class ChunkingStrategy(str, Enum):
    V1_HEADING = "v1_heading"
    V2_SECTION_CHUNK = "v2_section_chunk"


class RetrievalMode(str, Enum):
    FTS_ONLY = "fts_only"
    VECTOR_ONLY = "vector_only"
    HYBRID_RRF = "hybrid_rrf"


class ChunkingStrategyError(ValueError):
    pass


REQUEST_METADATA_KEY = "chunking_strategy"


def resolve_chunking_strategy(
    *,
    settings: Settings,
    request_metadata: dict[str, object] | None = None,
    chunking_strategy: ChunkingStrategy | str | None = None,
) -> ChunkingStrategy:
    raw_strategy: object | None = chunking_strategy
    if raw_strategy is None and request_metadata:
        raw_strategy = request_metadata.get(REQUEST_METADATA_KEY)
    if raw_strategy is None:
        raw_strategy = settings.retrieval_chunking_strategy

    if isinstance(raw_strategy, ChunkingStrategy):
        return raw_strategy
    if not isinstance(raw_strategy, str):
        raise ChunkingStrategyError("chunking_strategy must be a string.")

    try:
        return ChunkingStrategy(raw_strategy)
    except ValueError as exc:
        allowed = ", ".join(strategy.value for strategy in ChunkingStrategy)
        raise ChunkingStrategyError(
            f"Unsupported chunking_strategy {raw_strategy!r}; expected one of: {allowed}."
        ) from exc


def _normalize_mode(mode: RetrievalMode | str) -> RetrievalMode:
    if isinstance(mode, RetrievalMode):
        return mode
    try:
        return RetrievalMode(mode)
    except ValueError as exc:
        allowed = ", ".join(retrieval_mode.value for retrieval_mode in RetrievalMode)
        raise ValueError(f"Unsupported retrieval mode {mode!r}; expected one of: {allowed}.") from exc


def search_retrieval_in_db(
    db_path: Path,
    query: str,
    *,
    settings: Settings | None = None,
    mode: RetrievalMode | str = RetrievalMode.HYBRID_RRF,
    limit: int = 5,
    metadata_filter: RetrievalMetadataFilter | None = None,
    provider_preference: str | None = None,
    provider_targets: Sequence[EmbeddingProviderTarget] | None = None,
    allow_filter_fallback: bool = True,
    request_metadata: dict[str, object] | None = None,
    chunking_strategy: ChunkingStrategy | str | None = None,
    require_vector_branch: bool = False,
    hard_filters: HardFilters | None = None,
    rerank_provider: RerankProvider | None = None,
) -> RetrievalSearchResponse:
    runtime_settings = settings or get_settings()
    resolved_strategy = resolve_chunking_strategy(
        settings=runtime_settings,
        request_metadata=request_metadata,
        chunking_strategy=chunking_strategy,
    )

    # Extract use_rerank override from request_metadata
    rerank_override: bool | None = None
    if request_metadata is not None and "use_rerank" in request_metadata:
        rerank_override = bool(request_metadata["use_rerank"])

    # Auto-create default provider if rerank is active and no provider injected
    if rerank_provider is None and runtime_settings.rerank.enabled:
        from app.retrieval.rerank import HuggingFaceRerankProvider

        rerank_provider = HuggingFaceRerankProvider(
            runtime_settings.rerank.model,
            use_fp16=runtime_settings.rerank.use_fp16,
        )

    initialized_db_path = initialize_index_db(
        db_path,
        settings=runtime_settings,
    )
    connection = connect_sqlite(initialized_db_path)
    try:
        return search_retrieval(
            connection,
            query,
            settings=runtime_settings,
            mode=mode,
            limit=limit,
            metadata_filter=metadata_filter,
            provider_preference=provider_preference,
            provider_targets=provider_targets,
            allow_filter_fallback=allow_filter_fallback,
            request_metadata=request_metadata,
            chunking_strategy=resolved_strategy,
            require_vector_branch=require_vector_branch,
            hard_filters=hard_filters,
            rerank_provider=rerank_provider,
            rerank_override=rerank_override,
        )
    finally:
        connection.close()


def search_retrieval(
    connection: sqlite3.Connection,
    query: str,
    *,
    settings: Settings,
    mode: RetrievalMode | str = RetrievalMode.HYBRID_RRF,
    limit: int = 5,
    metadata_filter: RetrievalMetadataFilter | None = None,
    provider_preference: str | None = None,
    provider_targets: Sequence[EmbeddingProviderTarget] | None = None,
    allow_filter_fallback: bool = True,
    request_metadata: dict[str, object] | None = None,
    chunking_strategy: ChunkingStrategy | str | None = None,
    require_vector_branch: bool = False,
    hard_filters: HardFilters | None = None,
    rerank_provider: RerankProvider | None = None,
    rerank_override: bool | None = None,
) -> RetrievalSearchResponse:
    if limit <= 0:
        raise ValueError("Search limit must be greater than 0.")

    resolved_strategy = resolve_chunking_strategy(
        settings=settings,
        request_metadata=request_metadata,
        chunking_strategy=chunking_strategy,
    )
    resolved_mode = _normalize_mode(mode)

    parser_enabled = _resolve_parser_enabled(settings, request_metadata)

    if parser_enabled:
        try:
            return _search_with_parser(
                connection,
                query,
                settings=settings,
                mode=resolved_mode,
                limit=limit,
                metadata_filter=metadata_filter,
                provider_preference=provider_preference,
                provider_targets=provider_targets,
                allow_filter_fallback=allow_filter_fallback,
                require_vector_branch=require_vector_branch,
                chunking_strategy=resolved_strategy,
                rerank_provider=rerank_provider,
                rerank_override=rerank_override,
            )
        except QueryParserError as e:
            response = _dispatch_retrieval(
                connection,
                query,
                settings=settings,
                mode=resolved_mode,
                limit=limit,
                metadata_filter=metadata_filter,
                provider_preference=provider_preference,
                provider_targets=provider_targets,
                allow_filter_fallback=allow_filter_fallback,
                require_vector_branch=require_vector_branch,
                hard_filters=hard_filters,
                chunking_strategy=resolved_strategy,
                raw_query_for_fts=None,
                rerank_provider=rerank_provider,
                rerank_override=rerank_override,
            )
            return response.model_copy(update={
                "query_parser_status": "failed",
                "query_parser_failure_reason": str(e)[:200],
            })

    response = _dispatch_retrieval(
        connection,
        query,
        settings=settings,
        mode=resolved_mode,
        limit=limit,
        metadata_filter=metadata_filter,
        provider_preference=provider_preference,
        provider_targets=provider_targets,
        allow_filter_fallback=allow_filter_fallback,
        require_vector_branch=require_vector_branch,
        hard_filters=hard_filters,
        chunking_strategy=resolved_strategy,
        raw_query_for_fts=None,
        rerank_provider=rerank_provider,
        rerank_override=rerank_override,
    )
    return response.model_copy(update={"query_parser_status": "disabled"})


def _resolve_parser_enabled(
    settings: Settings,
    request_metadata: dict[str, object] | None = None,
) -> bool:
    """Resolve whether the query parser should be used.

    Priority: ``request_metadata["use_query_parser"]`` over
    ``settings.query_parser.enabled``.  Default: ``False``.
    """
    if request_metadata and "use_query_parser" in request_metadata:
        return bool(request_metadata["use_query_parser"])
    return settings.query_parser.enabled


def _build_routing_decisions(plan: ExecutionPlan) -> RoutingDecisions:
    """Build ``RoutingDecisions`` from an ``ExecutionPlan``."""
    hard_dims: list[str] = []
    hf = plan.hard_filter_clauses
    if hf.date is not None:
        hard_dims.append("date")
    if hf.note_type is not None:
        hard_dims.append("note_type")
    if hf.tags is not None:
        hard_dims.append("tags")

    return RoutingDecisions(
        applied_hard_filter_dimensions=hard_dims,
        applied_fuzzy_boost_dimensions=[d.dimension for d in plan.fuzzy_descriptors],
        multi_query_kind=plan.multi_query_kind,
        sub_query_count=len(plan.sub_queries),
    )


def _dispatch_retrieval(
    connection: sqlite3.Connection,
    query: str,
    *,
    settings: Settings,
    mode: RetrievalMode,
    limit: int,
    metadata_filter: RetrievalMetadataFilter | None = None,
    provider_preference: str | None = None,
    provider_targets: Sequence[EmbeddingProviderTarget] | None = None,
    allow_filter_fallback: bool = True,
    require_vector_branch: bool = False,
    hard_filters: HardFilters | None = None,
    chunking_strategy: ChunkingStrategy,
    raw_query_for_fts: str | None = None,
    rerank_provider: RerankProvider | None = None,
    rerank_override: bool | None = None,
) -> RetrievalSearchResponse:
    """Dispatch to ``_search_v1`` or ``_search_v2`` based on *chunking_strategy*,
    then tag the response with that strategy."""
    if chunking_strategy == ChunkingStrategy.V1_HEADING:
        response = _search_v1(
            connection,
            query,
            settings=settings,
            mode=mode,
            limit=limit,
            metadata_filter=metadata_filter,
            provider_preference=provider_preference,
            provider_targets=provider_targets,
            allow_filter_fallback=allow_filter_fallback,
            require_vector_branch=require_vector_branch,
            hard_filters=hard_filters,
            raw_query_for_fts=raw_query_for_fts,
            rerank_provider=rerank_provider,
            rerank_override=rerank_override,
        )
        return _tag_response(response, ChunkingStrategy.V1_HEADING)

    response = _search_v2(
        connection,
        query,
        settings=settings,
        mode=mode,
        limit=limit,
        metadata_filter=metadata_filter,
        provider_preference=provider_preference,
        provider_targets=provider_targets,
        allow_filter_fallback=allow_filter_fallback,
        require_vector_branch=require_vector_branch,
        hard_filters=hard_filters,
        raw_query_for_fts=raw_query_for_fts,
        rerank_provider=rerank_provider,
        rerank_override=rerank_override,
    )
    return _tag_response(response, ChunkingStrategy.V2_SECTION_CHUNK)


def _search_with_parser(
    connection: sqlite3.Connection,
    query: str,
    *,
    settings: Settings,
    mode: RetrievalMode,
    limit: int,
    metadata_filter: RetrievalMetadataFilter | None = None,
    provider_preference: str | None = None,
    provider_targets: Sequence[EmbeddingProviderTarget] | None = None,
    allow_filter_fallback: bool = True,
    require_vector_branch: bool = False,
    chunking_strategy: ChunkingStrategy,
    rerank_provider: RerankProvider | None = None,
    rerank_override: bool | None = None,
) -> RetrievalSearchResponse:
    """Parser-enabled retrieval orchestration (spec SS5.1)."""
    t0 = time.perf_counter()

    parser = QueryParser.from_settings(settings)
    structured = parser.parse(query)
    plan = QueryRouter.route(structured, settings.query_parser, limit, raw_query=query)

    per_query_top_k = settings.query_parser.per_query_top_k

    # Get primary response as base (preserves chunking_strategy, provider_name, etc.)
    primary_response = _dispatch_retrieval(
        connection,
        plan.primary_query,
        settings=settings,
        mode=mode,
        limit=per_query_top_k,
        metadata_filter=metadata_filter,
        provider_preference=provider_preference,
        provider_targets=provider_targets,
        allow_filter_fallback=allow_filter_fallback,
        require_vector_branch=require_vector_branch,
        hard_filters=plan.hard_filter_clauses,
        chunking_strategy=chunking_strategy,
        raw_query_for_fts=plan.raw_primary_query,
        rerank_provider=rerank_provider,
        rerank_override=rerank_override,
    )
    per_query_candidates = [primary_response.candidates]

    # Run sub-queries (use clean query, no raw_query_for_fts)
    for q in plan.sub_queries:
        resp = _dispatch_retrieval(
            connection,
            q,
            settings=settings,
            mode=mode,
            limit=per_query_top_k,
            metadata_filter=metadata_filter,
            provider_preference=provider_preference,
            provider_targets=provider_targets,
            allow_filter_fallback=allow_filter_fallback,
            require_vector_branch=require_vector_branch,
            hard_filters=plan.hard_filter_clauses,
            chunking_strategy=chunking_strategy,
            rerank_provider=rerank_provider,
            rerank_override=rerank_override,
        )
        per_query_candidates.append(resp.candidates)

    fused = fuse_multi_query(per_query_candidates, plan)
    boosted = apply_fuzzy_boost(fused, plan.fuzzy_descriptors)
    truncated = boosted[:limit]

    latency_ms = (time.perf_counter() - t0) * 1000

    # Tag candidates with rank and chunking_strategy
    tagged = [
        c.model_copy(
            update={
                "chunking_strategy": chunking_strategy.value,
                "rank": rank,
            }
        )
        for rank, c in enumerate(truncated, start=1)
    ]

    return primary_response.model_copy(update={
        "candidates": tagged,
        "structured_query": structured,
        "routing_decisions": _build_routing_decisions(plan),
        "query_parser_status": "ok",
        "query_parser_latency_ms": latency_ms,
    })


def _search_v1(
    connection: sqlite3.Connection,
    query: str,
    *,
    settings: Settings,
    mode: RetrievalMode,
    limit: int,
    metadata_filter: RetrievalMetadataFilter | None,
    provider_preference: str | None,
    provider_targets: Sequence[EmbeddingProviderTarget] | None,
    allow_filter_fallback: bool,
    require_vector_branch: bool,
    hard_filters: HardFilters | None = None,
    raw_query_for_fts: str | None = None,
    rerank_provider: RerankProvider | None = None,
    rerank_override: bool | None = None,
) -> RetrievalSearchResponse:
    match mode:
        case RetrievalMode.FTS_ONLY:
            return search_chunks(
                connection,
                query,
                limit=limit,
                metadata_filter=metadata_filter,
                allow_filter_fallback=allow_filter_fallback,
                vault_root=settings.sample_vault_dir,
                hard_filters=hard_filters,
                raw_query_for_fts=raw_query_for_fts,
            )
        case RetrievalMode.VECTOR_ONLY:
            return search_chunk_vectors(
                connection,
                query,
                settings=settings,
                limit=limit,
                metadata_filter=metadata_filter,
                provider_preference=provider_preference,
                provider_targets=provider_targets,
                allow_filter_fallback=allow_filter_fallback,
                hard_filters=hard_filters,
            )
        case RetrievalMode.HYBRID_RRF:
            if require_vector_branch or provider_targets is not None:
                return _search_v1_hybrid(
                    connection,
                    query,
                    settings=settings,
                    limit=limit,
                    metadata_filter=metadata_filter,
                    provider_preference=provider_preference,
                    provider_targets=provider_targets,
                    allow_filter_fallback=allow_filter_fallback,
                    require_vector_branch=require_vector_branch,
                    hard_filters=hard_filters,
                    raw_query_for_fts=raw_query_for_fts,
                    rerank_provider=rerank_provider,
                    rerank_override=rerank_override,
                )
            rerank_config = settings.rerank if (rerank_provider is not None or rerank_override is True or settings.rerank.enabled) else None
            return search_hybrid_chunks(
                connection,
                query,
                settings=settings,
                limit=limit,
                metadata_filter=metadata_filter,
                provider_preference=provider_preference,
                allow_filter_fallback=allow_filter_fallback,
                raw_query_for_fts=raw_query_for_fts,
                rerank_config=rerank_config,
                rerank_provider=rerank_provider,
                rerank_override=rerank_override,
            )


def _search_v1_hybrid(
    connection: sqlite3.Connection,
    query: str,
    *,
    settings: Settings,
    limit: int,
    metadata_filter: RetrievalMetadataFilter | None,
    provider_preference: str | None,
    provider_targets: Sequence[EmbeddingProviderTarget] | None,
    allow_filter_fallback: bool,
    require_vector_branch: bool,
    hard_filters: HardFilters | None = None,
    raw_query_for_fts: str | None = None,
    rerank_provider: RerankProvider | None = None,
    rerank_override: bool | None = None,
) -> RetrievalSearchResponse:
    rerank_config = settings.rerank if (rerank_provider is not None or rerank_override is True or settings.rerank.enabled) else None
    requested_filter = _normalize_metadata_filter(
        metadata_filter,
        vault_root=settings.sample_vault_dir,
    )
    primary_response = _search_v1_hybrid_once(
        connection,
        query,
        settings=settings,
        limit=limit,
        metadata_filter=requested_filter,
        provider_preference=provider_preference,
        provider_targets=provider_targets,
        require_vector_branch=require_vector_branch,
        hard_filters=hard_filters,
        raw_query_for_fts=raw_query_for_fts,
        rerank_config=rerank_config,
        rerank_provider=rerank_provider,
        rerank_override=rerank_override,
    )
    if primary_response.candidates or primary_response.disabled:
        return primary_response

    if allow_filter_fallback and not requested_filter.is_empty():
        fallback_response = _search_v1_hybrid_once(
            connection,
            query,
            settings=settings,
            limit=limit,
            metadata_filter=RetrievalMetadataFilter(),
            provider_preference=provider_preference,
            provider_targets=provider_targets,
            require_vector_branch=require_vector_branch,
            hard_filters=hard_filters,
            raw_query_for_fts=raw_query_for_fts,
            rerank_config=rerank_config,
            rerank_provider=rerank_provider,
            rerank_override=rerank_override,
        )
        return fallback_response.model_copy(
            update={
                "requested_filters": requested_filter,
                "effective_filters": RetrievalMetadataFilter(),
                "fallback_used": True,
                "fallback_reason": "metadata_filters_too_strict",
            }
        )

    return primary_response


def _search_v1_hybrid_once(
    connection: sqlite3.Connection,
    query: str,
    *,
    settings: Settings,
    limit: int,
    metadata_filter: RetrievalMetadataFilter,
    provider_preference: str | None,
    provider_targets: Sequence[EmbeddingProviderTarget] | None,
    require_vector_branch: bool,
    hard_filters: HardFilters | None = None,
    raw_query_for_fts: str | None = None,
    rerank_config: RerankConfig | None = None,
    rerank_provider: RerankProvider | None = None,
    rerank_override: bool | None = None,
) -> RetrievalSearchResponse:
    branch_limit = max(limit, HYBRID_BRANCH_MIN_LIMIT)
    fts_response = search_chunks(
        connection,
        query,
        limit=branch_limit,
        metadata_filter=metadata_filter,
        allow_filter_fallback=False,
        vault_root=settings.sample_vault_dir,
        hard_filters=hard_filters,
        raw_query_for_fts=raw_query_for_fts,
    )
    vector_response = search_chunk_vectors(
        connection,
        query,
        settings=settings,
        limit=branch_limit,
        metadata_filter=metadata_filter,
        provider_preference=provider_preference,
        provider_targets=provider_targets,
        allow_filter_fallback=False,
        hard_filters=hard_filters,
    )
    if require_vector_branch and vector_response.disabled:
        return vector_response.model_copy(
            update={
                "requested_filters": metadata_filter,
                "effective_filters": metadata_filter,
            }
        )

    candidates, rerank_status, rerank_truncation_count = _fuse_candidates(
        query=query,
        lexical_candidates=fts_response.candidates,
        vector_candidates=vector_response.candidates,
        limit=limit,
        rerank_config=rerank_config,
        rerank_provider=rerank_provider,
        rerank_override=rerank_override,
    )
    return RetrievalSearchResponse(
        candidates=candidates,
        requested_filters=metadata_filter,
        effective_filters=metadata_filter,
        fallback_used=False,
        fallback_reason=None,
        provider_name=vector_response.provider_name,
        model_name=vector_response.model_name,
        rerank_status=rerank_status,
        rerank_truncation_count=rerank_truncation_count,
    )


def _search_v2(
    connection: sqlite3.Connection,
    query: str,
    *,
    settings: Settings,
    mode: RetrievalMode,
    limit: int,
    metadata_filter: RetrievalMetadataFilter | None,
    provider_preference: str | None,
    provider_targets: Sequence[EmbeddingProviderTarget] | None,
    allow_filter_fallback: bool,
    require_vector_branch: bool,
    hard_filters: HardFilters | None = None,
    raw_query_for_fts: str | None = None,
    rerank_provider: RerankProvider | None = None,
    rerank_override: bool | None = None,
) -> RetrievalSearchResponse:
    match mode:
        case RetrievalMode.FTS_ONLY:
            return _search_v2_fts(
                connection,
                query,
                settings=settings,
                limit=limit,
                metadata_filter=metadata_filter,
                allow_filter_fallback=allow_filter_fallback,
                hard_filters=hard_filters,
                raw_query_for_fts=raw_query_for_fts,
            )
        case RetrievalMode.VECTOR_ONLY:
            return _search_v2_vector(
                connection,
                query,
                settings=settings,
                limit=limit,
                metadata_filter=metadata_filter,
                provider_preference=provider_preference,
                provider_targets=provider_targets,
                allow_filter_fallback=allow_filter_fallback,
                hard_filters=hard_filters,
            )
        case RetrievalMode.HYBRID_RRF:
            return _search_v2_hybrid(
                connection,
                query,
                settings=settings,
                limit=limit,
                metadata_filter=metadata_filter,
                provider_preference=provider_preference,
                provider_targets=provider_targets,
                allow_filter_fallback=allow_filter_fallback,
                require_vector_branch=require_vector_branch,
                hard_filters=hard_filters,
                raw_query_for_fts=raw_query_for_fts,
                rerank_provider=rerank_provider,
                rerank_override=rerank_override,
            )


def _ensure_chunk_fts_v2_ready(connection: sqlite3.Connection) -> None:
    chunk_count = connection.execute("SELECT COUNT(*) FROM chunk_v2;").fetchone()[0]
    if chunk_count == 0:
        return

    fts_count = connection.execute("SELECT COUNT(*) FROM chunk_fts_v2;").fetchone()[0]
    if fts_count == 0:
        rebuild_chunk_fts_v2_index(connection)


def _search_v2_fts(
    connection: sqlite3.Connection,
    query: str,
    *,
    settings: Settings,
    limit: int,
    metadata_filter: RetrievalMetadataFilter | None,
    allow_filter_fallback: bool,
    hard_filters: HardFilters | None = None,
    raw_query_for_fts: str | None = None,
) -> RetrievalSearchResponse:
    _ensure_chunk_fts_v2_ready(connection)
    effective_raw = raw_query_for_fts if raw_query_for_fts is not None else query
    query_hints = _extract_query_hints(effective_raw)
    normalized_query = _normalize_query(
        connection,
        effective_raw,
        fts_table="chunk_fts_v2",
    )
    requested_filter = _normalize_metadata_filter(
        metadata_filter,
        vault_root=settings.sample_vault_dir,
    )
    candidates = _query_v2_fts_candidates(
        connection,
        normalized_query,
        limit=limit,
        metadata_filter=requested_filter,
        query_hints=query_hints,
        hard_filters=hard_filters,
    )

    fallback_used = False
    fallback_reason: str | None = None
    effective_filter = requested_filter
    if not candidates and allow_filter_fallback and not requested_filter.is_empty():
        fallback_used = True
        fallback_reason = "metadata_filters_too_strict"
        effective_filter = RetrievalMetadataFilter()
        candidates = _query_v2_fts_candidates(
            connection,
            normalized_query,
            limit=limit,
            metadata_filter=effective_filter,
            query_hints=query_hints,
            hard_filters=hard_filters,
        )

    return RetrievalSearchResponse(
        candidates=candidates,
        chunking_strategy=ChunkingStrategy.V2_SECTION_CHUNK.value,
        requested_filters=requested_filter,
        effective_filters=effective_filter,
        fallback_used=fallback_used,
        fallback_reason=fallback_reason,
    )


def _query_v2_fts_candidates(
    connection: sqlite3.Connection,
    normalized_query: str | None,
    *,
    limit: int,
    metadata_filter: RetrievalMetadataFilter,
    query_hints: list[str],
    hard_filters: HardFilters | None = None,
) -> list[RetrievedChunkCandidate]:
    rows: list[sqlite3.Row] = []
    if normalized_query is not None:
        filter_clauses, filter_params = _build_filter_sql(metadata_filter)
        hard_filter_sql, hard_filter_params = _compile_hard_filter_clauses(hard_filters)
        where_clauses = ["chunk_fts_v2 MATCH ?"]
        where_clauses.extend(filter_clauses)
        params: list[object] = [normalized_query, *filter_params, *hard_filter_params, limit]

        rows = connection.execute(
            f"""
            SELECT
                chunk_fts_v2.chunk_id AS chunk_id,
                chunk_fts_v2.section_id AS section_id,
                chunk_fts_v2.note_id AS note_id,
                note.path AS path,
                note.title AS title,
                note.note_type AS note_type,
                note.template_family AS template_family,
                note.daily_note_date AS daily_note_date,
                note.tags_json AS tags_json,
                note.updated_at AS updated_at,
                note.source_mtime_ns AS source_mtime_ns,
                chunk_v2.heading_path AS heading_path,
                chunk_v2.local_heading_path AS local_heading_path,
                chunk_v2.start_line AS start_line,
                chunk_v2.end_line AS end_line,
                chunk_v2.text AS text,
                chunk_v2.char_count AS chunk_char_count,
                chunk_v2.is_oversized AS chunk_is_oversized,
                section_v2.start_line AS section_start_line,
                section_v2.end_line AS section_end_line,
                section_v2.text AS section_text,
                section_v2.char_count AS section_char_count,
                section_v2.is_oversized AS section_is_oversized,
                -bm25(chunk_fts_v2) AS score,
                snippet(chunk_fts_v2, -1, '[', ']', '...', 12) AS snippet
            FROM chunk_fts_v2
            INNER JOIN chunk_v2 ON chunk_v2.chunk_id = chunk_fts_v2.chunk_id
            INNER JOIN section_v2 ON section_v2.section_id = chunk_v2.section_id
            INNER JOIN note ON note.note_id = chunk_v2.note_id
            WHERE {' AND '.join(where_clauses)}{hard_filter_sql}
            ORDER BY score DESC, note.path ASC, chunk_v2.start_line ASC
            LIMIT ?;
            """,
            params,
        ).fetchall()

    if query_hints:
        rows = _merge_candidate_rows(
            base_rows=rows,
            supplemental_rows=_query_v2_hint_rows(
                connection,
                normalized_query,
                metadata_filter=metadata_filter,
                query_hints=query_hints,
                hard_filters=hard_filters,
            ),
        )

    candidates = [
        _build_v2_candidate_from_row(
            row,
            retrieval_source="sqlite_fts",
            score=(
                row["score"]
                + _compute_hint_boost(row, query_hints)
                + _compute_normalized_query_boost(row, normalized_query)
            ),
            snippet=row["snippet"],
        )
        for row in rows
    ]
    candidates.sort(
        key=lambda candidate: (
            -candidate.score,
            candidate.path,
            candidate.start_line,
        )
    )
    return candidates[:limit]


def _query_v2_hint_rows(
    connection: sqlite3.Connection,
    normalized_query: str | None,
    *,
    metadata_filter: RetrievalMetadataFilter,
    query_hints: list[str],
    hard_filters: HardFilters | None = None,
) -> list[sqlite3.Row]:
    filter_clauses, filter_params = _build_filter_sql(metadata_filter)
    hard_filter_sql, hard_filter_params = _compile_hard_filter_clauses(hard_filters)
    hint_clauses, hint_params = _build_v2_hint_sql(query_hints)
    if not hint_clauses:
        return []

    where_clauses = list(filter_clauses)
    where_clauses.append(f"({' OR '.join(hint_clauses)})")
    params: list[object] = [*filter_params, *hint_params, *hard_filter_params]
    _ = normalized_query

    return connection.execute(
        f"""
        SELECT
            chunk_v2.chunk_id AS chunk_id,
            chunk_v2.section_id AS section_id,
            chunk_v2.note_id AS note_id,
            note.path AS path,
            note.title AS title,
            note.note_type AS note_type,
            note.template_family AS template_family,
            note.daily_note_date AS daily_note_date,
            note.tags_json AS tags_json,
            note.updated_at AS updated_at,
            note.source_mtime_ns AS source_mtime_ns,
            chunk_v2.heading_path AS heading_path,
            chunk_v2.local_heading_path AS local_heading_path,
            chunk_v2.start_line AS start_line,
            chunk_v2.end_line AS end_line,
            chunk_v2.text AS text,
            chunk_v2.char_count AS chunk_char_count,
            chunk_v2.is_oversized AS chunk_is_oversized,
            section_v2.start_line AS section_start_line,
            section_v2.end_line AS section_end_line,
            section_v2.text AS section_text,
            section_v2.char_count AS section_char_count,
            section_v2.is_oversized AS section_is_oversized,
            0.0 AS score,
            substr(chunk_v2.text, 1, 240) AS snippet
        FROM chunk_v2
        INNER JOIN section_v2 ON section_v2.section_id = chunk_v2.section_id
        INNER JOIN note ON note.note_id = chunk_v2.note_id
        WHERE {' AND '.join(where_clauses)}{hard_filter_sql}
        ORDER BY score DESC, note.path ASC, chunk_v2.start_line ASC;
        """,
        params,
    ).fetchall()


def _build_v2_hint_sql(query_hints: list[str]) -> tuple[list[str], list[object]]:
    clauses: list[str] = []
    params: list[object] = []
    for hint in query_hints:
        normalized_hint = hint.casefold()
        like_param = f"%{_escape_like_contains(normalized_hint)}%"
        clauses.append(
            "("
            "lower(note.path) LIKE ? ESCAPE '\\' OR "
            "lower(note.title) LIKE ? ESCAPE '\\' OR "
            "lower(COALESCE(chunk_v2.heading_path, '')) LIKE ? ESCAPE '\\' OR "
            "lower(COALESCE(chunk_v2.local_heading_path, '')) LIKE ? ESCAPE '\\' OR "
            "lower(chunk_v2.text) LIKE ? ESCAPE '\\'"
            ")"
        )
        params.extend([like_param, like_param, like_param, like_param, like_param])
    return clauses, params


def _search_v2_vector(
    connection: sqlite3.Connection,
    query: str,
    *,
    settings: Settings,
    limit: int,
    metadata_filter: RetrievalMetadataFilter | None,
    provider_preference: str | None,
    provider_targets: Sequence[EmbeddingProviderTarget] | None,
    allow_filter_fallback: bool,
    hard_filters: HardFilters | None = None,
) -> RetrievalSearchResponse:
    normalized_query = query.strip()
    if not normalized_query:
        raise ValueError("Vector search query must be a non-empty string.")

    requested_filter = _normalize_metadata_filter(
        metadata_filter,
        vault_root=settings.sample_vault_dir,
    )
    query_embedding_result = embed_texts(
        [normalized_query],
        settings=settings,
        provider_preference=provider_preference,
        provider_targets=provider_targets,
    )
    if query_embedding_result.disabled:
        return RetrievalSearchResponse(
            candidates=[],
            chunking_strategy=ChunkingStrategy.V2_SECTION_CHUNK.value,
            requested_filters=requested_filter,
            effective_filters=requested_filter,
            disabled=True,
            disabled_reason=query_embedding_result.disabled_reason,
            provider_name=query_embedding_result.provider_name,
            model_name=query_embedding_result.model_name,
        )

    matching_embedding_count = _count_v2_matching_embeddings(
        connection,
        provider_key=query_embedding_result.provider_key or "",
        model_name=query_embedding_result.model_name or "",
    )
    if matching_embedding_count == 0:
        chunk_count = connection.execute("SELECT COUNT(*) FROM chunk_v2;").fetchone()[0]
        if chunk_count > 0:
            return RetrievalSearchResponse(
                candidates=[],
                chunking_strategy=ChunkingStrategy.V2_SECTION_CHUNK.value,
                requested_filters=requested_filter,
                effective_filters=requested_filter,
                disabled=True,
                disabled_reason="vector_index_not_ready",
                provider_name=query_embedding_result.provider_name,
                model_name=query_embedding_result.model_name,
            )

    candidates = _query_v2_vector_candidates(
        connection,
        query_embedding=query_embedding_result.embeddings[0],
        limit=limit,
        metadata_filter=requested_filter,
        provider_key=query_embedding_result.provider_key or "",
        model_name=query_embedding_result.model_name or "",
        hard_filters=hard_filters,
    )

    fallback_used = False
    fallback_reason: str | None = None
    effective_filter = requested_filter
    if not candidates and allow_filter_fallback and not requested_filter.is_empty():
        fallback_used = True
        fallback_reason = "metadata_filters_too_strict"
        effective_filter = RetrievalMetadataFilter()
        candidates = _query_v2_vector_candidates(
            connection,
            query_embedding=query_embedding_result.embeddings[0],
            limit=limit,
            metadata_filter=effective_filter,
            provider_key=query_embedding_result.provider_key or "",
            model_name=query_embedding_result.model_name or "",
            hard_filters=hard_filters,
        )

    return RetrievalSearchResponse(
        candidates=candidates,
        chunking_strategy=ChunkingStrategy.V2_SECTION_CHUNK.value,
        requested_filters=requested_filter,
        effective_filters=effective_filter,
        fallback_used=fallback_used,
        fallback_reason=fallback_reason,
        provider_name=query_embedding_result.provider_name,
        model_name=query_embedding_result.model_name,
    )


def _count_v2_matching_embeddings(
    connection: sqlite3.Connection,
    *,
    provider_key: str,
    model_name: str,
) -> int:
    return connection.execute(
        """
        SELECT COUNT(*)
        FROM chunk_embedding_v2
        WHERE provider_key = ? AND model_name = ?;
        """,
        (provider_key, model_name),
    ).fetchone()[0]


def _query_v2_vector_candidates(
    connection: sqlite3.Connection,
    *,
    query_embedding: list[float],
    limit: int,
    metadata_filter: RetrievalMetadataFilter,
    provider_key: str,
    model_name: str,
    hard_filters: HardFilters | None = None,
) -> list[RetrievedChunkCandidate]:
    query_norm = _vector_norm(query_embedding)
    if query_norm <= 0:
        return []

    filter_clauses, filter_params = _build_filter_sql(metadata_filter)
    hard_filter_sql, hard_filter_params = _compile_hard_filter_clauses(hard_filters)
    where_clauses = [
        "chunk_embedding_v2.provider_key = ?",
        "chunk_embedding_v2.model_name = ?",
    ]
    where_clauses.extend(filter_clauses)
    params: list[object] = [provider_key, model_name, *filter_params, *hard_filter_params]

    rows = connection.execute(
        f"""
        SELECT
            chunk_embedding_v2.embedding_json AS embedding_json,
            chunk_embedding_v2.vector_norm AS vector_norm,
            chunk_v2.chunk_id AS chunk_id,
            chunk_v2.section_id AS section_id,
            chunk_v2.note_id AS note_id,
            note.path AS path,
            note.title AS title,
            note.note_type AS note_type,
            note.template_family AS template_family,
            note.daily_note_date AS daily_note_date,
            note.tags_json AS tags_json,
            note.updated_at AS updated_at,
            note.source_mtime_ns AS source_mtime_ns,
            chunk_v2.heading_path AS heading_path,
            chunk_v2.local_heading_path AS local_heading_path,
            chunk_v2.start_line AS start_line,
            chunk_v2.end_line AS end_line,
            chunk_v2.text AS text,
            chunk_v2.char_count AS chunk_char_count,
            chunk_v2.is_oversized AS chunk_is_oversized,
            section_v2.start_line AS section_start_line,
            section_v2.end_line AS section_end_line,
            section_v2.text AS section_text,
            section_v2.char_count AS section_char_count,
            section_v2.is_oversized AS section_is_oversized
        FROM chunk_embedding_v2
        INNER JOIN chunk_v2 ON chunk_v2.chunk_id = chunk_embedding_v2.chunk_id
        INNER JOIN section_v2 ON section_v2.section_id = chunk_v2.section_id
        INNER JOIN note ON note.note_id = chunk_v2.note_id
        WHERE {' AND '.join(where_clauses)}{hard_filter_sql};
        """,
        params,
    ).fetchall()

    candidates: list[RetrievedChunkCandidate] = []
    for row in rows:
        candidate_embedding = _parse_embedding(row["embedding_json"])
        if len(candidate_embedding) != len(query_embedding):
            continue

        candidate_norm = float(row["vector_norm"] or 0.0)
        if candidate_norm <= 0:
            continue

        score = _cosine_similarity(
            query_embedding=query_embedding,
            query_norm=query_norm,
            candidate_embedding=candidate_embedding,
            candidate_norm=candidate_norm,
        )
        if score <= 0:
            continue

        text = row["text"]
        candidates.append(
            _build_v2_candidate_from_row(
                row,
                retrieval_source="sqlite_vector",
                score=score,
                snippet=_build_snippet(text),
            )
        )

    candidates.sort(
        key=lambda candidate: (
            -candidate.score,
            candidate.path,
            candidate.start_line,
        )
    )
    return candidates[:limit]


def _search_v2_hybrid(
    connection: sqlite3.Connection,
    query: str,
    *,
    settings: Settings,
    limit: int,
    metadata_filter: RetrievalMetadataFilter | None,
    provider_preference: str | None,
    provider_targets: Sequence[EmbeddingProviderTarget] | None,
    allow_filter_fallback: bool,
    require_vector_branch: bool,
    hard_filters: HardFilters | None = None,
    raw_query_for_fts: str | None = None,
    rerank_provider: RerankProvider | None = None,
    rerank_override: bool | None = None,
) -> RetrievalSearchResponse:
    rerank_config = settings.rerank if (rerank_provider is not None or rerank_override is True or settings.rerank.enabled) else None
    requested_filter = _normalize_metadata_filter(
        metadata_filter,
        vault_root=settings.sample_vault_dir,
    )
    primary_response = _search_v2_hybrid_once(
        connection,
        query,
        settings=settings,
        limit=limit,
        metadata_filter=requested_filter,
        provider_preference=provider_preference,
        provider_targets=provider_targets,
        require_vector_branch=require_vector_branch,
        hard_filters=hard_filters,
        raw_query_for_fts=raw_query_for_fts,
        rerank_config=rerank_config,
        rerank_provider=rerank_provider,
        rerank_override=rerank_override,
    )
    if primary_response.candidates or primary_response.disabled:
        return primary_response

    if allow_filter_fallback and not requested_filter.is_empty():
        fallback_response = _search_v2_hybrid_once(
            connection,
            query,
            settings=settings,
            limit=limit,
            metadata_filter=RetrievalMetadataFilter(),
            provider_preference=provider_preference,
            provider_targets=provider_targets,
            require_vector_branch=require_vector_branch,
            hard_filters=hard_filters,
            raw_query_for_fts=raw_query_for_fts,
            rerank_config=rerank_config,
            rerank_provider=rerank_provider,
            rerank_override=rerank_override,
        )
        return fallback_response.model_copy(
            update={
                "requested_filters": requested_filter,
                "effective_filters": RetrievalMetadataFilter(),
                "fallback_used": True,
                "fallback_reason": "metadata_filters_too_strict",
            }
        )

    return primary_response


def _search_v2_hybrid_once(
    connection: sqlite3.Connection,
    query: str,
    *,
    settings: Settings,
    limit: int,
    metadata_filter: RetrievalMetadataFilter,
    provider_preference: str | None,
    provider_targets: Sequence[EmbeddingProviderTarget] | None,
    require_vector_branch: bool,
    hard_filters: HardFilters | None = None,
    raw_query_for_fts: str | None = None,
    rerank_config: RerankConfig | None = None,
    rerank_provider: RerankProvider | None = None,
    rerank_override: bool | None = None,
) -> RetrievalSearchResponse:
    branch_limit = max(limit, HYBRID_BRANCH_MIN_LIMIT)
    fts_response = _search_v2_fts(
        connection,
        query,
        settings=settings,
        limit=branch_limit,
        metadata_filter=metadata_filter,
        allow_filter_fallback=False,
        hard_filters=hard_filters,
        raw_query_for_fts=raw_query_for_fts,
    )
    vector_response = _search_v2_vector(
        connection,
        query,
        settings=settings,
        limit=branch_limit,
        metadata_filter=metadata_filter,
        provider_preference=provider_preference,
        provider_targets=provider_targets,
        allow_filter_fallback=False,
        hard_filters=hard_filters,
    )
    if require_vector_branch and vector_response.disabled:
        return vector_response.model_copy(
            update={
                "requested_filters": metadata_filter,
                "effective_filters": metadata_filter,
            }
        )

    candidates, rerank_status, rerank_truncation_count = _fuse_candidates(
        query=query,
        lexical_candidates=fts_response.candidates,
        vector_candidates=vector_response.candidates,
        limit=limit,
        rerank_config=rerank_config,
        rerank_provider=rerank_provider,
        rerank_override=rerank_override,
    )
    return RetrievalSearchResponse(
        candidates=candidates,
        chunking_strategy=ChunkingStrategy.V2_SECTION_CHUNK.value,
        requested_filters=metadata_filter,
        effective_filters=metadata_filter,
        fallback_used=False,
        fallback_reason=None,
        provider_name=vector_response.provider_name,
        model_name=vector_response.model_name,
        rerank_status=rerank_status,
        rerank_truncation_count=rerank_truncation_count,
    )


def _build_v2_candidate_from_row(
    row: sqlite3.Row,
    *,
    retrieval_source: str,
    score: float,
    snippet: str,
) -> RetrievedChunkCandidate:
    return RetrievedChunkCandidate(
        retrieval_source=retrieval_source,
        chunking_strategy=ChunkingStrategy.V2_SECTION_CHUNK.value,
        chunk_id=row["chunk_id"],
        note_id=row["note_id"],
        path=row["path"],
        title=row["title"],
        heading_path=row["heading_path"],
        local_heading_path=row["local_heading_path"],
        note_type=row["note_type"],
        template_family=row["template_family"],
        daily_note_date=row["daily_note_date"],
        tags=json.loads(row["tags_json"]) if row["tags_json"] else [],
        updated_at=row["updated_at"],
        source_mtime_ns=row["source_mtime_ns"],
        start_line=row["start_line"],
        end_line=row["end_line"],
        score=score,
        snippet=snippet,
        text=row["text"],
        section_id=row["section_id"],
        section_start_line=row["section_start_line"],
        section_end_line=row["section_end_line"],
        section_text=row["section_text"],
        section_char_count=row["section_char_count"],
        section_is_oversized=bool(row["section_is_oversized"]),
        chunk_char_count=row["chunk_char_count"],
        chunk_is_oversized=bool(row["chunk_is_oversized"]),
    )


def _tag_response(
    response: RetrievalSearchResponse,
    strategy: ChunkingStrategy,
) -> RetrievalSearchResponse:
    tagged_candidates = [
        candidate.model_copy(
            update={
                "chunking_strategy": strategy.value,
                "rank": rank,
            }
        )
        for rank, candidate in enumerate(response.candidates, start=1)
    ]
    return response.model_copy(
        update={
            "candidates": tagged_candidates,
            "chunking_strategy": strategy.value,
        }
    )
