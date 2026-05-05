"""LLM Query Parser — data models, cache, and orchestration.

This module defines the data models used by the query parser pipeline,
an in-memory LRU+TTL cache wrapper, and the ``QueryParser`` class that
orchestrates prompt loading, provider calling, schema validation, and caching.
"""
from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Literal

from cachetools import TTLCache
from pydantic import BaseModel, Field

if TYPE_CHECKING:
    from app.contracts.workflow import RetrievedChunkCandidate


class QueryParserError(Exception):
    """Raised when query parsing fails (e.g. malformed LLM output)."""


class DateFilter(BaseModel):
    """Calendar-date range filter, typically applied to daily notes."""

    from_: str | None = Field(default=None, alias="from")
    to: str | None = None
    field_priority: Literal["daily_then_updated"] = "daily_then_updated"


class TagFilter(BaseModel):
    """Filter by note-level tags with match mode (all / any)."""

    values: list[str]
    match_mode: Literal["all", "any"] = "all"


class HardFilters(BaseModel):
    """Strict (deterministic) filters applied at the SQL level."""

    date: DateFilter | None = None
    note_type: list[Literal["daily_note", "summary_note", "generic_note"]] | None = None
    tags: TagFilter | None = None


class FuzzySignals(BaseModel):
    """Soft signals that influence ranking but do not exclude results."""

    date: tuple[DateFilter, float] | None = None
    note_type: tuple[list[str], float] | None = None
    tags: tuple[TagFilter, float] | None = None


class ExpansionQuery(BaseModel):
    """A single expanded query derived from the original user query."""

    kind: Literal["paraphrase", "sub_question"]
    text: str
    focus: str | None = None
    confidence: float


class StructuredQuery(BaseModel):
    """Fully parsed representation of the user's natural-language query."""

    semantic_query: str
    query_type: Literal["single", "multi_intent"]
    hard_filters: HardFilters
    fuzzy_signals: FuzzySignals
    expansion_queries: list[ExpansionQuery] = Field(default_factory=list)
    overall_confidence: float
    parser_model: str
    parser_prompt_version: str


class FuzzyBoostDescriptor(BaseModel):
    """Describes one fuzzy-boost dimension for the execution plan."""

    dimension: Literal["date", "note_type", "tags"]
    value: object
    confidence: float
    weight: float


class ExecutionPlan(BaseModel):
    """The concrete retrieval execution plan derived from a StructuredQuery."""

    primary_query: str
    raw_primary_query: str
    sub_queries: list[str]
    multi_query_kind: Literal["none", "paraphrase", "sub_question", "both"]
    hard_filter_clauses: HardFilters
    fuzzy_descriptors: list[FuzzyBoostDescriptor]
    sub_question_focuses: list[str]
    paraphrase_count: int
    sub_question_count: int
    requested_limit: int


def _normalize_llm_output(
    raw: dict[str, object],
    parser_model: str,
    parser_prompt_version: str,
) -> dict[str, object]:
    """Transform LLM output format into ``StructuredQuery``-compatible dict.

    The LLM prompt produces a ``fields``-centric schema (spec §4.6)::

        {"fields": {"date": {"value": ..., "confidence": ...}, ...}}

    while ``StructuredQuery`` expects ``fuzzy_signals`` with ``(value, confidence)``
    tuples and a separate ``hard_filters`` (always empty from the LLM side).  This
    function maps the LLM output so that ``StructuredQuery.model_validate`` succeeds.
    """
    fields = raw.get("fields")
    if not isinstance(fields, dict):
        raw.setdefault("parser_model", parser_model)
        raw.setdefault("parser_prompt_version", parser_prompt_version)
        return raw

    def _field_tuple(field_val: object) -> list[object] | None:
        """Return ``[value, confidence]`` for a single ``FuzzySignals`` field."""
        if not isinstance(field_val, dict):
            return None
        confidence = field_val.get("confidence")
        if not isinstance(confidence, (int, float)):
            return None
        inner = field_val.get("value")
        if inner is None:
            return None
        return [inner, float(confidence)]

    def _tags_tuple(field_val: object) -> list[object] | None:
        """Return ``[TagFilter_dict, confidence]``, preserving match_mode."""
        if not isinstance(field_val, dict):
            return None
        confidence = field_val.get("confidence")
        if not isinstance(confidence, (int, float)):
            return None
        values = field_val.get("value")
        if not values:
            return None
        return [
            {"values": values, "match_mode": field_val.get("match_mode", "all")},
            float(confidence),
        ]

    fuzzy_signals: dict[str, object | None] = {
        "date": _field_tuple(fields.get("date")),
        "note_type": _field_tuple(fields.get("note_type")),
        "tags": _tags_tuple(fields.get("tags")),
    }

    hard_filters: dict[str, object] = {}

    return {
        "semantic_query": raw.get("semantic_query", ""),
        "query_type": raw.get("query_type", "single"),
        "hard_filters": hard_filters,
        "fuzzy_signals": fuzzy_signals,
        "expansion_queries": raw.get("expansion_queries", []),
        "overall_confidence": raw.get("overall_confidence", 0.5),
        "parser_model": parser_model,
        "parser_prompt_version": parser_prompt_version,
    }


