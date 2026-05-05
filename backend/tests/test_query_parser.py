"""Tests for TDD-01: contract extensions + StructuredQuery data models."""
from __future__ import annotations

import hashlib
import unittest
from pathlib import Path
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
    ExecutionPlan,
    ExpansionQuery,
    FuzzyBoostDescriptor,
    FuzzySignals,
    HardFilters,
    QueryParser,
    QueryParserError,
    QueryRouter,
    StructuredQuery,
    TagFilter,
    _compile_hard_filter_clauses,
    _dedup_candidates,
    _normalize_llm_output,
    _QueryParserCache,
    _rrf_merge,
    apply_fuzzy_boost,
    fuse_multi_query,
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
            raw_primary_query="test",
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
            raw_primary_query="test",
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
            raw_primary_query="t",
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


class TestQueryParserCache(unittest.TestCase):
    """TDD-05: _QueryParserCache — in-memory LRU + TTL cache for parsed queries."""

    def setUp(self) -> None:
        self.cache = _QueryParserCache(maxsize=10, ttl=3600)

    def _make_sq(self, semantic_query: str = "test") -> StructuredQuery:
        return StructuredQuery(
            semantic_query=semantic_query,
            query_type="single",
            hard_filters=HardFilters(),
            fuzzy_signals=FuzzySignals(),
            overall_confidence=0.95,
            parser_model="mock",
            parser_prompt_version="v1",
        )

    # -- hit / miss -------------------------------------------------------

    def test_cache_hit_returns_value(self) -> None:
        sq = self._make_sq("hello")
        self.cache.set("model-a", "v1", "hello", sq)
        result = self.cache.get("model-a", "v1", "hello")
        self.assertIsNotNone(result)
        self.assertEqual(result.semantic_query, "hello")

    def test_cache_miss_returns_none(self) -> None:
        result = self.cache.get("model-a", "v1", "never_set")
        self.assertIsNone(result)

    # -- key isolation ----------------------------------------------------

    def test_different_model_different_key(self) -> None:
        sq = self._make_sq("query1")
        self.cache.set("model-a", "v1", "query1", sq)
        # Different model → miss
        result = self.cache.get("model-b", "v1", "query1")
        self.assertIsNone(result)

    def test_different_prompt_version_different_key(self) -> None:
        sq = self._make_sq("query1")
        self.cache.set("model-a", "v1", "query1", sq)
        # Different prompt_version → miss
        result = self.cache.get("model-a", "v2", "query1")
        self.assertIsNone(result)

    def test_same_query_different_model_no_cross_contamination(self) -> None:
        sq_a = self._make_sq("from model a")
        sq_b = self._make_sq("from model b")
        self.cache.set("model-a", "v1", "hello", sq_a)
        self.cache.set("model-b", "v1", "hello", sq_b)
        self.assertEqual(
            self.cache.get("model-a", "v1", "hello").semantic_query,
            "from model a",
        )
        self.assertEqual(
            self.cache.get("model-b", "v1", "hello").semantic_query,
            "from model b",
        )

    # -- capacity eviction ------------------------------------------------

    def test_capacity_eviction(self) -> None:
        small_cache = _QueryParserCache(maxsize=2, ttl=3600)
        sq1 = self._make_sq("q1")
        sq2 = self._make_sq("q2")
        sq3 = self._make_sq("q3")
        small_cache.set("m", "v", "q1", sq1)
        small_cache.set("m", "v", "q2", sq2)
        small_cache.set("m", "v", "q3", sq3)  # Should evict q1 (oldest)
        # q1 should be evicted
        self.assertIsNone(small_cache.get("m", "v", "q1"))
        # q2 and q3 should still be present
        self.assertIsNotNone(small_cache.get("m", "v", "q2"))
        self.assertIsNotNone(small_cache.get("m", "v", "q3"))

    # -- TTL expiry -------------------------------------------------------

    def test_ttl_expiry(self) -> None:
        import time

        ttl_cache = _QueryParserCache(maxsize=10, ttl=0.1)  # 100 ms TTL
        sq = self._make_sq("fast-expire")
        ttl_cache.set("m", "v", "hello", sq)

        # Immediately after set → hit
        self.assertIsNotNone(ttl_cache.get("m", "v", "hello"))

        # Wait for expiry
        time.sleep(0.15)

        # After TTL → miss
        self.assertIsNone(ttl_cache.get("m", "v", "hello"))


