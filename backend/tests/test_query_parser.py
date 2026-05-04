"""Tests for TDD-01: contract extensions + StructuredQuery data models."""
from __future__ import annotations

import unittest
from typing import Any

from pydantic import ValidationError

from app.contracts.workflow import (
    ContextAssemblyMetadata,
    RetrievedChunkCandidate,
    RetrievalSearchResponse,
    RoutingDecisions,
)
from app.retrieval.query_parser import (
    DateFilter,
    ExpansionQuery,
    ExecutionPlan,
    FuzzyBoostDescriptor,
    FuzzySignals,
    HardFilters,
    QueryParserError,
    StructuredQuery,
    TagFilter,
)


class TestDataModelsDefaultValues(unittest.TestCase):
    """Verify all new pydantic models instantiate correctly with defaults."""

    def test_date_filter_defaults(self) -> None:
        df = DateFilter()
        self.assertIsNone(df.from_)
        self.assertIsNone(df.to)
        self.assertEqual(df.field_priority, "daily_then_updated")

    def test_date_filter_with_from_alias(self) -> None:
        df = DateFilter.model_validate({"from": "2025-01-01", "to": "2025-12-31"})
        self.assertEqual(df.from_, "2025-01-01")
        self.assertEqual(df.to, "2025-12-31")

    def test_tag_filter_defaults(self) -> None:
        with self.assertRaises(ValidationError):
            TagFilter()  # values is required

    def test_tag_filter_with_values(self) -> None:
        tf = TagFilter(values=["ai", "ml"])
        self.assertEqual(tf.values, ["ai", "ml"])
        self.assertEqual(tf.match_mode, "all")

    def test_tag_filter_match_mode_any(self) -> None:
        tf = TagFilter(values=["ai"], match_mode="any")
        self.assertEqual(tf.match_mode, "any")

    def test_hard_filters_defaults(self) -> None:
        hf = HardFilters()
        self.assertIsNone(hf.date)
        self.assertIsNone(hf.note_type)
        self.assertIsNone(hf.tags)

    def test_hard_filters_with_date(self) -> None:
        hf = HardFilters(date=DateFilter.model_validate({"from": "2025-01-01"}))
        assert hf.date is not None
        self.assertEqual(hf.date.from_, "2025-01-01")

    def test_fuzzy_signals_defaults(self) -> None:
        fs = FuzzySignals()
        self.assertIsNone(fs.date)
        self.assertIsNone(fs.note_type)
        self.assertIsNone(fs.tags)

    def test_expansion_query_requires_all_fields(self) -> None:
        with self.assertRaises(ValidationError):
            ExpansionQuery(kind="paraphrase", text="hello")  # missing confidence

    def test_expansion_query_valid(self) -> None:
        eq = ExpansionQuery(kind="paraphrase", text="hello world", confidence=0.9)
        self.assertEqual(eq.kind, "paraphrase")
        self.assertEqual(eq.text, "hello world")
        self.assertEqual(eq.confidence, 0.9)
        self.assertIsNone(eq.focus)

    def test_expansion_query_sub_question(self) -> None:
        eq = ExpansionQuery(
            kind="sub_question", text="what is AI?", focus="AI", confidence=0.85
        )
        self.assertEqual(eq.kind, "sub_question")
        self.assertEqual(eq.focus, "AI")

    def test_expansion_query_invalid_kind(self) -> None:
        with self.assertRaises(ValidationError):
            ExpansionQuery(kind="invalid", text="x", confidence=0.5)  # type: ignore[arg-type]

    def test_structured_query_defaults(self) -> None:
        sq = StructuredQuery(
            semantic_query="test query",
            query_type="single",
            hard_filters=HardFilters(),
            fuzzy_signals=FuzzySignals(),
            overall_confidence=0.95,
            parser_model="mock",
            parser_prompt_version="v1",
        )
        self.assertEqual(sq.semantic_query, "test query")
        self.assertEqual(sq.query_type, "single")
        self.assertEqual(sq.overall_confidence, 0.95)
        self.assertEqual(sq.parser_model, "mock")
        self.assertEqual(sq.parser_prompt_version, "v1")
        self.assertEqual(sq.expansion_queries, [])

    def test_structured_query_with_expansions(self) -> None:
        sq = StructuredQuery(
            semantic_query="test",
            query_type="multi_intent",
            hard_filters=HardFilters(),
            fuzzy_signals=FuzzySignals(),
            overall_confidence=0.8,
            parser_model="mock",
            parser_prompt_version="v1",
            expansion_queries=[
                ExpansionQuery(kind="paraphrase", text="alt query", confidence=0.7),
            ],
        )
        self.assertEqual(len(sq.expansion_queries), 1)
        self.assertEqual(sq.expansion_queries[0].text, "alt query")

    def test_structured_query_multi_intent_type(self) -> None:
        sq = StructuredQuery(
            semantic_query="multi",
            query_type="multi_intent",
            hard_filters=HardFilters(),
            fuzzy_signals=FuzzySignals(),
            overall_confidence=0.9,
            parser_model="mock",
            parser_prompt_version="v1",
        )
        self.assertEqual(sq.query_type, "multi_intent")

    def test_structured_query_invalid_query_type(self) -> None:
        with self.assertRaises(ValidationError):
            StructuredQuery(
                semantic_query="x",
                query_type="triple_intent",  # type: ignore[arg-type]
                hard_filters=HardFilters(),
                fuzzy_signals=FuzzySignals(),
                overall_confidence=0.9,
                parser_model="mock",
                parser_prompt_version="v1",
            )

    def test_fuzzy_boost_descriptor_defaults(self) -> None:
        fbd = FuzzyBoostDescriptor(
            dimension="date", value="2025-01-01", confidence=0.8, weight=1.0
        )
        self.assertEqual(fbd.dimension, "date")
        self.assertEqual(fbd.value, "2025-01-01")
        self.assertEqual(fbd.confidence, 0.8)
        self.assertEqual(fbd.weight, 1.0)

    def test_fuzzy_boost_descriptor_invalid_dimension(self) -> None:
        with self.assertRaises(ValidationError):
            FuzzyBoostDescriptor(
                dimension="invalid",  # type: ignore[arg-type]
                value="x",
                confidence=0.5,
                weight=0.5,
            )

    def test_execution_plan_full(self) -> None:
        plan = ExecutionPlan(
            primary_query="test",
            sub_queries=["alt1", "alt2"],
            multi_query_kind="paraphrase",
            hard_filter_clauses=HardFilters(),
            fuzzy_descriptors=[
                FuzzyBoostDescriptor(
                    dimension="date", value="today", confidence=0.9, weight=1.0
                ),
            ],
            sub_question_focuses=["focus1"],
            paraphrase_count=2,
            sub_question_count=0,
            requested_limit=10,
        )
        self.assertEqual(plan.primary_query, "test")
        self.assertEqual(len(plan.sub_queries), 2)
        self.assertEqual(plan.multi_query_kind, "paraphrase")
        self.assertEqual(len(plan.fuzzy_descriptors), 1)
        self.assertEqual(plan.paraphrase_count, 2)
        self.assertEqual(plan.sub_question_count, 0)
        self.assertEqual(plan.requested_limit, 10)

    def test_execution_plan_multi_query_kind_none(self) -> None:
        plan = ExecutionPlan(
            primary_query="test",
            sub_queries=[],
            multi_query_kind="none",
            hard_filter_clauses=HardFilters(),
            fuzzy_descriptors=[],
            sub_question_focuses=[],
            paraphrase_count=0,
            sub_question_count=0,
            requested_limit=5,
        )
        self.assertEqual(plan.multi_query_kind, "none")

    def test_execution_plan_both_kind(self) -> None:
        plan = ExecutionPlan(
            primary_query="t",
            sub_queries=[],
            multi_query_kind="both",
            hard_filter_clauses=HardFilters(),
            fuzzy_descriptors=[],
            sub_question_focuses=[],
            paraphrase_count=0,
            sub_question_count=0,
            requested_limit=5,
        )
        self.assertEqual(plan.multi_query_kind, "both")

    def test_query_parser_error_is_exception(self) -> None:
        self.assertTrue(issubclass(QueryParserError, Exception))

    def test_query_parser_error_with_message(self) -> None:
        err = QueryParserError("something went wrong")
        self.assertEqual(str(err), "something went wrong")


