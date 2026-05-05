from __future__ import annotations

import os
import unittest
from unittest import mock

from pydantic import ValidationError

from app.config import RerankConfig, get_settings
from app.contracts.workflow import RetrievedChunkCandidate, RetrievalSearchResponse


class RetrievedChunkCandidateRerankFieldsTest(unittest.TestCase):
    def test_default_rerank_fields_are_none(self):
        candidate = RetrievedChunkCandidate(
            chunk_id="c1",
            note_id="n1",
            path="p1",
            title="t1",
            note_type="generic_note",
            template_family="none",
            source_mtime_ns=0,
            start_line=0,
            end_line=1,
            score=0.5,
            snippet="s",
            text="t",
        )
        self.assertIsNone(candidate.rerank_score)
        self.assertIsNone(candidate.pre_rerank_score)

    def test_rerank_fields_writable(self):
        candidate = RetrievedChunkCandidate(
            chunk_id="c1",
            note_id="n1",
            path="p1",
            title="t1",
            note_type="generic_note",
            template_family="none",
            source_mtime_ns=0,
            start_line=0,
            end_line=1,
            score=0.5,
            snippet="s",
            text="t",
            rerank_score=0.9,
            pre_rerank_score=0.3,
        )
        self.assertEqual(candidate.rerank_score, 0.9)
        self.assertEqual(candidate.pre_rerank_score, 0.3)

    def test_old_candidate_serialization_backward_compatible(self):
        candidate = RetrievedChunkCandidate(
            chunk_id="c1",
            note_id="n1",
            path="p1",
            title="t1",
            note_type="generic_note",
            template_family="none",
            source_mtime_ns=0,
            start_line=0,
            end_line=1,
            score=0.5,
            snippet="s",
            text="t",
        )
        data = candidate.model_dump()
        self.assertIn("rerank_score", data)
        self.assertIsNone(data["rerank_score"])
        self.assertIn("pre_rerank_score", data)
        self.assertIsNone(data["pre_rerank_score"])


class RetrievalSearchResponseRerankFieldTest(unittest.TestCase):
    def test_default_rerank_status_is_none(self):
        response = RetrievalSearchResponse()
        self.assertIsNone(response.rerank_status)

    def test_rerank_status_writable(self):
        response = RetrievalSearchResponse(rerank_status="ok")
        self.assertEqual(response.rerank_status, "ok")

    def test_old_response_serialization_backward_compatible(self):
        response = RetrievalSearchResponse()
        data = response.model_dump()
        self.assertIn("rerank_status", data)
        self.assertIsNone(data["rerank_status"])


class RerankConfigTest(unittest.TestCase):
    def test_default_values_match_spec(self):
        config = RerankConfig()
        self.assertFalse(config.enabled)
        self.assertEqual(config.provider, "huggingface")
        self.assertEqual(config.model, "bge-reranker-v2-m3")
        self.assertEqual(config.top_k, 50)
        self.assertEqual(config.request_timeout_seconds, 8.0)
        self.assertTrue(config.fail_soft)

    def test_provider_must_be_huggingface(self):
        with self.assertRaises(ValidationError):
            RerankConfig(provider="ollama")

    def test_top_k_must_be_positive(self):
        with self.assertRaises(ValidationError):
            RerankConfig(top_k=0)
        with self.assertRaises(ValidationError):
            RerankConfig(top_k=-1)

    def test_request_timeout_must_be_positive(self):
        with self.assertRaises(ValidationError):
            RerankConfig(request_timeout_seconds=0.0)
        with self.assertRaises(ValidationError):
            RerankConfig(request_timeout_seconds=-1.0)

    def test_env_loading_defaults(self):
        get_settings.cache_clear()
        with mock.patch.dict(os.environ, {}, clear=True):
            settings = get_settings()
        self.assertFalse(settings.rerank.enabled)
        self.assertEqual(settings.rerank.provider, "huggingface")
        self.assertEqual(settings.rerank.top_k, 50)

    def test_env_loading_override(self):
        get_settings.cache_clear()
        env = {
            "KS_RETRIEVAL_RERANK_ENABLED": "true",
            "KS_RERANK_PROVIDER": "huggingface",
            "KS_RERANK_MODEL": "custom-model",
            "KS_RETRIEVAL_RERANK_TOP_K": "100",
            "KS_RERANK_TIMEOUT_SECONDS": "15.0",
        }
        with mock.patch.dict(os.environ, env, clear=True):
            settings = get_settings()
        self.assertTrue(settings.rerank.enabled)
        self.assertEqual(settings.rerank.model, "custom-model")
        self.assertEqual(settings.rerank.top_k, 100)
        self.assertEqual(settings.rerank.request_timeout_seconds, 15.0)

    def test_invalid_provider_env_fail_closed(self):
        get_settings.cache_clear()
        with mock.patch.dict(os.environ, {"KS_RERANK_PROVIDER": "ollama"}, clear=True):
            with self.assertRaises(ValidationError):
                get_settings()