class TestQueryParser(unittest.TestCase):
    """TDD-06: QueryParser.parse main flow."""

    def setUp(self) -> None:
        from app.retrieval.query_parser_provider import (
            MockQueryParserProvider,
        )

        # Reusable valid StructuredQuery dict
        self.valid_dict = {
            "semantic_query": "test query",
            "query_type": "single",
            "hard_filters": {"date": None, "note_type": None, "tags": None},
            "fuzzy_signals": {"date": None, "note_type": None, "tags": None},
            "expansion_queries": [],
            "overall_confidence": 0.95,
            "parser_model": "mock",
            "parser_prompt_version": "v1",
        }

        self._provider_cls = MockQueryParserProvider

    def _make_parser(
        self,
        responses: list[dict | Exception] | None = None,
        cache: _QueryParserCache | None = None,
    ) -> QueryParser:
        provider = self._provider_cls(responses or [dict(self.valid_dict)])
        return QueryParser(
            provider=provider,
            prompt="You are a parser.",
            prompt_version="v1",
            model="mock-model",
            cache=cache,
        )

    # -- from_settings ----------------------------------------------------

    def test_from_settings_creates_parser(self) -> None:
        """from_settings loads the prompt file and creates provider + cache."""
        from app.config import QueryParserConfig, Settings

        cfg = QueryParserConfig(
            enabled=False,
            base_url="http://fake.example.com",
            api_key="test-key",
            model="test-model",
            prompt_version="2026-05-03-v1",
            cache_capacity=10,
            cache_ttl_seconds=60,
        )
        settings = Settings(query_parser=cfg)

        parser = QueryParser.from_settings(settings)
        self.assertIsNotNone(parser)
        self.assertEqual(parser._model, "test-model")
        self.assertEqual(parser._prompt_version, "2026-05-03-v1")
        self.assertIsNotNone(parser._provider)
        self.assertIsNotNone(parser._cache)

    def test_from_settings_prompt_not_found(self) -> None:
        """Missing prompt file raises QueryParserError."""
        from app.config import QueryParserConfig, Settings

        cfg = QueryParserConfig(
            enabled=False,
            base_url="http://fake.example.com",
            api_key="test-key",
            model="test-model",
            prompt_version="nonexistent-version",
        )
        settings = Settings(query_parser=cfg)

        with self.assertRaises(QueryParserError) as ctx:
            QueryParser.from_settings(settings)
        self.assertIn("prompt file not found", str(ctx.exception))

    # -- parse success ----------------------------------------------------

    def test_parse_returns_structured_query(self) -> None:
        parser = self._make_parser()
        result = parser.parse("my query")
        self.assertIsInstance(result, StructuredQuery)
        self.assertEqual(result.semantic_query, "test query")

    # -- empty query ------------------------------------------------------

    def test_parse_empty_query_raises_error(self) -> None:
        parser = self._make_parser()
        with self.assertRaises(QueryParserError) as ctx:
            parser.parse("")
        self.assertEqual(str(ctx.exception), "empty query")

    def test_parse_whitespace_query_raises_error(self) -> None:
        parser = self._make_parser()
        with self.assertRaises(QueryParserError) as ctx:
            parser.parse("   \t\n  ")
        self.assertEqual(str(ctx.exception), "empty query")

    # -- provider errors --------------------------------------------------

    def test_parse_provider_query_parser_error_passthrough(self) -> None:
        """Provider raising QueryParserError is re-raised without wrapping."""
        provider_err = QueryParserError("provider failure")
        parser = self._make_parser(responses=[provider_err])
        with self.assertRaises(QueryParserError) as ctx:
            parser.parse("my query")
        self.assertEqual(str(ctx.exception), "provider failure")

    def test_parse_provider_generic_exception_wraps(self) -> None:
        """Generic provider exception is wrapped in QueryParserError."""
        parser = self._make_parser(responses=[ValueError("bad stuff")])
        with self.assertRaises(QueryParserError) as ctx:
            parser.parse("my query")
        self.assertEqual(str(ctx.exception), "bad stuff")

    # -- schema validation ------------------------------------------------

    def test_parse_schema_validation_failure(self) -> None:
        """Invalid JSON schema raises QueryParserError."""
        bad_dict = {"semantic_query": "q", "query_type": "invalid_type"}
        parser = self._make_parser(responses=[bad_dict])
        with self.assertRaises(QueryParserError) as ctx:
            parser.parse("my query")
        self.assertIn("schema validation failed", str(ctx.exception))

    def test_parse_empty_semantic_query_raises_error(self) -> None:
        """Parsed semantic_query is empty string."""
        bad_dict = dict(self.valid_dict)
        bad_dict["semantic_query"] = ""
        parser = self._make_parser(responses=[bad_dict])
        with self.assertRaises(QueryParserError) as ctx:
            parser.parse("my query")
        self.assertEqual(str(ctx.exception), "parsed semantic_query is empty")

    def test_parse_whitespace_semantic_query_raises_error(self) -> None:
        """Parsed semantic_query is only whitespace."""
        bad_dict = dict(self.valid_dict)
        bad_dict["semantic_query"] = "   "
        parser = self._make_parser(responses=[bad_dict])
        with self.assertRaises(QueryParserError) as ctx:
            parser.parse("my query")
        self.assertEqual(str(ctx.exception), "parsed semantic_query is empty")

    def test_parse_confidence_below_zero_raises_error(self) -> None:
        bad_dict = dict(self.valid_dict)
        bad_dict["overall_confidence"] = -0.1
        parser = self._make_parser(responses=[bad_dict])
        with self.assertRaises(QueryParserError) as ctx:
            parser.parse("my query")
        self.assertEqual(str(ctx.exception), "overall_confidence out of range [0, 1]")

    def test_parse_confidence_above_one_raises_error(self) -> None:
        bad_dict = dict(self.valid_dict)
        bad_dict["overall_confidence"] = 1.5
        parser = self._make_parser(responses=[bad_dict])
        with self.assertRaises(QueryParserError) as ctx:
            parser.parse("my query")
        self.assertEqual(str(ctx.exception), "overall_confidence out of range [0, 1]")

    # -- caching integration ----------------------------------------------

    def test_parse_cache_hit_skips_provider(self) -> None:
        """On cache hit, the provider is not called."""
        cache = _QueryParserCache(maxsize=10, ttl=3600)
        cached_sq = StructuredQuery(
            semantic_query="cached result",
            query_type="single",
            hard_filters=HardFilters(),
            fuzzy_signals=FuzzySignals(),
            overall_confidence=0.99,
            parser_model="mock-model",
            parser_prompt_version="v1",
        )
        cache.set("mock-model", "v1", "my query", cached_sq)

        # Provider with empty response queue — would raise QueryParserError if called
        parser = self._make_parser(responses=[], cache=cache)
        result = parser.parse("my query")
        self.assertEqual(result.semantic_query, "cached result")

    def test_parse_cache_miss_writes_to_cache(self) -> None:
        """On cache miss, the result is written to the cache."""
        cache = _QueryParserCache(maxsize=10, ttl=3600)
        parser = self._make_parser(cache=cache)

        # First call — cache miss, should store result
        result = parser.parse("my query")
        self.assertEqual(result.semantic_query, "test query")

        # Verify it's now in cache
        cached = cache.get("mock-model", "v1", "my query")
        self.assertIsNotNone(cached)
        self.assertEqual(cached.semantic_query, "test query")

    def test_parse_second_call_uses_cache(self) -> None:
        """Second call with same query returns cached result."""
        cache = _QueryParserCache(maxsize=10, ttl=3600)

        # First response
        resp1 = dict(self.valid_dict)
        resp1["semantic_query"] = "first call"

        # Second response (different)
        resp2 = dict(self.valid_dict)
        resp2["semantic_query"] = "second call"

        parser = self._make_parser(responses=[resp1, resp2], cache=cache)

        # First call — miss, provider returns resp1
        result1 = parser.parse("my query")
        self.assertEqual(result1.semantic_query, "first call")

        # Second call — cache hit (should NOT call provider for resp2)
        result2 = parser.parse("my query")
        self.assertEqual(result2.semantic_query, "first call")

    def test_parse_no_cache_works(self) -> None:
        """Without cache, parser still works (cache=None)."""
        parser = self._make_parser(cache=None)
        result = parser.parse("my query")
        self.assertIsInstance(result, StructuredQuery)
        self.assertEqual(result.semantic_query, "test query")

    def test_parse_no_cache_each_call_goes_to_provider(self) -> None:
        """Without cache, each call invokes the provider."""
        resp1 = dict(self.valid_dict)
        resp1["semantic_query"] = "call one"

        resp2 = dict(self.valid_dict)
        resp2["semantic_query"] = "call two"

        parser = self._make_parser(responses=[resp1, resp2], cache=None)

        result1 = parser.parse("my query")
        self.assertEqual(result1.semantic_query, "call one")

        result2 = parser.parse("my query")
        self.assertEqual(result2.semantic_query, "call two")