class TestRetrievalSearchResponseBackwardCompat(unittest.TestCase):
    """Verify old JSON (without new fields) deserializes correctly."""

    def setUp(self) -> None:
        self.old_json = {
            "candidates": [],
            "chunking_strategy": "v1_heading",
            "requested_filters": {"path_prefixes": [], "note_types": []},
            "effective_filters": {"path_prefixes": [], "note_types": []},
            "fallback_used": False,
            "fallback_reason": None,
            "disabled": False,
            "disabled_reason": None,
            "provider_name": None,
            "model_name": None,
        }

    def test_old_json_deserializes_with_defaults(self) -> None:
        resp = RetrievalSearchResponse.model_validate(self.old_json)
        self.assertEqual(len(resp.candidates), 0)
        self.assertEqual(resp.chunking_strategy, "v1_heading")
        self.assertFalse(resp.fallback_used)
        # New fields should have defaults
        self.assertIsNone(resp.structured_query)
        self.assertIsNone(resp.routing_decisions)
        self.assertEqual(resp.query_parser_status, "disabled")
        self.assertIsNone(resp.query_parser_latency_ms)

    def test_old_json_with_candidates(self) -> None:
        old_json = dict(self.old_json)
        old_json["candidates"] = [
            {
                "retrieval_source": "sqlite_fts",
                "chunking_strategy": "v1_heading",
                "chunk_id": "chunk-001",
                "note_id": "note-001",
                "path": "Notes/test.md",
                "title": "Test",
                "heading_path": None,
                "local_heading_path": None,
                "note_type": "note",
                "template_family": "default",
                "daily_note_date": None,
                "source_mtime_ns": 1000,
                "start_line": 1,
                "end_line": 10,
                "score": 0.95,
                "rank": 1,
                "snippet": "test snippet",
                "text": "test text",
                "section_id": None,
                "section_start_line": None,
                "section_end_line": None,
                "section_text": None,
                "section_char_count": None,
                "section_is_oversized": None,
                "chunk_char_count": None,
                "chunk_is_oversized": None,
            }
        ]
        resp = RetrievalSearchResponse.model_validate(old_json)
        self.assertEqual(len(resp.candidates), 1)
        candidate = resp.candidates[0]
        self.assertEqual(candidate.chunk_id, "chunk-001")
        # New candidate fields should have defaults
        self.assertIsNone(candidate.pre_boost_score)
        self.assertIsNone(candidate.boost_factor)
        self.assertEqual(candidate.matched_signals, [])

    def test_new_json_with_structured_query(self) -> None:
        json_data = dict(self.old_json)
        json_data["structured_query"] = {
            "semantic_query": "test query",
            "query_type": "single",
            "hard_filters": {"date": None, "note_type": None, "tags": None},
            "fuzzy_signals": {"date": None, "note_type": None, "tags": None},
            "expansion_queries": [],
            "overall_confidence": 0.95,
            "parser_model": "mock",
            "parser_prompt_version": "v1",
        }
        json_data["routing_decisions"] = {
            "applied_hard_filter_dimensions": ["date"],
            "applied_fuzzy_boost_dimensions": [],
            "multi_query_kind": "none",
            "sub_query_count": 0,
        }
        json_data["query_parser_status"] = "ok"
        json_data["query_parser_latency_ms"] = 150.5
        resp = RetrievalSearchResponse.model_validate(json_data)
        # structured_query is typed Any: stored as raw dict at this layer
        assert isinstance(resp.structured_query, dict)
        self.assertEqual(resp.structured_query["semantic_query"], "test query")
        assert resp.routing_decisions is not None
        self.assertEqual(resp.routing_decisions.applied_hard_filter_dimensions, ["date"])
        self.assertEqual(resp.query_parser_status, "ok")
        self.assertEqual(resp.query_parser_latency_ms, 150.5)

    def test_query_parser_status_failed(self) -> None:
        json_data = dict(self.old_json)
        json_data["query_parser_status"] = "failed"
        resp = RetrievalSearchResponse.model_validate(json_data)
        self.assertEqual(resp.query_parser_status, "failed")

    def test_query_parser_status_invalid(self) -> None:
        json_data = dict(self.old_json)
        json_data["query_parser_status"] = "unknown"
        with self.assertRaises(ValidationError):
            RetrievalSearchResponse.model_validate(json_data)


