"""LLM Query Parser — data models for structured query extraction.

This module defines the data models used by the query parser pipeline.
Implementation of the parser, router, and compiler components will be added
in subsequent TDD tasks.
"""
from __future__ import annotations

from typing import Literal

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