class TestQueryRouter(unittest.TestCase):
    """TDD-07: QueryRouter.route routing layer."""

    def setUp(self) -> None:
        from app.config import QueryParserConfig

        self.config = QueryParserConfig()
        # Default thresholds: hard_filter_threshold=0.7, multi_query_threshold=0.5
        # Default limits: paraphrase_n=3, sub_question_max_n=4
        # Default weights: boost_weight_date=0.20, boost_weight_note_type=0.30, boost_weight_tags=0.40

    # -- helpers -----------------------------------------------------------

    @staticmethod
    def _make_sq(**overrides: Any) -> StructuredQuery:
        defaults: dict[str, Any] = dict(
            semantic_query="test query",
            query_type="single",
            hard_filters=HardFilters(),
            fuzzy_signals=FuzzySignals(),
            expansion_queries=[],
            overall_confidence=0.95,
            parser_model="mock",
            parser_prompt_version="v1",
        )
        defaults.update(overrides)
        return StructuredQuery(**defaults)

    # -- test 1: high overall, all hard ------------------------------------

    def test_high_overall_all_fields_pass_threshold_all_hard(self) -> None:
        """High overall + all fields pass threshold → all hard filters."""
        sq = self._make_sq(
            fuzzy_signals=FuzzySignals(
                date=(DateFilter(from_="2025-01-01", to="2025-12-31"), 0.9),
                note_type=(["daily_note"], 0.85),
                tags=(TagFilter(values=["ai", "ml"]), 0.8),
            ),
            overall_confidence=0.95,
        )
        plan = QueryRouter.route(sq, self.config, request_limit=10, raw_query=sq.semantic_query)

        self.assertEqual(plan.multi_query_kind, "none")
        self.assertIsNotNone(plan.hard_filter_clauses.date)
        self.assertIsNotNone(plan.hard_filter_clauses.note_type)
        self.assertIsNotNone(plan.hard_filter_clauses.tags)
        self.assertEqual(len(plan.fuzzy_descriptors), 0)
        self.assertEqual(plan.requested_limit, 10)

    # -- test 2: high overall, all fuzzy -----------------------------------

    def test_high_overall_all_fields_below_threshold_all_fuzzy(self) -> None:
        """High overall + all fields below threshold → all fuzzy, no hard."""
        sq = self._make_sq(
            fuzzy_signals=FuzzySignals(
                date=(DateFilter(from_="2025-01-01", to="2025-12-31"), 0.5),
                note_type=(["daily_note"], 0.4),
                tags=(TagFilter(values=["ai"]), 0.3),
            ),
            overall_confidence=0.95,
        )
        plan = QueryRouter.route(sq, self.config, request_limit=10, raw_query=sq.semantic_query)

        self.assertIsNone(plan.hard_filter_clauses.date)
        self.assertIsNone(plan.hard_filter_clauses.note_type)
        self.assertIsNone(plan.hard_filter_clauses.tags)
        self.assertEqual(len(plan.fuzzy_descriptors), 3)

    # -- test 3: high overall, mixed ---------------------------------------

    def test_high_overall_mixed_some_hard_some_fuzzy(self) -> None:
        """High overall + mixed (some hard, some fuzzy)."""
        sq = self._make_sq(
            fuzzy_signals=FuzzySignals(
                date=(DateFilter(from_="2025-01-01", to="2025-12-31"), 0.9),
                note_type=(["daily_note"], 0.4),
                tags=(TagFilter(values=["ai"]), 0.8),
            ),
            overall_confidence=0.95,
        )
        plan = QueryRouter.route(sq, self.config, request_limit=10, raw_query=sq.semantic_query)

        self.assertIsNotNone(plan.hard_filter_clauses.date)
        self.assertIsNone(plan.hard_filter_clauses.note_type)
        self.assertIsNotNone(plan.hard_filter_clauses.tags)
        # Only note_type stays fuzzy
        self.assertEqual(len(plan.fuzzy_descriptors), 1)
        self.assertEqual(plan.fuzzy_descriptors[0].dimension, "note_type")

    # -- test 4: low overall -----------------------------------------------

    def test_low_overall_all_hard_filters_discarded(self) -> None:
        """Low overall → no hard filters (all discarded), all fields → fuzzy."""
        sq = self._make_sq(
            fuzzy_signals=FuzzySignals(
                date=(DateFilter(from_="2025-01-01", to="2025-12-31"), 0.9),
                note_type=(["daily_note"], 0.85),
                tags=(TagFilter(values=["ai"]), 0.8),
            ),
            overall_confidence=0.3,
        )
        plan = QueryRouter.route(sq, self.config, request_limit=10, raw_query=sq.semantic_query)

        self.assertIsNone(plan.hard_filter_clauses.date)
        self.assertIsNone(plan.hard_filter_clauses.note_type)
        self.assertIsNone(plan.hard_filter_clauses.tags)
        self.assertEqual(len(plan.fuzzy_descriptors), 0)  # All cleared on low overall
        self.assertEqual(plan.multi_query_kind, "paraphrase")

    # -- test 5: low overall + multi_intent → both -------------------------

    def test_low_overall_multi_intent_paraphrase_and_sub_question(self) -> None:
        """Low overall + multi_intent → both (paraphrase + sub_question)."""
        sq = self._make_sq(
            overall_confidence=0.3,
            query_type="multi_intent",
            expansion_queries=[
                ExpansionQuery(kind="paraphrase", text="paraphrase one", confidence=0.8),
                ExpansionQuery(kind="paraphrase", text="paraphrase two", confidence=0.75),
                ExpansionQuery(kind="sub_question", text="sub q one", focus="focus-a", confidence=0.9),
                ExpansionQuery(kind="sub_question", text="sub q two", focus="focus-b", confidence=0.85),
            ],
        )
        plan = QueryRouter.route(sq, self.config, request_limit=10, raw_query=sq.semantic_query)

        self.assertEqual(plan.multi_query_kind, "both")
        self.assertEqual(plan.sub_queries, ["paraphrase one", "paraphrase two", "sub q one", "sub q two"])
        self.assertEqual(plan.paraphrase_count, 2)
        self.assertEqual(plan.sub_question_count, 2)

    # -- test 6: low overall + single → paraphrase only --------------------

    def test_low_overall_single_paraphrase_only(self) -> None:
        """Low overall + single → paraphrase only (no sub_question)."""
        sq = self._make_sq(
            overall_confidence=0.3,
            query_type="single",
            expansion_queries=[
                ExpansionQuery(kind="paraphrase", text="p1", confidence=0.8),
                ExpansionQuery(kind="paraphrase", text="p2", confidence=0.7),
            ],
        )
        plan = QueryRouter.route(sq, self.config, request_limit=10, raw_query=sq.semantic_query)

        self.assertEqual(plan.multi_query_kind, "paraphrase")
        self.assertEqual(len(plan.sub_queries), 2)
        self.assertEqual(plan.paraphrase_count, 2)
        self.assertEqual(plan.sub_question_count, 0)

    # -- test 7: high overall + multi_intent → sub_question only -----------

    def test_high_overall_multi_intent_sub_question_only(self) -> None:
        """High overall + multi_intent → sub_question only (no paraphrase)."""
        sq = self._make_sq(
            overall_confidence=0.95,
            query_type="multi_intent",
            expansion_queries=[
                ExpansionQuery(kind="sub_question", text="s1", focus="f1", confidence=0.9),
                ExpansionQuery(kind="sub_question", text="s2", focus="f2", confidence=0.85),
            ],
        )
        plan = QueryRouter.route(sq, self.config, request_limit=10, raw_query=sq.semantic_query)

        self.assertEqual(plan.multi_query_kind, "sub_question")
        self.assertEqual(len(plan.sub_queries), 2)
        self.assertEqual(plan.paraphrase_count, 0)
        self.assertEqual(plan.sub_question_count, 2)

    # -- test 8: low overall + single + empty expansions -------------------

    def test_low_overall_single_empty_expansions(self) -> None:
        """Low overall + single + empty expansion_queries → kind set, sub_queries empty."""
        sq = self._make_sq(
            overall_confidence=0.3,
            query_type="single",
            expansion_queries=[],
        )
        plan = QueryRouter.route(sq, self.config, request_limit=10, raw_query=sq.semantic_query)

        self.assertEqual(plan.multi_query_kind, "paraphrase")
        self.assertEqual(plan.sub_queries, [])
        self.assertEqual(plan.paraphrase_count, 0)

    # -- test 9: determinism -----------------------------------------------

    def test_determinism_same_input_same_plan(self) -> None:
        """Determinism: same input → same ExecutionPlan (exact equality)."""
        sq = self._make_sq(
            fuzzy_signals=FuzzySignals(
                date=(DateFilter(from_="2025-06-01", to="2025-06-30"), 0.9),
                note_type=(["summary_note"], 0.45),
                tags=(TagFilter(values=["project"]), 0.8),
            ),
            overall_confidence=0.95,
            query_type="multi_intent",
            expansion_queries=[
                ExpansionQuery(kind="paraphrase", text="alt query", confidence=0.7),
                ExpansionQuery(kind="sub_question", text="sub focus", focus="main-area", confidence=0.9),
            ],
        )
        plan_a = QueryRouter.route(sq, self.config, request_limit=10, raw_query=sq.semantic_query)
        plan_b = QueryRouter.route(sq, self.config, request_limit=10, raw_query=sq.semantic_query)

        self.assertEqual(plan_a, plan_b)

    # -- test 10: paraphrase_count and sub_question_count ------------------

    def test_counts_reflect_actual_expansions(self) -> None:
        """Verify sub_question_count and paraphrase_count are correct."""
        sq = self._make_sq(
            overall_confidence=0.3,
            query_type="multi_intent",
            expansion_queries=[
                ExpansionQuery(kind="paraphrase", text="p1", confidence=0.8),
                ExpansionQuery(kind="sub_question", text="s1", focus="f1", confidence=0.9),
                # A second sub_question beyond sub_question_max_n=4 — included
                ExpansionQuery(kind="sub_question", text="s2", focus="f2", confidence=0.85),
            ],
        )
        plan = QueryRouter.route(sq, self.config, request_limit=10, raw_query=sq.semantic_query)

        self.assertEqual(plan.paraphrase_count, 1)
        self.assertEqual(plan.sub_question_count, 2)
        self.assertEqual(plan.multi_query_kind, "both")

    # -- test 11: sub_question_focuses -------------------------------------

    def test_sub_question_focuses_extracted(self) -> None:
        """Verify sub_question_focuses extracted from expansion queries."""
        sq = self._make_sq(
            overall_confidence=0.95,
            query_type="multi_intent",
            expansion_queries=[
                ExpansionQuery(kind="sub_question", text="s1", focus="focus-alpha", confidence=0.9),
                ExpansionQuery(kind="sub_question", text="s2", focus=None, confidence=0.85),
                ExpansionQuery(kind="sub_question", text="s3", focus="focus-gamma", confidence=0.8),
            ],
        )
        plan = QueryRouter.route(sq, self.config, request_limit=10, raw_query=sq.semantic_query)

        self.assertEqual(plan.sub_question_focuses, ["focus-alpha", "focus-gamma"])

    # -- test 12: limit clipping on paraphrase_n ---------------------------

    def test_paraphrase_n_limit_respected(self) -> None:
        """Only first paraphrase_n paraphrase texts are collected."""
        sq = self._make_sq(
            overall_confidence=0.3,  # Triggers paraphrase
            query_type="single",
            expansion_queries=[
                ExpansionQuery(kind="paraphrase", text=f"p{i}", confidence=0.8)
                for i in range(5)
            ],
        )
        plan = QueryRouter.route(sq, self.config, request_limit=10, raw_query=sq.semantic_query)

        self.assertEqual(plan.paraphrase_count, 3)  # paraphrase_n = 3
        self.assertEqual(plan.sub_queries, ["p0", "p1", "p2"])

    # -- test 13: sub_question_max_n limit respected -----------------------

    def test_sub_question_max_n_limit_respected(self) -> None:
        """Only first sub_question_max_n sub_question texts are collected."""
        sq = self._make_sq(
            overall_confidence=0.95,  # No paraphrase trigger
            query_type="multi_intent",
            expansion_queries=[
                ExpansionQuery(kind="sub_question", text=f"s{i}", confidence=0.9)
                for i in range(6)
            ],
        )
        plan = QueryRouter.route(sq, self.config, request_limit=10, raw_query=sq.semantic_query)

        self.assertEqual(plan.sub_question_count, 4)  # sub_question_max_n = 4
        self.assertEqual(len(plan.sub_queries), 4)

    # -- test 14: boost weights applied correctly --------------------------

    def test_fuzzy_descriptor_weights_from_config(self) -> None:
        """FuzzyBoostDescriptor weight comes from config.boost_weight_*."""
        sq = self._make_sq(
            fuzzy_signals=FuzzySignals(
                date=(DateFilter(from_="2025-01-01"), 0.5),
                note_type=(["daily_note"], 0.4),
                tags=(TagFilter(values=["ai"]), 0.3),
            ),
            overall_confidence=0.95,
        )
        plan = QueryRouter.route(sq, self.config, request_limit=10, raw_query=sq.semantic_query)

        weights = {d.dimension: d.weight for d in plan.fuzzy_descriptors}
        # default: boost_weight_date=0.20, boost_weight_note_type=0.30, boost_weight_tags=0.40
        self.assertEqual(weights["date"], 0.20)
        self.assertEqual(weights["note_type"], 0.30)
        self.assertEqual(weights["tags"], 0.40)

    # -- test 15: high overall none kind with expansions -------------------

    def test_high_overall_single_no_expansion_triggers_none(self) -> None:
        """High overall + single + no expansions → multi_query_kind=none."""
        sq = self._make_sq(
            overall_confidence=0.95,
            query_type="single",
            expansion_queries=[],
        )
        plan = QueryRouter.route(sq, self.config, request_limit=10, raw_query=sq.semantic_query)

        self.assertEqual(plan.multi_query_kind, "none")
        self.assertEqual(plan.sub_queries, [])
        self.assertEqual(plan.paraphrase_count, 0)
        self.assertEqual(plan.sub_question_count, 0)

    # -- test 16: primary query = semantic_query ---------------------------

    def test_primary_query_is_semantic_query(self) -> None:
        """primary_query = structured.semantic_query."""
        sq = self._make_sq(semantic_query="what is the meaning of life")
        plan = QueryRouter.route(sq, self.config, request_limit=10, raw_query=sq.semantic_query)
        self.assertEqual(plan.primary_query, "what is the meaning of life")

    # -- TDD-01: raw_primary_query preservation -----------------------------

    def test_router_carries_raw_primary_query(self) -> None:
        """raw_primary_query = raw_query param, distinct from cleaned primary_query."""
        sq = self._make_sq(semantic_query="工作任务")
        plan = QueryRouter.route(
            sq, self.config, request_limit=10, raw_query="2023-06-05 工作任务"
        )
        self.assertEqual(plan.raw_primary_query, "2023-06-05 工作任务")
        self.assertEqual(plan.primary_query, "工作任务")

    # -- TDD-23: multi-query trigger OR condition ---------------------------

    def test_paraphrase_trigger_fires_when_llm_emits_paraphrase_with_high_overall(self) -> None:
        """overall=0.9 + expansion_queries has 1 paraphrase → multi_query_kind=paraphrase."""
        sq = self._make_sq(
            overall_confidence=0.9,
            query_type="single",
            expansion_queries=[
                ExpansionQuery(kind="paraphrase", text="llm paraphrase", confidence=0.8),
            ],
        )
        plan = QueryRouter.route(sq, self.config, request_limit=10, raw_query=sq.semantic_query)

        self.assertEqual(plan.multi_query_kind, "paraphrase")
        self.assertEqual(plan.sub_queries, ["llm paraphrase"])
        self.assertEqual(plan.paraphrase_count, 1)
        self.assertEqual(plan.sub_question_count, 0)

    def test_paraphrase_trigger_fires_on_low_overall_without_llm_paraphrase(self) -> None:
        """overall=0.3 + empty expansion_queries → multi_query_kind=paraphrase (existing)."""
        sq = self._make_sq(
            overall_confidence=0.3,
            query_type="single",
            expansion_queries=[],
        )
        plan = QueryRouter.route(sq, self.config, request_limit=10, raw_query=sq.semantic_query)

        self.assertEqual(plan.multi_query_kind, "paraphrase")
        self.assertEqual(plan.sub_queries, [])
        self.assertEqual(plan.paraphrase_count, 0)
        self.assertEqual(plan.sub_question_count, 0)