class TestRetrievedChunkCandidateDefaults(unittest.TestCase):
    """New fields on RetrievedChunkCandidate should have sensible defaults."""

    def test_candidate_default_new_fields(self) -> None:
        c = RetrievedChunkCandidate(
            chunk_id="c1",
            note_id="n1",
            path="Notes/test.md",
            title="Test",
            note_type="note",
            template_family="default",
            source_mtime_ns=1000,
            start_line=1,
            end_line=10,
            score=0.5,
            snippet="snip",
            text="full text",
        )
        self.assertIsNone(c.pre_boost_score)
        self.assertIsNone(c.boost_factor)
        self.assertEqual(c.matched_signals, [])

    def test_candidate_new_fields_explicit(self) -> None:
        c = RetrievedChunkCandidate(
            chunk_id="c1",
            note_id="n1",
            path="Notes/test.md",
            title="Test",
            note_type="note",
            template_family="default",
            source_mtime_ns=1000,
            start_line=1,
            end_line=10,
            score=0.5,
            snippet="snip",
            text="full text",
            pre_boost_score=0.3,
            boost_factor=2.0,
            matched_signals=["date_signal"],
        )
        self.assertEqual(c.pre_boost_score, 0.3)
        self.assertEqual(c.boost_factor, 2.0)
        self.assertEqual(c.matched_signals, ["date_signal"])

    def test_candidate_old_json_still_works(self) -> None:
        old_json = {
            "retrieval_source": "sqlite_fts",
            "chunking_strategy": "v1_heading",
            "chunk_id": "c1",
            "note_id": "n1",
            "path": "Notes/test.md",
            "title": "Test",
            "heading_path": None,
            "local_heading_path": None,
            "note_type": "note",
            "template_family": "default",
            "daily_note_date": None,
            "source_mtime_ns": 1000,
            "start_line": 1,
            "end_line": 10,
            "score": 0.5,
            "rank": None,
            "snippet": "snip",
            "text": "text",
            "section_id": None,
            "section_start_line": None,
            "section_end_line": None,
            "section_text": None,
            "section_char_count": None,
            "section_is_oversized": None,
            "chunk_char_count": None,
            "chunk_is_oversized": None,
        }
        c = RetrievedChunkCandidate.model_validate(old_json)
        self.assertEqual(c.chunk_id, "c1")
        self.assertIsNone(c.pre_boost_score)
        self.assertIsNone(c.boost_factor)
        self.assertEqual(c.matched_signals, [])