# =============================================================================
# TDD-03: RerankProvider interface + Mock provider
# =============================================================================


class RerankStatusTest(unittest.TestCase):
    """RerankStatus is a Literal type."""

    def test_is_literal_with_expected_values(self):
        from typing import get_args
        from app.retrieval.rerank import RerankStatus

        valid = get_args(RerankStatus)
        self.assertIn("ok", valid)
        self.assertIn("failed", valid)
        self.assertIn("disabled", valid)


class RerankRequestItemTest(unittest.TestCase):
    """RerankRequestItem data class."""

    def test_fields(self):
        from app.retrieval.rerank import RerankRequestItem

        item = RerankRequestItem(query="test query", documents=["d1", "d2"])
        self.assertEqual(item.query, "test query")
        self.assertEqual(item.documents, ["d1", "d2"])


class RerankResultTest(unittest.TestCase):
    """RerankResult data class."""

    def make_candidate(self, **overrides):
        defaults = dict(
            chunk_id="c1",
            note_id="n1",
            path="p1",
            title="t1",
            note_type="generic_note",
            template_family="none",
            source_mtime_ns=0,
            start_line=0,
            end_line=1,
            score=0.5,
            snippet="s",
            text="t",
        )
        defaults.update(overrides)
        return RetrievedChunkCandidate(**defaults)

    def test_fields(self):
        from app.retrieval.rerank import RerankResult

        c = self.make_candidate()
        result = RerankResult(candidates=[c], status="ok")
        self.assertEqual(result.candidates, [c])
        self.assertEqual(result.status, "ok")

    def test_status_can_be_failed(self):
        from app.retrieval.rerank import RerankResult

        result = RerankResult(candidates=[], status="failed")
        self.assertEqual(result.status, "failed")

    def test_status_can_be_disabled(self):
        from app.retrieval.rerank import RerankResult

        result = RerankResult(candidates=[], status="disabled")
        self.assertEqual(result.status, "disabled")


class RerankProviderAbstractTest(unittest.TestCase):
    """RerankProvider ABC cannot be instantiated directly."""

    def test_cannot_instantiate_abstract_class(self):
        from app.retrieval.rerank import RerankProvider

        with self.assertRaises(TypeError):
            RerankProvider()  # type: ignore[abstract]

    def test_must_implement_abstract_methods(self):
        from app.retrieval.rerank import RerankProvider

        class Incomplete(RerankProvider):
            pass

        with self.assertRaises(TypeError):
            Incomplete()  # type: ignore[abstract]


class MockRerankProviderTest(unittest.TestCase):
    """MockRerankProvider with injectable scores and exceptions."""

    def test_default_scores(self):
        from app.retrieval.rerank import MockRerankProvider

        provider = MockRerankProvider()
        scores = provider.score("q", ["d1"])
        self.assertEqual(scores, [0.5])

    def test_injectable_scores(self):
        from app.retrieval.rerank import MockRerankProvider

        provider = MockRerankProvider(scores=[0.9, 0.8, 0.7])
        scores = provider.score("q", ["d1", "d2", "d3"])
        self.assertEqual(scores, [0.9, 0.8, 0.7])

    def test_preset_exception_on_score(self):
        from app.retrieval.rerank import MockRerankProvider

        provider = MockRerankProvider(exception=RuntimeError("rerank failed"))
        with self.assertRaises(RuntimeError, msg="rerank failed"):
            provider.score("q", ["d1"])

    def test_probe_default_true(self):
        from app.retrieval.rerank import MockRerankProvider

        provider = MockRerankProvider()
        self.assertTrue(provider.probe())

    def test_probe_configurable_false(self):
        from app.retrieval.rerank import MockRerankProvider

        provider = MockRerankProvider(probe_result=False)
        self.assertFalse(provider.probe())

    def test_probe_configurable_true(self):
        from app.retrieval.rerank import MockRerankProvider

        provider = MockRerankProvider(probe_result=True)
        self.assertTrue(provider.probe())

    def test_is_rerank_provider_subclass(self):
        from app.retrieval.rerank import MockRerankProvider, RerankProvider

        self.assertTrue(issubclass(MockRerankProvider, RerankProvider))


# =============================================================================
# TDD-04: rerank_candidates pure function
# =============================================================================