class TestCompileHardFilterClauses(unittest.TestCase):
    """TDD-08: _compile_hard_filter_clauses — SQL hard filter compiler."""

    def test_none_filters_returns_empty(self) -> None:
        """None input → ("", [])."""
        sql, params = _compile_hard_filter_clauses(None)
        self.assertEqual(sql, "")
        self.assertEqual(params, [])

    def test_all_none_fields_returns_empty(self) -> None:
        """HardFilters with all None fields → ("", [])."""
        sql, params = _compile_hard_filter_clauses(HardFilters())
        self.assertEqual(sql, "")
        self.assertEqual(params, [])

    def test_date_range_both_ends(self) -> None:
        """from and to both specified."""
        hf = HardFilters(
            date=DateFilter.model_validate({"from": "2025-01-01", "to": "2025-12-31"}),
        )
        sql, params = _compile_hard_filter_clauses(hf)
        self.assertIn("AND", sql)
        self.assertIn("COALESCE", sql)
        self.assertIn(">=", sql)
        self.assertIn("<=", sql)
        self.assertEqual(params, ["2025-01-01", "2025-12-31"])
        self.assertNotIn("note_type", sql)
        self.assertNotIn("tags", sql)

    def test_date_range_from_only(self) -> None:
        """only from_ specified."""
        hf = HardFilters(
            date=DateFilter.model_validate({"from": "2025-06-01"}),
        )
        sql, params = _compile_hard_filter_clauses(hf)
        self.assertIn(">=", sql)
        self.assertNotIn("<=", sql)
        self.assertEqual(params, ["2025-06-01"])

    def test_date_range_to_only(self) -> None:
        """only to specified."""
        hf = HardFilters(
            date=DateFilter.model_validate({"to": "2025-12-31"}),
        )
        sql, params = _compile_hard_filter_clauses(hf)
        self.assertIn("<=", sql)
        self.assertNotIn(">=", sql)
        self.assertEqual(params, ["2025-12-31"])

    def test_note_type_single(self) -> None:
        """one note_type value."""
        hf = HardFilters(note_type=["daily_note"])
        sql, params = _compile_hard_filter_clauses(hf)
        self.assertIn("IN", sql)
        self.assertEqual(params, ["daily_note"])

    def test_note_type_multiple(self) -> None:
        """multiple note_type values."""
        hf = HardFilters(note_type=["daily_note", "summary_note"])
        sql, params = _compile_hard_filter_clauses(hf)
        self.assertIn("IN", sql)
        self.assertEqual(params, ["daily_note", "summary_note"])

    def test_tags_match_all(self) -> None:
        """match_mode='all' with 2 tags — one EXISTS per tag."""
        hf = HardFilters(tags=TagFilter(values=["ai", "ml"], match_mode="all"))
        sql, params = _compile_hard_filter_clauses(hf)
        self.assertEqual(sql.count("EXISTS"), 2)
        self.assertEqual(params, ["ai", "ml"])

    def test_tags_match_any(self) -> None:
        """match_mode='any' with 2 tags — single EXISTS with IN."""
        hf = HardFilters(tags=TagFilter(values=["ai", "ml"], match_mode="any"))
        sql, params = _compile_hard_filter_clauses(hf)
        self.assertEqual(sql.count("EXISTS"), 1)
        self.assertIn("IN (?, ?)", sql)
        self.assertEqual(params, ["ai", "ml"])

    def test_combined_all_dimensions(self) -> None:
        """date + note_type + tags together."""
        hf = HardFilters(
            date=DateFilter.model_validate({"from": "2025-01-01", "to": "2025-12-31"}),
            note_type=["daily_note"],
            tags=TagFilter(values=["project"], match_mode="all"),
        )
        sql, params = _compile_hard_filter_clauses(hf)
        self.assertIn("COALESCE", sql)
        self.assertIn("note.note_type", sql)
        self.assertIn("json_each", sql)
        self.assertEqual(params, ["2025-01-01", "2025-12-31", "daily_note", "project"])

    def test_compile_hard_filter_date_uses_substr_for_updated_at(self) -> None:
        """Date filter SQL contains substr for updated_at, not raw updated_at."""
        hf = HardFilters(
            date=DateFilter.model_validate({"from": "2023-06-01", "to": "2023-06-30"}),
        )
        sql, params = _compile_hard_filter_clauses(hf)
        self.assertIn("substr(note.updated_at, 1, 10)", sql)
        self.assertNotIn("note.updated_at", sql.replace("substr(note.updated_at, 1, 10)", ""))
        self.assertEqual(params, ["2023-06-01", "2023-06-30"])

    def test_sql_injection_prevention(self) -> None:
        """Malicious values go through param binding, not string interpolation."""
        hf = HardFilters(
            date=DateFilter.model_validate({"from": "2025-01-01", "to": "2025-12-31"}),
            note_type=["daily_note"],
            tags=TagFilter(
                values=["'; DROP TABLE notes--", "1=1"],
                match_mode="any",
            ),
        )
        sql, params = _compile_hard_filter_clauses(hf)
        # Malicious strings should NOT appear in SQL fragment
        self.assertNotIn("DROP", sql)
        self.assertNotIn("1=1", sql)
        self.assertNotIn("';", sql)
        # They should be safely in the params list
        self.assertIn("'; DROP TABLE notes--", params)
        self.assertIn("1=1", params)