class _QueryParserCache:
    """In-memory LRU + TTL cache for parsed queries.

    Wraps ``cachetools.TTLCache``.  Cache keys are ``(model, prompt_version, query)``
    tuples so that different models or prompt versions never collide.
    """

    def __init__(self, maxsize: int = 256, ttl: int = 3600) -> None:
        self._cache: TTLCache[tuple[str, str, str], "StructuredQuery"] = TTLCache(
            maxsize=maxsize, ttl=ttl
        )

    def _make_key(self, model: str, prompt_version: str, query: str) -> tuple[str, str, str]:
        return (model, prompt_version, query)

    def get(
        self, model: str, prompt_version: str, query: str
    ) -> StructuredQuery | None:
        return self._cache.get(self._make_key(model, prompt_version, query))

    def set(
        self,
        model: str,
        prompt_version: str,
        query: str,
        value: StructuredQuery,
    ) -> None:
        self._cache[self._make_key(model, prompt_version, query)] = value


class QueryParser:
    """Orchestrates prompt loading, LLM provider calling, schema validation, and caching.

    Parameters
    ----------
    provider:
        The LLM provider instance (must implement ``QueryParserProvider``).
    prompt:
        The system-prompt template loaded from disk.
    prompt_version:
        Version identifier (e.g. ``"2026-05-03-v1"``), used in cache keys.
    model:
        Model identifier (e.g. ``"gpt-4o-mini"``), used in cache keys.
    cache:
        Optional ``_QueryParserCache`` instance.  When *None*, caching is
        disabled.
    """

    def __init__(
        self,
        provider: "OpenAICompatibleQueryParserProvider",
        prompt: str,
        prompt_version: str,
        model: str,
        cache: _QueryParserCache | None = None,
        timeout: float = 5.0,
    ) -> None:
        self._provider = provider
        self._prompt = prompt
        self._prompt_version = prompt_version
        self._model = model
        self._cache = cache
        self._timeout = timeout

    @classmethod
    def from_settings(cls, settings) -> QueryParser:
        """Factory: build a ``QueryParser`` from a ``Settings`` object.

        Loads the prompt template from ``query_parser_prompts/{prompt_version}.md``,
        creates the provider and cache, and returns a ready-to-use parser.

        Raises
        ------
        QueryParserError
            If the prompt file does not exist.
        """
        cfg = settings.query_parser

        prompt_path = (
            Path(__file__).parent / "query_parser_prompts" / f"{cfg.prompt_version}.md"
        )
        if not prompt_path.exists():
            raise QueryParserError(f"prompt file not found: {prompt_path}")

        prompt = prompt_path.read_text(encoding="utf-8")

        # Lazy import to avoid circular dependency:
        # query_parser -> query_parser_provider -> query_parser (for QueryParserError)
        from app.retrieval.query_parser_provider import (  # noqa: PLC0415
            OpenAICompatibleQueryParserProvider,
        )

        provider = OpenAICompatibleQueryParserProvider(
            base_url=cfg.base_url,
            api_key=cfg.api_key,
            model=cfg.model,
            temperature=cfg.temperature,
            timeout=cfg.timeout_seconds,
        )
        cache = _QueryParserCache(maxsize=cfg.cache_capacity, ttl=cfg.cache_ttl_seconds)
        return cls(provider, prompt, cfg.prompt_version, cfg.model, cache, timeout=cfg.timeout_seconds)

    def parse(self, query: str) -> StructuredQuery:
        """Parse a natural-language *query* into a ``StructuredQuery``.

        1. Empty / whitespace-only query → raises ``QueryParserError``.
        2. Checks cache → hit returns cached result (no provider call).
        3. Calls ``provider.parse(prompt, query, timeout=...)``.
        4. Validates the response against ``StructuredQuery``.
        5. Writes result to cache on miss.

        Raises
        ------
        QueryParserError
            If the query is empty, the provider fails, schema validation fails,
            the parsed ``semantic_query`` is empty, or ``overall_confidence`` is
            out of the ``[0, 1]`` range.
        """
        if not query or not query.strip():
            raise QueryParserError("empty query")

        if self._cache is not None:
            cached = self._cache.get(self._model, self._prompt_version, query)
            if cached is not None:
                return cached

        try:
            raw = self._provider.parse(self._prompt, query, timeout=self._timeout)
        except QueryParserError:
            raise
        except Exception as e:
            raise QueryParserError(str(e)) from e

        # Transform LLM output format (fields.*) into StructuredQuery format
        # LLM outputs: fields: {date: {value, confidence}, note_type: ..., tags: ...}
        # StructuredQuery expects: fuzzy_signals: {date: (value, confidence), ...}
        raw = _normalize_llm_output(raw, self._model, self._prompt_version)

        try:
            result = StructuredQuery.model_validate(raw)
        except Exception as e:
            raise QueryParserError(f"schema validation failed: {e}") from e

        if not result.semantic_query or not result.semantic_query.strip():
            raise QueryParserError("parsed semantic_query is empty")

        overall = result.overall_confidence
        if overall < 0.0 or overall > 1.0:
            raise QueryParserError("overall_confidence out of range [0, 1]")

        if self._cache is not None:
            self._cache.set(self._model, self._prompt_version, query, result)

        return result