class RerankCandidatesTest(unittest.TestCase):
    """rerank_candidates: all 6+ branches of the pure function."""

    def setUp(self):
        from app.retrieval.rerank import MockRerankProvider

        self.provider = MockRerankProvider(scores=[0.9, 0.7, 0.5])
        self.query = "test query"

    def make_candidates(self, count: int = 3) -> list[RetrievedChunkCandidate]:
        """Build *count* candidates with score descending."""
        c = []
        for i in range(count):
            c.append(
                RetrievedChunkCandidate(
                    chunk_id=f"c{i}",
                    note_id="n1",
                    path="p1",
                    title="t1",
                    note_type="generic_note",
                    template_family="none",
                    source_mtime_ns=0,
                    start_line=0,
                    end_line=count,
                    score=float(count - i),  # 3.0, 2.0, 1.0, ...
                    snippet="s",
                    text=f"document {i}",
                )
            )
        return c

    def make_config(self, enabled=True, top_k=50):
        from app.config import RerankConfig

        return RerankConfig(enabled=enabled, top_k=top_k)

    # -- Normal path -------------------------------------------------------

    def test_normal_path_reranks_top_k_by_provider_score(self):
        from app.retrieval.rerank import rerank_candidates

        candidates = self.make_candidates(5)
        config = self.make_config(enabled=True, top_k=3)

        result = rerank_candidates(self.query, candidates, config=config, provider=self.provider)

        # Only top 3 (indices 0,1,2) should be reranked; rest (3,4) in original order
        self.assertEqual(
            result.status, "ok",
        )
        # The reranked 3 should be sorted by provider score descending (0.9, 0.7, 0.5)
        # which corresponds to candidates[0], candidates[1], candidates[2]
        self.assertEqual(result.candidates[0].chunk_id, "c0")
        self.assertEqual(result.candidates[1].chunk_id, "c1")
        self.assertEqual(result.candidates[2].chunk_id, "c2")
        # Tails (indices 3,4) unchanged
        self.assertEqual(result.candidates[3].chunk_id, "c3")
        self.assertEqual(result.candidates[4].chunk_id, "c4")

    def test_normal_path_sets_rerank_score_and_pre_rerank_score(self):
        from app.retrieval.rerank import rerank_candidates

        candidates = self.make_candidates(3)
        config = self.make_config(enabled=True, top_k=3)

        result = rerank_candidates(self.query, candidates, config=config, provider=self.provider)

        for c in result.candidates:
            self.assertIsNotNone(c.rerank_score)
            self.assertIsNotNone(c.pre_rerank_score)

        self.assertEqual(result.candidates[0].rerank_score, 0.9)
        self.assertEqual(result.candidates[0].pre_rerank_score, 3.0)
        self.assertEqual(result.candidates[1].rerank_score, 0.7)
        self.assertEqual(result.candidates[1].pre_rerank_score, 2.0)
        self.assertEqual(result.candidates[2].rerank_score, 0.5)
        self.assertEqual(result.candidates[2].pre_rerank_score, 1.0)

    def test_normal_path_updates_score_field(self):
        from app.retrieval.rerank import rerank_candidates

        candidates = self.make_candidates(3)
        config = self.make_config(enabled=True, top_k=3)

        result = rerank_candidates(self.query, candidates, config=config, provider=self.provider)

        # score should equal rerank_score after rerank
        for c in result.candidates:
            self.assertEqual(c.score, c.rerank_score)

    # -- top_k > len(candidates) -------------------------------------------

    def test_top_k_greater_than_len_reranks_all(self):
        from app.retrieval.rerank import rerank_candidates

        candidates = self.make_candidates(2)
        config = self.make_config(enabled=True, top_k=10)  # > len(candidates)
        # Match provider score count to candidate count
        self.provider._scores = [0.9, 0.7]

        result = rerank_candidates(self.query, candidates, config=config, provider=self.provider)

        self.assertEqual(result.status, "ok")
        # Both should have rerank_score set
        for c in result.candidates:
            self.assertIsNotNone(c.rerank_score)

    # -- top_k = 0 ---------------------------------------------------------

    def test_top_k_zero_returns_original_order_no_rerank_score(self):
        from types import SimpleNamespace
        from app.retrieval.rerank import rerank_candidates

        candidates = self.make_candidates(3)
        # RerankConfig enforces gt(0) on top_k so we use a duck-typed config
        config = SimpleNamespace(enabled=True, top_k=0)

        # Should not call provider — use a provider that raises if called
        bad_provider = self.provider
        bad_provider._exception = RuntimeError("should not be called")

        result = rerank_candidates(self.query, candidates, config=config, provider=bad_provider)

        self.assertEqual(result.status, "ok")
        self.assertEqual([c.chunk_id for c in result.candidates], ["c0", "c1", "c2"])
        for c in result.candidates:
            self.assertIsNone(c.rerank_score)
            self.assertIsNone(c.pre_rerank_score)

    # -- Provider raises ---------------------------------------------------

    def test_provider_raise_fails_soft(self):
        from app.retrieval.rerank import rerank_candidates

        candidates = self.make_candidates(3)
        config = self.make_config(enabled=True, top_k=3)

        self.provider._exception = RuntimeError("provider crashed")

        result = rerank_candidates(self.query, candidates, config=config, provider=self.provider)

        self.assertEqual(result.status, "failed")
        # Original order preserved
        self.assertEqual([c.chunk_id for c in result.candidates], ["c0", "c1", "c2"])
        for c in result.candidates:
            self.assertIsNone(c.rerank_score)
            self.assertIsNone(c.pre_rerank_score)

    # -- Wrong number of scores --------------------------------------------

    def test_wrong_score_count_fails_soft(self):
        from app.retrieval.rerank import rerank_candidates

        candidates = self.make_candidates(3)
        config = self.make_config(enabled=True, top_k=3)

        # Returns only 2 scores for 3 candidates
        self.provider._scores = [0.9, 0.8]

        result = rerank_candidates(self.query, candidates, config=config, provider=self.provider)

        self.assertEqual(result.status, "failed")
        self.assertEqual([c.chunk_id for c in result.candidates], ["c0", "c1", "c2"])
        for c in result.candidates:
            self.assertIsNone(c.rerank_score)
            self.assertIsNone(c.pre_rerank_score)

    def test_too_many_scores_fails_soft(self):
        from app.retrieval.rerank import rerank_candidates

        candidates = self.make_candidates(3)
        config = self.make_config(enabled=True, top_k=3)

        self.provider._scores = [0.9, 0.8, 0.7, 0.6]  # 4 scores for 3 candidates

        result = rerank_candidates(self.query, candidates, config=config, provider=self.provider)

        self.assertEqual(result.status, "failed")
        self.assertEqual([c.chunk_id for c in result.candidates], ["c0", "c1", "c2"])
        for c in result.candidates:
            self.assertIsNone(c.rerank_score)
            self.assertIsNone(c.pre_rerank_score)

    # -- Empty candidates --------------------------------------------------

    def test_empty_candidates_returns_empty(self):
        from app.retrieval.rerank import rerank_candidates

        config = self.make_config(enabled=True, top_k=3)

        # Provider that would raise if called
        self.provider._exception = RuntimeError("should not be called")

        result = rerank_candidates(self.query, [], config=config, provider=self.provider)

        self.assertEqual(result.status, "ok")
        self.assertEqual(result.candidates, [])

    # -- enabled=False -----------------------------------------------------

    def test_disabled_returns_original_order_with_disabled_status(self):
        from app.retrieval.rerank import rerank_candidates

        candidates = self.make_candidates(3)
        config = self.make_config(enabled=False, top_k=3)

        self.provider._exception = RuntimeError("should not be called")

        result = rerank_candidates(self.query, candidates, config=config, provider=self.provider)

        self.assertEqual(result.status, "disabled")
        self.assertEqual([c.chunk_id for c in result.candidates], ["c0", "c1", "c2"])
        for c in result.candidates:
            self.assertIsNone(c.rerank_score)
            self.assertIsNone(c.pre_rerank_score)

    # -- Hybrid integration pattern: top-K then combine tail ----------------

    def test_non_reranked_tail_combined_correctly(self):
        """Only top-K are reranked; the rest (beyond top_k) stay in original order."""
        from app.retrieval.rerank import rerank_candidates

        candidates = self.make_candidates(6)
        config = self.make_config(enabled=True, top_k=4)

        # Provider scores for the 4: [0.1, 0.9, 0.5, 0.7]
        self.provider._scores = [0.1, 0.9, 0.5, 0.7]
        result = rerank_candidates(self.query, candidates, config=config, provider=self.provider)

        self.assertEqual(result.status, "ok")

        # Reranked should be sorted by score descending
        # scores[0]=0.1 (c0), scores[1]=0.9 (c1), scores[2]=0.5 (c2), scores[3]=0.7 (c3)
        # sorted: c1(0.9), c3(0.7), c2(0.5), c0(0.1)
        self.assertEqual(result.candidates[0].chunk_id, "c1")
        self.assertEqual(result.candidates[1].chunk_id, "c3")
        self.assertEqual(result.candidates[2].chunk_id, "c2")
        self.assertEqual(result.candidates[3].chunk_id, "c0")
        # tail indices 4,5 unchanged
        self.assertEqual(result.candidates[4].chunk_id, "c4")
        self.assertEqual(result.candidates[5].chunk_id, "c5")


if __name__ == "__main__":
    unittest.main()