class TestApplyFuzzyBoost(unittest.TestCase):
    """TDD-11: apply_fuzzy_boost — multiplicative score adjustment."""

    # -- helpers ---------------------------------------------------------------

    @staticmethod
    def _make_candidate(
        note_type: str = "daily_note",
        tags: list[str] | None = None,
        daily_note_date: str | None = None,
        updated_at: str | None = None,
        score: float = 1.0,
        heading_path: str = "Test",
    ) -> RetrievedChunkCandidate:
        return RetrievedChunkCandidate(
            chunk_id="chunk-001",
            note_id="note-001",
            path="test.md",
            title="Test",
            heading_path=heading_path,
            note_type=note_type,
            template_family="default",
            daily_note_date=daily_note_date,
            source_mtime_ns=1000,
            start_line=1,
            end_line=10,
            score=score,
            snippet="test snippet",
            text="test text",
            tags=tags or [],
            updated_at=updated_at,
        )

    # -- tests -----------------------------------------------------------------

    # test 1: empty descriptors → unchanged
    def test_empty_descriptors_returns_candidates_unchanged(self) -> None:
        candidates = [
            self._make_candidate(score=0.8),
            self._make_candidate(score=0.5),
        ]
        result = apply_fuzzy_boost(candidates, [])
        self.assertEqual(len(result), 2)
        self.assertEqual(result[0].score, 0.8)
        self.assertEqual(result[1].score, 0.5)
        self.assertIsNone(result[0].pre_boost_score)
        self.assertIsNone(result[0].boost_factor)
        self.assertEqual(result[0].matched_signals, [])

    # test 2: empty candidates → empty list
    def test_empty_candidates_returns_empty_list(self) -> None:
        desc = FuzzyBoostDescriptor(
            dimension="note_type",
            value=["daily_note"],
            confidence=1.0,
            weight=1.0,
        )
        result = apply_fuzzy_boost([], [desc])
        self.assertEqual(result, [])

    # test 3: full match all dimensions
    def test_full_match_all_dimensions(self) -> None:
        candidate = self._make_candidate(
            note_type="daily_note",
            tags=["ai", "ml"],
            daily_note_date="2025-06-15",
            score=1.0,
        )
        descriptors = [
            FuzzyBoostDescriptor(
                dimension="note_type",
                value=["daily_note", "summary_note"],
                confidence=1.0,
                weight=1.0,
            ),
            FuzzyBoostDescriptor(
                dimension="tags",
                value=TagFilter(values=["ai", "ml"]),
                confidence=1.0,
                weight=1.0,
            ),
            FuzzyBoostDescriptor(
                dimension="date",
                value=DateFilter.model_validate({"from": "2025-01-01", "to": "2025-12-31"}),
                confidence=1.0,
                weight=1.0,
            ),
        ]
        result = apply_fuzzy_boost([candidate], descriptors)
        # boost = (1+1) * (1+1) * (1+1) = 2 * 2 * 2 = 8
        self.assertAlmostEqual(result[0].score, 8.0)
        self.assertAlmostEqual(result[0].boost_factor, 8.0)  # type: ignore[arg-type]
        self.assertAlmostEqual(result[0].pre_boost_score, 1.0)  # type: ignore[arg-type]

    # test 4: partial match (note_type matches, tags don't)
    def test_partial_match_selective_boost(self) -> None:
        candidate = self._make_candidate(
            note_type="daily_note",
            tags=["project"],
            daily_note_date="2025-06-15",
            score=1.0,
        )
        descriptors = [
            FuzzyBoostDescriptor(
                dimension="note_type",
                value=["daily_note"],
                confidence=0.8,
                weight=0.5,
            ),
            FuzzyBoostDescriptor(
                dimension="tags",
                value=TagFilter(values=["ai", "ml"]),
                confidence=0.7,
                weight=0.3,
            ),
        ]
        result = apply_fuzzy_boost([candidate], descriptors)
        # note_type: match_strength=1.0 → boost = 1 + 0.5 * 0.8 * 1.0 = 1.4
        # tags: match_strength=0.0 → boost = 1.0
        # total = 1.4
        self.assertAlmostEqual(result[0].score, 1.4)
        self.assertAlmostEqual(result[0].boost_factor, 1.4)  # type: ignore[arg-type]

    # test 5: zero match all dimensions
    def test_zero_match_all_descriptors(self) -> None:
        candidate = self._make_candidate(
            note_type="summary_note",
            tags=["work"],
            daily_note_date="2024-01-01",
            score=0.75,
        )
        descriptors = [
            FuzzyBoostDescriptor(
                dimension="note_type",
                value=["daily_note"],
                confidence=1.0,
                weight=1.0,
            ),
            FuzzyBoostDescriptor(
                dimension="tags",
                value=TagFilter(values=["ai", "ml"]),
                confidence=1.0,
                weight=1.0,
            ),
            FuzzyBoostDescriptor(
                dimension="date",
                value=DateFilter.model_validate({"from": "2025-01-01", "to": "2025-12-31"}),
                confidence=1.0,
                weight=1.0,
            ),
        ]
        result = apply_fuzzy_boost([candidate], descriptors)
        # All match_strength=0 → boost_factor=1.0
        self.assertAlmostEqual(result[0].score, 0.75)
        self.assertAlmostEqual(result[0].boost_factor, 1.0)  # type: ignore[arg-type]
        self.assertAlmostEqual(result[0].pre_boost_score, 0.75)  # type: ignore[arg-type]
        self.assertEqual(result[0].matched_signals, [])

    # test 6: missing candidate fields (empty note_type, empty tags)
    def test_missing_candidate_fields_match_strength_zero(self) -> None:
        candidate = self._make_candidate(
            note_type="",
            tags=[],
            daily_note_date=None,
            updated_at=None,
            score=0.5,
        )
        descriptors = [
            FuzzyBoostDescriptor(
                dimension="note_type",
                value=["daily_note"],
                confidence=1.0,
                weight=1.0,
            ),
            FuzzyBoostDescriptor(
                dimension="tags",
                value=TagFilter(values=["ai"]),
                confidence=1.0,
                weight=1.0,
            ),
            FuzzyBoostDescriptor(
                dimension="date",
                value=DateFilter.model_validate({"from": "2025-01-01"}),
                confidence=1.0,
                weight=1.0,
            ),
        ]
        result = apply_fuzzy_boost([candidate], descriptors)
        # All match_strength=0 → boost_factor=1.0
        self.assertAlmostEqual(result[0].score, 0.5)
        self.assertAlmostEqual(result[0].boost_factor, 1.0)  # type: ignore[arg-type]
        self.assertEqual(result[0].matched_signals, [])

    # test 7: date only from_ specified
    def test_date_only_from_specified(self) -> None:
        descriptor = FuzzyBoostDescriptor(
            dimension="date",
            value=DateFilter.model_validate({"from": "2025-06-01"}),
            confidence=1.0,
            weight=1.0,
        )
        # Candidate within range (after from_)
        candidate_in = self._make_candidate(
            daily_note_date="2025-07-01",
            score=0.5,
        )
        # Candidate out of range (before from_)
        candidate_out = self._make_candidate(
            daily_note_date="2025-05-01",
            score=0.5,
        )
        result = apply_fuzzy_boost([candidate_out, candidate_in], [descriptor])
        # candidate_in matches → score = 0.5 * 2 = 1.0
        # candidate_out doesn't match → score = 0.5
        # After sort: candidate_in first
        self.assertAlmostEqual(result[0].score, 1.0)
        self.assertAlmostEqual(result[0].boost_factor, 2.0)  # type: ignore[arg-type]
        self.assertEqual(result[0].matched_signals, ["date"])
        self.assertAlmostEqual(result[1].score, 0.5)
        self.assertAlmostEqual(result[1].boost_factor, 1.0)  # type: ignore[arg-type]
        self.assertEqual(result[1].matched_signals, [])

    # test 8: date only to specified
    def test_date_only_to_specified(self) -> None:
        descriptor = FuzzyBoostDescriptor(
            dimension="date",
            value=DateFilter.model_validate({"to": "2025-06-30"}),
            confidence=1.0,
            weight=1.0,
        )
        # Candidate within range (before to)
        candidate_in = self._make_candidate(
            daily_note_date="2025-06-15",
            score=0.5,
        )
        # Candidate out of range (after to)
        candidate_out = self._make_candidate(
            daily_note_date="2025-07-01",
            score=0.5,
        )
        result = apply_fuzzy_boost([candidate_out, candidate_in], [descriptor])
        self.assertAlmostEqual(result[0].score, 1.0)
        self.assertAlmostEqual(result[0].boost_factor, 2.0)  # type: ignore[arg-type]
        self.assertEqual(result[0].matched_signals, ["date"])
        self.assertAlmostEqual(result[1].score, 0.5)
        self.assertAlmostEqual(result[1].boost_factor, 1.0)  # type: ignore[arg-type]
        self.assertEqual(result[1].matched_signals, [])

    # test 9: matched_signals accumulated correctly
    def test_matched_signals_accumulated_correctly(self) -> None:
        candidate = self._make_candidate(
            note_type="daily_note",
            tags=["ai", "ml"],
            daily_note_date="2025-06-15",
            score=1.0,
        )
        descriptors = [
            FuzzyBoostDescriptor(
                dimension="note_type",
                value=["daily_note"],
                confidence=1.0,
                weight=1.0,
            ),
            FuzzyBoostDescriptor(
                dimension="tags",
                value=TagFilter(values=["ai", "ml"]),
                confidence=1.0,
                weight=1.0,
            ),
            FuzzyBoostDescriptor(
                dimension="date",
                value=DateFilter.model_validate({"from": "2025-01-01", "to": "2025-12-31"}),
                confidence=1.0,
                weight=1.0,
            ),
        ]
        result = apply_fuzzy_boost([candidate], descriptors)
        self.assertEqual(result[0].matched_signals, ["note_type", "tags", "date"])

    # test 10: pre_boost_score preserved
    def test_pre_boost_score_preserved(self) -> None:
        candidate = self._make_candidate(
            note_type="daily_note",
            score=0.3,
        )
        desc = FuzzyBoostDescriptor(
            dimension="note_type",
            value=["daily_note"],
            confidence=0.5,
            weight=0.5,
        )
        result = apply_fuzzy_boost([candidate], [desc])
        self.assertAlmostEqual(result[0].pre_boost_score, 0.3)  # type: ignore[arg-type]
        self.assertNotAlmostEqual(result[0].score, 0.3)  # Boost changed it

    # test 11: sorted by new score descending
    def test_sorted_by_score_descending(self) -> None:
        # candidate_high (0.9) does NOT match the descriptor → stays 0.9
        candidate_high = self._make_candidate(
            note_type="summary_note", score=0.9
        )
        # candidate_low (0.5) matches → becomes 1.0
        candidate_low = self._make_candidate(
            note_type="daily_note", score=0.5
        )
        desc = FuzzyBoostDescriptor(
            dimension="note_type",
            value=["daily_note"],
            confidence=1.0,
            weight=1.0,
        )
        # Input order is [low, high], output should be sorted descending by score
        result = apply_fuzzy_boost(
            [candidate_low, candidate_high], [desc]
        )
        # candidate_low = 0.5 * 2 = 1.0, candidate_high = 0.9 (unchanged)
        self.assertAlmostEqual(result[0].score, 1.0)
        self.assertAlmostEqual(result[1].score, 0.9)

    # -- immutability test --------------------------------------------------

    def test_original_candidates_not_mutated(self) -> None:
        """Original candidates must not be mutated by apply_fuzzy_boost."""
        candidate = self._make_candidate(
            note_type="daily_note",
            tags=["ai"],
            daily_note_date="2025-06-15",
            score=0.5,
        )
        original_score = candidate.score
        original_signals = list(candidate.matched_signals)

        descriptors = [
            FuzzyBoostDescriptor(
                dimension="note_type",
                value=["daily_note"],
                confidence=1.0,
                weight=1.0,
            ),
            FuzzyBoostDescriptor(
                dimension="tags",
                value=TagFilter(values=["ai"]),
                confidence=1.0,
                weight=1.0,
            ),
        ]

        result = apply_fuzzy_boost([candidate], descriptors)

        # Original candidate fields must be unchanged
        self.assertEqual(candidate.score, original_score)
        self.assertEqual(candidate.matched_signals, original_signals)
        self.assertIsNone(candidate.pre_boost_score)
        self.assertIsNone(candidate.boost_factor)

        # Returned candidate has the updated values
        self.assertAlmostEqual(result[0].score, 0.5 * 2.0 * 2.0)
        self.assertEqual(result[0].matched_signals, ["note_type", "tags"])