def _compile_hard_filter_clauses(filters: HardFilters | None) -> tuple[str, list]:
    """Compile HardFilters into a SQL WHERE fragment with parameterized values.

    Returns ("", []) when filters is None or all fields are None/empty.
    The fragment starts with " AND " prefix for safe concatenation.
    """
    if filters is None:
        return "", []

    clauses: list[str] = []
    params: list = []

    date_field = "COALESCE(note.daily_note_date, substr(note.updated_at, 1, 10))"

    # -- Date filter ------------------------------------------------------------
    if filters.date is not None:
        if filters.date.from_ is not None:
            clauses.append(f"{date_field} >= ?")
            params.append(filters.date.from_)
        if filters.date.to is not None:
            clauses.append(f"{date_field} <= ?")
            params.append(filters.date.to)

    # -- Note type filter -------------------------------------------------------
    if filters.note_type is not None and len(filters.note_type) > 0:
        placeholders = ", ".join("?" for _ in filters.note_type)
        clauses.append(f"note.note_type IN ({placeholders})")
        params.extend(filters.note_type)

    # -- Tags filter ------------------------------------------------------------
    if filters.tags is not None and len(filters.tags.values) > 0:
        if filters.tags.match_mode == "all":
            for tag in filters.tags.values:
                clauses.append(
                    "EXISTS (SELECT 1 FROM json_each(note.tags_json) WHERE value = ?)"
                )
                params.append(tag)
        else:  # match_mode == "any"
            placeholders = ", ".join("?" for _ in filters.tags.values)
            clauses.append(
                f"EXISTS (SELECT 1 FROM json_each(note.tags_json) WHERE value IN ({placeholders}))"
            )
            params.extend(filters.tags.values)

    if not clauses:
        return "", []

    sql_fragment = " AND ".join(clauses)
    return f" AND {sql_fragment}", params


