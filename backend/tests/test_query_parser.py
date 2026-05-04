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
    QueryParser,
    QueryRouter,
    StructuredQuery,
    TagFilter,
    _QueryParserCache,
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

        # Provider with empty response queue — would raise IndexError if called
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
        plan = QueryRouter.route(sq, self.config, request_limit=10)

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
        plan = QueryRouter.route(sq, self.config, request_limit=10)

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
        plan = QueryRouter.route(sq, self.config, request_limit=10)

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
        plan = QueryRouter.route(sq, self.config, request_limit=10)

        self.assertIsNone(plan.hard_filter_clauses.date)
        self.assertIsNone(plan.hard_filter_clauses.note_type)
        self.assertIsNone(plan.hard_filter_clauses.tags)
        self.assertEqual(len(plan.fuzzy_descriptors), 3)  # All three are fuzzy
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
        plan = QueryRouter.route(sq, self.config, request_limit=10)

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
        plan = QueryRouter.route(sq, self.config, request_limit=10)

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
        plan = QueryRouter.route(sq, self.config, request_limit=10)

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
        plan = QueryRouter.route(sq, self.config, request_limit=10)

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
        plan_a = QueryRouter.route(sq, self.config, request_limit=10)
        plan_b = QueryRouter.route(sq, self.config, request_limit=10)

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
        plan = QueryRouter.route(sq, self.config, request_limit=10)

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
        plan = QueryRouter.route(sq, self.config, request_limit=10)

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
        plan = QueryRouter.route(sq, self.config, request_limit=10)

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
        plan = QueryRouter.route(sq, self.config, request_limit=10)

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
        plan = QueryRouter.route(sq, self.config, request_limit=10)

        weights = {d.dimension: d.weight for d in plan.fuzzy_descriptors}
        # default: boost_weight_date=0.20, boost_weight_note_type=0.30, boost_weight_tags=0.40
        self.assertEqual(weights["date"], 0.20)
        self.assertEqual(weights["note_type"], 0.30)
        self.assertEqual(weights["tags"], 0.40)

    # -- test 15: high overall none kind with expansions -------------------

    def test_high_overall_single_no_expansion_triggers_none(self) -> None:
        """High overall + single → multi_query_kind=none."""
        sq = self._make_sq(
            overall_confidence=0.95,
            query_type="single",
            expansion_queries=[
                ExpansionQuery(kind="paraphrase", text="ignored", confidence=0.8),
            ],
        )
        plan = QueryRouter.route(sq, self.config, request_limit=10)

        self.assertEqual(plan.multi_query_kind, "none")
        self.assertEqual(plan.sub_queries, [])
        self.assertEqual(plan.paraphrase_count, 0)
        self.assertEqual(plan.sub_question_count, 0)

    # -- test 16: primary query = semantic_query ---------------------------

    def test_primary_query_is_semantic_query(self) -> None:
        """primary_query = structured.semantic_query."""
        sq = self._make_sq(semantic_query="what is the meaning of life")
        plan = QueryRouter.route(sq, self.config, request_limit=10)
        self.assertEqual(plan.primary_query, "what is the meaning of life")