class TestFuseMultiQuery(unittest.TestCase):
    """TDD-12: fuse_multi_query --- multi-query fusion."""

    # -- helpers -----------------------------------------------------------

    @staticmethod
    def _make_candidate(
        chunk_id: str = "chunk-001",
        path: str = "Notes/test.md",
        score: float = 1.0,
        rank: int = 1,
    ) -> RetrievedChunkCandidate:
        return RetrievedChunkCandidate(
            chunk_id=chunk_id,
            note_id="note-001",
            path=path,
            title="Test",
            note_type="note",
            template_family="default",
            source_mtime_ns=1000,
            start_line=1,
            end_line=10,
            score=score,
            rank=rank,
            snippet="test snippet",
            text="test text",
        )

    @staticmethod
    def _make_plan(
        multi_query_kind: str = "none",
        sub_question_count: int = 0,
        paraphrase_count: int = 0,
        requested_limit: int = 10,
    ) -> ExecutionPlan:
        return ExecutionPlan(
            primary_query="test",
            raw_primary_query="test",
            sub_queries=[],
            multi_query_kind=multi_query_kind,  # type: ignore[arg-type]
            hard_filter_clauses=HardFilters(),
            fuzzy_descriptors=[],
            sub_question_focuses=[],
            paraphrase_count=paraphrase_count,
            sub_question_count=sub_question_count,
            requested_limit=requested_limit,
        )

    # -- test 1: none returns primary --------------------------------------

    def test_none_returns_primary(self) -> None:
        primary = [self._make_candidate(score=0.9)]
        plan = self._make_plan(multi_query_kind="none")
        result = fuse_multi_query([primary], plan)
        self.assertEqual(result, primary)

    # -- test 2: paraphrase single query preserves order -------------------

    def test_paraphrase_rrf_single_query(self) -> None:
        candidates = [
            self._make_candidate(chunk_id="c1", score=0.9, rank=1),
            self._make_candidate(chunk_id="c2", score=0.5, rank=2),
        ]
        plan = self._make_plan(multi_query_kind="paraphrase", requested_limit=10)
        result = fuse_multi_query([candidates], plan)
        self.assertEqual(len(result), 2)
        self.assertEqual(result[0].chunk_id, "c1")
        self.assertEqual(result[1].chunk_id, "c2")

    # -- test 3: paraphrase multi-query RRF merge --------------------------

    def test_paraphrase_rrf_multi_query(self) -> None:
        q1 = [
            self._make_candidate(chunk_id="c1", path="a.md", score=0.9, rank=1),
        ]
        q2 = [
            self._make_candidate(chunk_id="c2", path="b.md", score=0.7, rank=1),
            self._make_candidate(chunk_id="c1", path="a.md", score=0.8, rank=2),
        ]
        plan = self._make_plan(multi_query_kind="paraphrase", requested_limit=10)
        result = fuse_multi_query([q1, q2], plan)
        # q1: c1 at rank=1 => 1/61
        # q2: c2 at rank=1 => 1/61, c1 at rank=2 => 1/62
        # c1 RRF = 1/61 + 1/62 ~ 0.0325
        # c2 RRF = 1/61       ~ 0.0164
        # c1 should rank higher than c2
        self.assertEqual(len(result), 2)
        self.assertEqual(result[0].chunk_id, "c1")
        self.assertEqual(result[1].chunk_id, "c2")
        self.assertAlmostEqual(result[0].score, 1.0 / 61.0 + 1.0 / 62.0)
        self.assertAlmostEqual(result[1].score, 1.0 / 61.0)

    # -- test 4: sub_question quota ----------------------------------------

    def test_sub_question_quota_each_gets_minimum(self) -> None:
        primary = [
            self._make_candidate(chunk_id="p1", path="p.md", score=0.9, rank=1),
            self._make_candidate(chunk_id="p2", path="p.md", score=0.8, rank=2),
        ]
        sq1 = [
            self._make_candidate(chunk_id="s1a", path="s1.md", score=0.7, rank=1),
            self._make_candidate(chunk_id="s1b", path="s1.md", score=0.6, rank=2),
        ]
        sq2 = [
            self._make_candidate(chunk_id="s2a", path="s2.md", score=0.5, rank=1),
        ]
        plan = self._make_plan(
            multi_query_kind="sub_question",
            sub_question_count=2,
            requested_limit=4,
        )
        result = fuse_multi_query([primary, sq1, sq2], plan)
        # quota_per_sub = 4 // 2 = 2
        # sq1 gives 2 candidates, sq2 gives 1 (only has 1) => quota = [s1a, s1b, s2a]
        # remaining = 4 - 3 = 1, filled via global RRF
        self.assertEqual(len(result), 4)

    # -- test 5: sub_question RRF fills remaining --------------------------

    def test_sub_question_rrf_fills_remaining(self) -> None:
        primary = [
            self._make_candidate(chunk_id="p1", path="p.md", score=0.9, rank=1),
            self._make_candidate(chunk_id="p2", path="p.md", score=0.8, rank=2),
        ]
        sq1 = [
            self._make_candidate(chunk_id="s1a", path="s1.md", score=0.7, rank=1),
            self._make_candidate(chunk_id="s1b", path="s1.md", score=0.6, rank=2),
        ]
        sq2 = [
            self._make_candidate(chunk_id="s2a", path="s2.md", score=0.5, rank=1),
        ]
        plan = self._make_plan(
            multi_query_kind="sub_question",
            sub_question_count=2,
            requested_limit=5,
        )
        result = fuse_multi_query([primary, sq1, sq2], plan)
        # quota_per_sub = 5 // 2 = 2
        # sq1 top 2: s1a, s1b
        # sq2 top 1: s2a (only 1 available)
        # quota = [s1a, s1b, s2a] (3 candidates)
        # remaining = 2
        # Global RRF: p1(1/61) > p2(1/62) > s1a(already selected) > s1b(already) > s2a(already)
        # RRF fill = [p1, p2]
        # Total = [s1a, s1b, s2a, p1, p2]
        self.assertEqual(len(result), 5)
        self.assertEqual(result[0].chunk_id, "s1a")
        self.assertEqual(result[1].chunk_id, "s1b")
        self.assertEqual(result[2].chunk_id, "s2a")
        self.assertEqual(result[3].chunk_id, "p1")
        self.assertEqual(result[4].chunk_id, "p2")

    # -- test 6: both two-stage --------------------------------------------

    def test_both_two_stage(self) -> None:
        primary = [
            self._make_candidate(chunk_id="p1", path="p.md", score=0.9, rank=1),
        ]
        para = [
            self._make_candidate(chunk_id="q1", path="q.md", score=0.8, rank=1),
        ]
        sq1 = [
            self._make_candidate(chunk_id="s1a", path="s1.md", score=0.7, rank=1),
            self._make_candidate(chunk_id="s1b", path="s1.md", score=0.6, rank=2),
        ]
        sq2 = [
            self._make_candidate(chunk_id="s2a", path="s2.md", score=0.5, rank=1),
            self._make_candidate(chunk_id="s2b", path="s2.md", score=0.4, rank=2),
        ]
        plan = self._make_plan(
            multi_query_kind="both",
            paraphrase_count=1,
            sub_question_count=2,
            requested_limit=6,
        )
        # per_query_candidates = [primary, para, sq1, sq2]
        result = fuse_multi_query([primary, para, sq1, sq2], plan)
        # Step 1: RRF merge [primary, para] -> enhanced_primary
        #   p1: 1/61, q1: 1/61 (tie, stable sort preserves p1 first)
        #   enhanced_primary = [p1 (RRF=1/61), q1 (RRF=1/61)]
        # Step 2: [enhanced_primary, sq1, sq2] -> sub_question quota
        #   quota_per_sub = 6 // 2 = 3
        #   sq1 top 3: s1a, s1b
        #   sq2 top 3: s2a, s2b
        #   quota = [s1a, s1b, s2a, s2b] (4)
        #   remaining = 2
        #   Global RRF: p1(1/61) > q1(1/62) > s1a(selected) > s1b(selected) > s2a(selected) > s2b(selected)
        #   RRF fill = [p1, q1]
        #   Total = [s1a, s1b, s2a, s2b, p1, q1]
        self.assertEqual(len(result), 6)
        # Quota candidates come first
        self.assertEqual(result[0].chunk_id, "s1a")
        self.assertEqual(result[1].chunk_id, "s1b")
        self.assertEqual(result[2].chunk_id, "s2a")
        self.assertEqual(result[3].chunk_id, "s2b")
        # RRF fill at end
        self.assertEqual(result[4].chunk_id, "p1")
        self.assertEqual(result[5].chunk_id, "q1")

    # -- test 7: dedup keeps highest score ---------------------------------

    def test_dedup_keeps_highest_score(self) -> None:
        candidates = [
            self._make_candidate(chunk_id="c1", path="a.md", score=0.5, rank=2),
            self._make_candidate(chunk_id="c1", path="a.md", score=0.9, rank=1),
            self._make_candidate(chunk_id="c2", path="b.md", score=0.7, rank=3),
        ]
        result = _dedup_candidates(candidates)
        self.assertEqual(len(result), 2)
        # c1 should keep score=0.9
        self.assertAlmostEqual(result[0].score, 0.9)
        self.assertAlmostEqual(result[1].score, 0.7)

    # -- test 8: empty candidates handled ----------------------------------

    def test_empty_candidates(self) -> None:
        # none kind with empty outer list
        plan = self._make_plan(multi_query_kind="none")
        self.assertEqual(fuse_multi_query([], plan), [])

        # paraphrase kind with empty inner lists
        plan2 = self._make_plan(multi_query_kind="paraphrase", requested_limit=10)
        self.assertEqual(fuse_multi_query([[], []], plan2), [])

        # sub_question kind with empty results
        plan3 = self._make_plan(
            multi_query_kind="sub_question",
            sub_question_count=2,
            requested_limit=4,
        )
        self.assertEqual(fuse_multi_query([[], [], []], plan3), [])

    # -- test 9: RRF with dedup across queries -----------------------------

    def test_rrf_dedup_keeps_highest_original_score(self) -> None:
        """When same chunk appears in multiple queries, keep highest orig score."""
        q1 = [
            self._make_candidate(chunk_id="c1", path="a.md", score=0.5, rank=1),
        ]
        q2 = [
            self._make_candidate(chunk_id="c2", path="b.md", score=0.9, rank=1),
            self._make_candidate(chunk_id="c1", path="a.md", score=0.9, rank=2),
        ]
        result = _rrf_merge([q1, q2])
        self.assertEqual(len(result), 2)
        # c1 RRF = 1/61 + 1/62
        # c2 RRF = 1/61
        # c1 should rank higher
        self.assertEqual(result[0].chunk_id, "c1")
        self.assertAlmostEqual(result[0].score, 1.0 / 61.0 + 1.0 / 62.0)
        # c2 should rank lower
        self.assertEqual(result[1].chunk_id, "c2")
        self.assertAlmostEqual(result[1].score, 1.0 / 61.0)

    # -- test 10: sub_question_count=0 falls back to global RRF -----------

    def test_sub_question_count_zero_uses_global_rrf(self) -> None:
        primary = [
            self._make_candidate(chunk_id="p1", path="p.md", score=0.9, rank=1),
        ]
        extra = [
            self._make_candidate(chunk_id="e1", path="e.md", score=0.5, rank=1),
        ]
        plan = self._make_plan(
            multi_query_kind="sub_question",
            sub_question_count=0,
            requested_limit=5,
        )
        result = fuse_multi_query([primary, extra], plan)
        # sub_question_count=0 -> skip quota, just global RRF
        self.assertEqual(len(result), 2)