class QueryRouter:
    """Routes a ``StructuredQuery`` into an ``ExecutionPlan`` based on confidence thresholds.

    Spec §5 routing:
    1. For each dimension {date, note_type, tags}: if the fuzzy signal's confidence
       meets the ``hard_filter_threshold`` and overall confidence is adequate, it
       is promoted to a hard filter; otherwise it stays as a fuzzy descriptor.
    2. When ``overall_confidence < multi_query_threshold`` all hard filters are
       discarded (force-fuzzy) and multi-query expansion (paraphrase) is triggered.
    3. When ``query_type == \"multi_intent\"`` sub-question expansion is triggered.
    4. ``multi_query_kind`` reflects which triggers fired, regardless of whether
       matching expansion texts were found.
    """

    @staticmethod
    def route(
        structured: StructuredQuery,
        config: "QueryParserConfig",
        request_limit: int,
        raw_query: str,
    ) -> ExecutionPlan:
        """Build an ``ExecutionPlan`` from a parsed ``StructuredQuery``.

        Parameters
        ----------
        structured:
            The parsed query output from ``QueryParser.parse``.
        config:
            Thresholds, limits, and boost weights from settings.
        request_limit:
            Maximum number of results the caller wants.
        raw_query:
            The user's original raw query string (before parser cleaning).
            Used to populate ``ExecutionPlan.raw_primary_query`` for FTS hint
            extraction.

        Returns
        -------
        ExecutionPlan
            A deterministic plan containing hard filters, fuzzy descriptors,
            multi-query expansions, and sub-question focuses.
        """
        # -- 1. Per-dimension routing ------------------------------------------
        overall_low = structured.overall_confidence < config.multi_query_threshold

        hard_filter_date = None
        hard_filter_note_type = None
        hard_filter_tags = None
        fuzzy_descriptors: list[FuzzyBoostDescriptor] = []

        dimensions: list[tuple[str, float]] = [
            ("date", config.boost_weight_date),
            ("note_type", config.boost_weight_note_type),
            ("tags", config.boost_weight_tags),
        ]

        for dim_name, weight in dimensions:
            fuzzy_signal = getattr(structured.fuzzy_signals, dim_name)
            if fuzzy_signal is None:
                continue  # No signal for this dimension at all

            value, confidence = fuzzy_signal

            if overall_low:
                # Low overall confidence: discard ALL hard filters AND fuzzy descriptors
                # (low overall means nothing is trustworthy)
                pass
            elif confidence >= config.hard_filter_threshold:
                # High enough per-dimension confidence: promote to hard filter
                if dim_name == "date":
                    hard_filter_date = value
                elif dim_name == "note_type":
                    hard_filter_note_type = value
                elif dim_name == "tags":
                    hard_filter_tags = value
            else:
                # Per-dimension confidence too low: keep as fuzzy descriptor
                fuzzy_descriptors.append(
                    FuzzyBoostDescriptor(
                        dimension=dim_name,  # type: ignore[arg-type]
                        value=value,
                        confidence=confidence,
                        weight=weight,
                    )
                )

        # -- 2. Multi-query routing --------------------------------------------
        has_paraphrase_trigger = (
            overall_low
            or any(eq.kind == "paraphrase" for eq in structured.expansion_queries)
        )
        has_sub_question_trigger = structured.query_type == "multi_intent"

        # multi_query_kind is driven solely by trigger conditions (spec §5.2)
        if has_paraphrase_trigger and has_sub_question_trigger:
            multi_query_kind: Literal["none", "paraphrase", "sub_question", "both"] = "both"  # type: ignore[redundant-cast]
        elif has_paraphrase_trigger:
            multi_query_kind = "paraphrase"
        elif has_sub_question_trigger:
            multi_query_kind = "sub_question"
        else:
            multi_query_kind = "none"

        # Collect expansion texts based on triggers and limits
        paraphrase_texts: list[str] = []
        sub_question_texts: list[str] = []
        sub_question_focuses: list[str] = []

        for eq in structured.expansion_queries:
            if (
                eq.kind == "paraphrase"
                and has_paraphrase_trigger
                and len(paraphrase_texts) < config.paraphrase_n
            ):
                paraphrase_texts.append(eq.text)
            elif (
                eq.kind == "sub_question"
                and has_sub_question_trigger
                and len(sub_question_texts) < config.sub_question_max_n
            ):
                sub_question_texts.append(eq.text)
                if eq.focus is not None:
                    sub_question_focuses.append(eq.focus)

        sub_queries = paraphrase_texts + sub_question_texts

        # -- 3. Build ExecutionPlan --------------------------------------------
        return ExecutionPlan(
            primary_query=structured.semantic_query,
            raw_primary_query=raw_query,
            sub_queries=sub_queries,
            multi_query_kind=multi_query_kind,
            hard_filter_clauses=HardFilters(
                date=hard_filter_date,
                note_type=hard_filter_note_type,
                tags=hard_filter_tags,
            ),
            fuzzy_descriptors=fuzzy_descriptors,
            sub_question_focuses=sub_question_focuses,
            paraphrase_count=len(paraphrase_texts),
            sub_question_count=len(sub_question_texts),
            requested_limit=request_limit,
        )


