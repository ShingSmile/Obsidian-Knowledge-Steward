"""LLM Query Parser — data models, cache, and orchestration.

This module defines the data models used by the query parser pipeline,
an in-memory LRU+TTL cache wrapper, and the ``QueryParser`` class that
orchestrates prompt loading, provider calling, schema validation, and caching.
"""
from __future__ import annotations

from pathlib import Path
from typing import Literal

from cachetools import TTLCache
from pydantic import BaseModel, Field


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
    sub_queries: list[str]
    multi_query_kind: Literal["none", "paraphrase", "sub_question", "both"]
    hard_filter_clauses: HardFilters
    fuzzy_descriptors: list[FuzzyBoostDescriptor]
    sub_question_focuses: list[str]
    paraphrase_count: int
    sub_question_count: int
    requested_limit: int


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