class TestQueryParserPromptSnapshot(unittest.TestCase):
    """TDD-16: Prompt template snapshot — canary for unintended prompt changes."""

    def test_v2_prompt_snapshot(self) -> None:
        prompt_path = (
            Path(__file__).parent.parent
            / "app"
            / "retrieval"
            / "query_parser_prompts"
            / "2026-05-05-v2.md"
        )
        content = prompt_path.read_bytes()
        digest = hashlib.sha256(content).hexdigest()
        self.assertEqual(
            digest,
            "5f0789fb33edcc844682a4e394b7a114d8c9036481e688352d03c1e65f12dda2",
        )

    def test_v1_prompt_snapshot(self) -> None:
        prompt_path = (
            Path(__file__).parent.parent
            / "app"
            / "retrieval"
            / "query_parser_prompts"
            / "2026-05-03-v1.md"
        )
        content = prompt_path.read_bytes()
        digest = hashlib.sha256(content).hexdigest()
        self.assertEqual(
            digest,
            "ec12a6fc19a6f112111242df59408a553051490967d13305e7d9600494ced847",
        )


class TestTDD20NormalizeOutputNeverSeedsHardFilters(unittest.TestCase):
    """TDD-20 Fix 1: _normalize_llm_output never seeds hard_filters.date."""

    def test_normalize_output_never_seeds_hard_filters(self) -> None:
        """Given LLM raw output with date field, hard_filters must be empty."""
        raw: dict[str, object] = {
            "fields": {
                "date": {
                    "value": {"from": "2025-01-01", "to": "2025-12-31"},
                    "confidence": 0.9,
                },
            },
        }
        result = _normalize_llm_output(raw, "mock", "v1")
        self.assertEqual(result["hard_filters"], {})