def apply_fuzzy_boost(
    candidates: list[RetrievedChunkCandidate],
    descriptors: list[FuzzyBoostDescriptor],
) -> list[RetrievedChunkCandidate]:
    """Apply multiplicative fuzzy boost to candidates based on fuzzy descriptors.

    Formula: ``final_score = rrf_score * Π_d (1 + weight_d * confidence_d * match_strength_d)``
    where ``d`` iterates over *descriptors*.

    For each candidate:
    - ``pre_boost_score`` is set to the original ``score``.
    - ``boost_factor`` is set to the total multiplier.
    - ``matched_signals`` is appended with each matching dimension name.

    Empty *descriptors* returns *candidates* unchanged.
    Empty *candidates* returns an empty list.
    The result is sorted by new ``score`` descending.
    """
    if not descriptors:
        return candidates

    boosted: list[RetrievedChunkCandidate] = []

    for candidate in candidates:
        original_score = candidate.score
        total_boost = 1.0
        hit_dimensions: list[str] = []

        for desc in descriptors:
            match_strength = _compute_match_strength(candidate, desc)
            boost = 1.0 + desc.weight * desc.confidence * match_strength
            total_boost *= boost

            if match_strength > 0:
                hit_dimensions.append(desc.dimension)

        boosted.append(
            candidate.model_copy(
                update={
                    "pre_boost_score": original_score,
                    "boost_factor": total_boost,
                    "matched_signals": candidate.matched_signals + hit_dimensions,
                    "score": original_score * total_boost,
                }
            )
        )

    boosted.sort(key=lambda c: c.score, reverse=True)
    return boosted


def _compute_match_strength(
    candidate: RetrievedChunkCandidate,
    descriptor: FuzzyBoostDescriptor,
) -> float:
    """Compute match strength for a single descriptor against a candidate.

    Returns 0.0 for missing / non-matching fields and 1.0 (or a
    proportion in *[0, 1]* for the *tags* dimension) otherwise.
    """
    dim = descriptor.dimension

    if dim == "note_type":
        values = descriptor.value
        if not isinstance(values, list):
            return 0.0
        if not candidate.note_type:
            return 0.0
        return 1.0 if candidate.note_type in values else 0.0

    if dim == "tags":
        tag_filter = descriptor.value
        if not isinstance(tag_filter, TagFilter):
            return 0.0
        if not candidate.tags or not tag_filter.values:
            return 0.0
        intersection = len(set(candidate.tags) & set(tag_filter.values))
        return intersection / len(tag_filter.values)

    if dim == "date":
        date_filter = descriptor.value
        if not isinstance(date_filter, DateFilter):
            return 0.0
        candidate_date = candidate.daily_note_date or candidate.updated_at
        if candidate_date is None:
            return 0.0
        if date_filter.from_ is None and date_filter.to is None:
            return 0.0
        if date_filter.from_ is not None and candidate_date < date_filter.from_:
            return 0.0
        if date_filter.to is not None and candidate_date > date_filter.to:
            return 0.0
        return 1.0

    return 0.0


def fuse_multi_query(
    per_query_candidates: list[list[RetrievedChunkCandidate]],
    plan: ExecutionPlan,
) -> list[RetrievedChunkCandidate]:
    """Fuse multi-query retrieval results based on the execution plan.

    Behavior depends on ``plan.multi_query_kind``:

    * ``"none"`` --- return ``per_query_candidates[0]`` unchanged.
    * ``"paraphrase"`` --- cross-query RRF merge, dedup, top-k.
    * ``"sub_question"`` --- per-sub_question quota + global RRF fill.
    * ``"both"`` --- two-stage: paraphrase RRF first, then sub_question quota.
    """
    if not per_query_candidates:
        return []

    kind = plan.multi_query_kind
    limit = plan.requested_limit

    if kind == "none":
        return per_query_candidates[0]

    if kind == "paraphrase":
        merged = _rrf_merge(per_query_candidates)
        return merged[:limit]

    if kind == "sub_question":
        return _sub_question_fuse(per_query_candidates, plan, limit)

    if kind == "both":
        # Step 1: RRF merge primary + paraphrase queries -> enhanced_primary
        pc = plan.paraphrase_count

        merge_inputs = [per_query_candidates[0]]
        if pc > 0:
            merge_inputs.extend(per_query_candidates[1 : 1 + pc])
        enhanced_primary = _rrf_merge(merge_inputs)

        # Step 2: [enhanced_primary] + sub_question results -> sub_question quota
        if pc > 0:
            sub_q_results = list(per_query_candidates[1 + pc :])
        else:
            sub_q_results = list(per_query_candidates[1:])

        combined: list[list[RetrievedChunkCandidate]] = [enhanced_primary] + sub_q_results
        return _sub_question_fuse(combined, plan, limit)

    return per_query_candidates[0]