class TestRoutingDecisions(unittest.TestCase):
    """Verify RoutingDecisions data model."""

    def test_routing_decisions_required_fields(self) -> None:
        rd = RoutingDecisions(
            applied_hard_filter_dimensions=["date"],
            applied_fuzzy_boost_dimensions=[],
            multi_query_kind="none",
            sub_query_count=0,
        )
        self.assertEqual(rd.applied_hard_filter_dimensions, ["date"])
        self.assertEqual(rd.applied_fuzzy_boost_dimensions, [])
        self.assertEqual(rd.multi_query_kind, "none")
        self.assertEqual(rd.sub_query_count, 0)

    def test_routing_decisions_invalid_multi_query_kind(self) -> None:
        with self.assertRaises(ValidationError):
            RoutingDecisions(
                applied_hard_filter_dimensions=[],
                applied_fuzzy_boost_dimensions=[],
                multi_query_kind="invalid",  # type: ignore[arg-type]
                sub_query_count=0,
            )


class TestContextAssemblyMetadataDefaults(unittest.TestCase):
    """New fields on ContextAssemblyMetadata should have sensible defaults."""

    def test_default_new_fields(self) -> None:
        meta = ContextAssemblyMetadata()
        self.assertEqual(meta.query_parser_status, "disabled")
        self.assertEqual(meta.multi_query_kind, "none")
        # Existing fields should still work
        self.assertEqual(meta.chunking_strategy, "v1_heading")
        self.assertEqual(meta.initial_candidate_count, 0)

    def test_old_json_still_works(self) -> None:
        old_json = {
            "chunking_strategy": "v1_heading",
            "initial_candidate_count": 5,
            "relevance_filtered_count": 2,
            "diversity_filtered_count": 1,
            "budget_filtered_count": 0,
            "suspicious_filtered_count": 0,
            "final_evidence_count": 2,
            "relevance_threshold": 0.5,
            "per_source_limit": 3,
            "full_text_char_budget": 5000,
            "summary_char_budget": 1000,
            "section_expand_rank_limit": 5,
            "section_expand_score_ratio": 0.7,
            "section_text_char_budget": 2000,
            "expansion_trace": [],
        }
        meta = ContextAssemblyMetadata.model_validate(old_json)
        self.assertEqual(meta.initial_candidate_count, 5)
        self.assertEqual(meta.query_parser_status, "disabled")
        self.assertEqual(meta.multi_query_kind, "none")

    def test_explicit_values(self) -> None:
        meta = ContextAssemblyMetadata(
            query_parser_status="ok",
            multi_query_kind="paraphrase",
        )
        self.assertEqual(meta.query_parser_status, "ok")
        self.assertEqual(meta.multi_query_kind, "paraphrase")


class TestQueryParserConfigImport(unittest.TestCase):
    """Verify QueryParserConfig is importable and structurally sound."""

    def test_config_dataclass_importable(self) -> None:
        """QueryParserConfig can be imported from ``app.config``."""
        from app.config import QueryParserConfig

        self.assertTrue(hasattr(QueryParserConfig, "enabled"))
        self.assertTrue(hasattr(QueryParserConfig, "base_url"))
        self.assertTrue(hasattr(QueryParserConfig, "api_key"))
        self.assertTrue(hasattr(QueryParserConfig, "model"))
        self.assertTrue(hasattr(QueryParserConfig, "temperature"))
        self.assertTrue(hasattr(QueryParserConfig, "timeout_seconds"))

    def test_config_dataclass_instantiate_disabled(self) -> None:
        """Instantiate QueryParserConfig with enabled=False (no validation)."""
        from app.config import QueryParserConfig

        config = QueryParserConfig(enabled=False)
        self.assertFalse(config.enabled)