class TestTDD20RouterLowOverallClearsFuzzyDescriptors(unittest.TestCase):
    """TDD-20 Fix 2: low overall clears fuzzy descriptors."""

    def setUp(self) -> None:
        from app.config import QueryParserConfig

        self.config = QueryParserConfig()
        # Default thresholds: hard_filter_threshold=0.7, multi_query_threshold=0.5

    def test_router_low_overall_clears_fuzzy_descriptors(self) -> None:
        """Low overall_confidence => fuzzy_descriptors empty AND all hard filters None."""
        sq = StructuredQuery(
            semantic_query="test",
            query_type="single",
            hard_filters=HardFilters(),
            fuzzy_signals=FuzzySignals(
                date=(DateFilter(from_="2025-01-01", to="2025-12-31"), 0.9),
                note_type=(["daily_note"], 0.85),
                tags=(TagFilter(values=["ai"]), 0.8),
            ),
            overall_confidence=0.3,  # Below multi_query_threshold (0.5)
            parser_model="mock",
            parser_prompt_version="v1",
        )
        plan = QueryRouter.route(sq, self.config, request_limit=10, raw_query=sq.semantic_query)

        self.assertEqual(len(plan.fuzzy_descriptors), 0)
        self.assertIsNone(plan.hard_filter_clauses.date)
        self.assertIsNone(plan.hard_filter_clauses.note_type)
        self.assertIsNone(plan.hard_filter_clauses.tags)