def _rrf_merge(
    query_results: list[list[RetrievedChunkCandidate]],
    k: int = 60,
) -> list[RetrievedChunkCandidate]:
    """Reciprocal Rank Fusion merge across multiple query result lists.

    Each candidate gets an RRF score = ``sum(1 / (k + rank))`` where *rank* is
    its 1-based position within its query result list.  Candidates are deduped
    by ``(path, chunk_id)``, keeping the one with the highest original score.
    The result is sorted by RRF score descending.
    """
    if not query_results:
        return []

    rrf_scores: dict[tuple[str, str], float] = {}
    candidate_map: dict[tuple[str, str], RetrievedChunkCandidate] = {}

    for candidates in query_results:
        for rank, candidate in enumerate(candidates, start=1):
            key = (candidate.path, candidate.chunk_id)
            rrf_scores[key] = rrf_scores.get(key, 0.0) + 1.0 / (k + rank)
            if key not in candidate_map or candidate.score > candidate_map[key].score:
                candidate_map[key] = candidate

    # Sort by RRF score descending (stable sort preserves insertion order for ties)
    sorted_keys = sorted(rrf_scores, key=lambda key: rrf_scores[key], reverse=True)

    result: list[RetrievedChunkCandidate] = []
    for key in sorted_keys:
        c = candidate_map[key]
        c.score = rrf_scores[key]
        result.append(c)

    return result


def _dedup_candidates(
    candidates: list[RetrievedChunkCandidate],
) -> list[RetrievedChunkCandidate]:
    """Dedup by ``(path, chunk_id)``, keeping the one with highest score.

    Preserves the order of first occurrence per key.
    """
    best: dict[tuple[str, str], RetrievedChunkCandidate] = {}
    for c in candidates:
        key = (c.path, c.chunk_id)
        if key not in best or c.score > best[key].score:
            best[key] = c

    seen: set[tuple[str, str]] = set()
    result: list[RetrievedChunkCandidate] = []
    for c in candidates:
        key = (c.path, c.chunk_id)
        if key not in seen:
            seen.add(key)
            result.append(best[key])

    return result


def _sub_question_fuse(
    per_query_candidates: list[list[RetrievedChunkCandidate]],
    plan: ExecutionPlan,
    limit: int,
) -> list[RetrievedChunkCandidate]:
    """Sub-question quota fusion algorithm.

    ``per_query_candidates[0]`` is the primary (or enhanced_primary) result.
    ``per_query_candidates[1:]`` are sub-question results.
    """
    sub_q_count = plan.sub_question_count

    if sub_q_count == 0:
        merged = _rrf_merge(per_query_candidates)
        return merged[:limit]

    sub_q_results = per_query_candidates[1:]
    quota_per_sub = limit // sub_q_count

    # Step 1: Collect top N from each sub_question
    quota_candidates: list[RetrievedChunkCandidate] = []
    for sq_result in sub_q_results[:sub_q_count]:
        quota_candidates.extend(sq_result[:quota_per_sub])

    quota_candidates = _dedup_candidates(quota_candidates)

    remaining = limit - len(quota_candidates)
    if remaining <= 0:
        return quota_candidates[:limit]

    # Step 2: Fill remaining with global RRF, excluding already-selected
    selected_keys = set((c.path, c.chunk_id) for c in quota_candidates)
    rrf_all = _rrf_merge(per_query_candidates)
    rrf_fill = [c for c in rrf_all if (c.path, c.chunk_id) not in selected_keys]

    return quota_candidates + rrf_fill[:remaining]
