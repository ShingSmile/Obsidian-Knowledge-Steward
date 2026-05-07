from __future__ import annotations

import os

# Guard: never trigger real HF model downloads in tests, even if monkeypatch leaks.
os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")
os.environ.setdefault("HF_HUB_OFFLINE", "1")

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
        self.assertEqual(config.model, "BAAI/bge-reranker-v2-m3")
        self.assertEqual(config.top_k, 50)
        self.assertEqual(config.request_timeout_seconds, 8.0)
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

    def test_max_length_default_is_1024(self):
        config = RerankConfig()
        self.assertEqual(config.max_length, 1024)

    def test_max_length_must_be_positive(self):
        from pydantic import ValidationError
        with self.assertRaises(ValidationError):
            RerankConfig(max_length=0)
        with self.assertRaises(ValidationError):
            RerankConfig(max_length=-1)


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

    # -- top_k = 0 (dead branch removed — pydantic gt=0 blocks it) ------------

    def test_top_k_zero_beyond_pydantic_returns_failed(self):
        from types import SimpleNamespace
        from app.retrieval.rerank import rerank_candidates

        candidates = self.make_candidates(3)
        # RerankConfig enforces gt(0) on top_k so we use a duck-typed config
        config = SimpleNamespace(enabled=True, top_k=0, max_length=1024)

        result = rerank_candidates(self.query, candidates, config=config, provider=self.provider)

        self.assertEqual(result.status, "failed")
        # Original order preserved despite failure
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


# =============================================================================
# TDD-05: HuggingFaceRerankProvider (monkeypatched, no actual model download)
# =============================================================================


class HuggingFaceRerankProviderTest(unittest.TestCase):
    """HuggingFaceRerankProvider uses monkeypatch — never downloads a real model."""

    def setUp(self):
        from app.retrieval.rerank import HuggingFaceRerankProvider

        # Reset the module-level cache so tests are isolated
        HuggingFaceRerankProvider._model = None

    def tearDown(self):
        from app.retrieval.rerank import HuggingFaceRerankProvider

        HuggingFaceRerankProvider._model = None

    # -- probe() tests ----------------------------------------------------

    def _make_fake_flagembedding(self, flag_reranker_cls=None):
        """Build a mock 'FlagEmbedding' module suitable for sys.modules injection."""
        fake = mock.MagicMock()
        if flag_reranker_cls is not None:
            fake.FlagReranker = flag_reranker_cls
        return fake

    def test_probe_returns_true_when_flagembedding_is_importable(self):
        """Simulate FlagEmbedding being available via sys.modules injection."""
        from app.retrieval.rerank import HuggingFaceRerankProvider

        fake_fem = self._make_fake_flagembedding()
        with mock.patch.dict("sys.modules", {"FlagEmbedding": fake_fem}):
            provider = HuggingFaceRerankProvider()
            result = provider.probe()
            self.assertTrue(result)

    def test_probe_returns_false_when_flagembedding_is_missing(self):
        """probe() returns False when ImportError is raised."""
        from app.retrieval.rerank import HuggingFaceRerankProvider

        provider = HuggingFaceRerankProvider()
        with mock.patch.dict("sys.modules", {"FlagEmbedding": None}):
            self.assertFalse(provider.probe())

    def test_probe_does_not_load_model(self):
        """probe() only checks import, never instantiates FlagReranker."""
        from app.retrieval.rerank import HuggingFaceRerankProvider

        fake_fem = self._make_fake_flagembedding()
        # Explicitly register FlagReranker so we can assert on it
        fake_fem.FlagReranker = mock.MagicMock()

        with mock.patch.dict("sys.modules", {"FlagEmbedding": fake_fem}):
            provider = HuggingFaceRerankProvider()
            result = provider.probe()
            self.assertTrue(result)  # import succeeds
            fake_fem.FlagReranker.assert_not_called()  # but model never loaded

    # -- score() tests ----------------------------------------------------

    def test_score_uses_compute_score_with_normalize(self):
        """score() calls FlagReranker.compute_score with pairs and normalize=True."""
        from app.retrieval.rerank import HuggingFaceRerankProvider

        mock_reranker = mock.MagicMock()
        mock_reranker.compute_score.return_value = [0.95, 0.87, 0.62]
        fake_fem = self._make_fake_flagembedding(
            flag_reranker_cls=mock.MagicMock(return_value=mock_reranker)
        )

        with mock.patch.dict("sys.modules", {"FlagEmbedding": fake_fem}):
            provider = HuggingFaceRerankProvider()
            scores = provider.score("my query", ["doc a", "doc b", "doc c"])

        self.assertEqual(scores, [0.95, 0.87, 0.62])
        mock_reranker.compute_score.assert_called_once_with(
            [["my query", "doc a"], ["my query", "doc b"], ["my query", "doc c"]],
            normalize=True,
        )

    def test_score_single_document(self):
        """score() works with a single document."""
        from app.retrieval.rerank import HuggingFaceRerankProvider

        mock_reranker = mock.MagicMock()
        mock_reranker.compute_score.return_value = [0.42]
        fake_fem = self._make_fake_flagembedding(
            flag_reranker_cls=mock.MagicMock(return_value=mock_reranker)
        )

        with mock.patch.dict("sys.modules", {"FlagEmbedding": fake_fem}):
            provider = HuggingFaceRerankProvider()
            scores = provider.score("q", ["only doc"])

        self.assertEqual(scores, [0.42])

    # -- Lazy-load tests --------------------------------------------------

    def test_model_is_not_loaded_on_init(self):
        """FlagReranker constructor is NOT called during __init__."""
        from app.retrieval.rerank import HuggingFaceRerankProvider

        HuggingFaceRerankProvider._model = None
        provider = HuggingFaceRerankProvider()
        self.assertIsNone(HuggingFaceRerankProvider._model)

    def test_model_is_loaded_on_first_score_call(self):
        """FlagReranker constructor is called lazily on first score()."""
        from app.retrieval.rerank import HuggingFaceRerankProvider

        mock_reranker = mock.MagicMock()
        mock_reranker.compute_score.return_value = [0.9]
        fake_fem = self._make_fake_flagembedding(
            flag_reranker_cls=mock.MagicMock(return_value=mock_reranker)
        )

        with mock.patch.dict("sys.modules", {"FlagEmbedding": fake_fem}):
            provider = HuggingFaceRerankProvider()
            self.assertIsNone(HuggingFaceRerankProvider._model)

            provider.score("q", ["d1"])
            self.assertIsNotNone(HuggingFaceRerankProvider._model)

    def test_model_is_cached_across_calls(self):
        """FlagReranker is instantiated only once (module-level cache)."""
        from app.retrieval.rerank import HuggingFaceRerankProvider

        mock_reranker = mock.MagicMock()
        mock_reranker.compute_score.return_value = [0.9]
        fake_fem = self._make_fake_flagembedding(
            flag_reranker_cls=mock.MagicMock(return_value=mock_reranker)
        )

        with mock.patch.dict("sys.modules", {"FlagEmbedding": fake_fem}):
            provider = HuggingFaceRerankProvider()
            provider.score("q1", ["d1"])
            provider.score("q2", ["d2"])
            provider.score("q3", ["d3"])

            # FlagReranker should only be constructed once
            fake_fem.FlagReranker.assert_called_once()

    def test_cache_is_class_level(self):
        """Two instances share the same cached model."""
        from app.retrieval.rerank import HuggingFaceRerankProvider

        mock_reranker = mock.MagicMock()
        mock_reranker.compute_score.return_value = [0.5]
        fake_fem = self._make_fake_flagembedding(
            flag_reranker_cls=mock.MagicMock(return_value=mock_reranker)
        )

        with mock.patch.dict("sys.modules", {"FlagEmbedding": fake_fem}):
            p1 = HuggingFaceRerankProvider()
            p1.score("q", ["d1"])
            fake_fem.FlagReranker.assert_called_once()

            p2 = HuggingFaceRerankProvider()
            p2.score("q2", ["d2"])
            fake_fem.FlagReranker.assert_called_once()  # still just one

    # -- is RerankProvider subclass ---------------------------------------

    def test_is_rerank_provider_subclass(self):
        from app.retrieval.rerank import HuggingFaceRerankProvider, RerankProvider

        self.assertTrue(issubclass(HuggingFaceRerankProvider, RerankProvider))


# =============================================================================
# TASK-075-F01: _build_rerank_documents
# =============================================================================


def _make_candidate(
    text: str,
    heading_path: str | None = None,
    local_heading_path: str | None = None,
) -> RetrievedChunkCandidate:
    return RetrievedChunkCandidate(
        chunk_id="c1",
        note_id="n1",
        path="x.md",
        title="t",
        heading_path=heading_path,
        local_heading_path=local_heading_path,
        note_type="generic_note",
        template_family="generic",
        source_mtime_ns=0,
        start_line=1,
        end_line=2,
        score=0.5,
        snippet="",
        text=text,
    )


class BuildRerankDocumentsTests(unittest.TestCase):
    """_build_rerank_documents: heading-aware document construction."""

    def test_appends_heading_path_when_present(self):
        from app.retrieval.rerank import _build_rerank_documents

        cand = _make_candidate(text="body", heading_path="A > B")
        self.assertEqual(_build_rerank_documents([cand]), ["A > B\n\nbody"])

    def test_local_heading_path_takes_priority_over_heading_path(self):
        from app.retrieval.rerank import _build_rerank_documents

        cand = _make_candidate(text="body", heading_path="A > B", local_heading_path="A > B > C")
        self.assertEqual(_build_rerank_documents([cand]), ["A > B > C\n\nbody"])

    def test_falls_back_to_text_when_no_heading(self):
        from app.retrieval.rerank import _build_rerank_documents

        cand = _make_candidate(text="body", heading_path=None, local_heading_path=None)
        self.assertEqual(_build_rerank_documents([cand]), ["body"])

    def test_empty_string_heading_treated_as_missing(self):
        from app.retrieval.rerank import _build_rerank_documents

        cand = _make_candidate(text="body", heading_path="", local_heading_path="")
        self.assertEqual(_build_rerank_documents([cand]), ["body"])

    def test_handles_multiple_candidates_in_order(self):
        from app.retrieval.rerank import _build_rerank_documents

        c1 = _make_candidate(text="b1", heading_path="H1")
        c2 = _make_candidate(text="b2", heading_path=None)
        c3 = _make_candidate(text="b3", local_heading_path="H3")
        self.assertEqual(
            _build_rerank_documents([c1, c2, c3]),
            ["H1\n\nb1", "b2", "H3\n\nb3"],
        )

    def test_empty_candidates_returns_empty_list(self):
        from app.retrieval.rerank import _build_rerank_documents

        self.assertEqual(_build_rerank_documents([]), [])


# =============================================================================
# TASK-075-F02: max_length truncation + truncation count
# =============================================================================


class TruncateDocumentsTests(unittest.TestCase):
    """_truncate_documents: char-level truncation before cross-encoder."""

    def test_no_truncation_when_under_threshold(self):
        from app.retrieval.rerank import _truncate_documents

        docs = ["short", "also short"]
        result, count = _truncate_documents(docs, max_length=1024)
        self.assertEqual(result, docs)
        self.assertEqual(count, 0)

    def test_truncates_when_over_threshold(self):
        from app.retrieval.rerank import _truncate_documents

        long = "x" * 5000  # max_length=1024 -> threshold = 4096 chars
        result, count = _truncate_documents([long], max_length=1024)
        self.assertEqual(len(result[0]), 4096)
        self.assertEqual(count, 1)

    def test_counts_each_truncated_doc(self):
        from app.retrieval.rerank import _truncate_documents

        docs = ["x" * 5000, "short", "y" * 9000]
        result, count = _truncate_documents(docs, max_length=1024)
        self.assertEqual(len(result[0]), 4096)
        self.assertEqual(result[1], "short")
        self.assertEqual(len(result[2]), 4096)
        self.assertEqual(count, 2)

    def test_max_length_scales_threshold(self):
        from app.retrieval.rerank import _truncate_documents

        long = "x" * 3000
        result_512, count_512 = _truncate_documents([long], max_length=512)
        result_1024, count_1024 = _truncate_documents([long], max_length=1024)
        self.assertEqual(len(result_512[0]), 2048)
        self.assertEqual(count_512, 1)
        self.assertEqual(result_1024[0], long)
        self.assertEqual(count_1024, 0)


class RerankCandidatesTruncationTests(unittest.TestCase):
    """rerank_candidates: truncation_count populated via RerankResult."""

    def test_rerank_result_carries_truncation_count(self):
        from app.retrieval.rerank import rerank_candidates
        from app.retrieval.rerank import MockRerankProvider
        from app.config import RerankConfig

        long_text = "x" * 5000
        cand = _make_candidate(text=long_text, heading_path=None)
        provider = MockRerankProvider(scores=[0.9])
        config = RerankConfig(enabled=True, max_length=1024)
        result = rerank_candidates("q", [cand], config=config, provider=provider)
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.truncation_count, 1)


# =============================================================================
# TASK-075-F03: HF provider use_fp16
# =============================================================================


class HuggingFaceRerankProviderFp16Tests(unittest.TestCase):
    """HuggingFaceRerankProvider use_fp16 parameter."""

    def setUp(self):
        from app.retrieval.rerank import HuggingFaceRerankProvider

        HuggingFaceRerankProvider._model = None

    def tearDown(self):
        from app.retrieval.rerank import HuggingFaceRerankProvider

        HuggingFaceRerankProvider._model = None

    def test_use_fp16_true_passed_to_flag_reranker(self):
        from app.retrieval.rerank import HuggingFaceRerankProvider

        captured = {}

        class FakeFlagReranker:
            def __init__(self, model_name, use_fp16=False):
                captured["model_name"] = model_name
                captured["use_fp16"] = use_fp16

            def compute_score(self, pairs, normalize=True):
                return [0.5] * len(pairs)

        with mock.patch.dict("sys.modules", {"FlagEmbedding": mock.MagicMock(FlagReranker=FakeFlagReranker)}):
            provider = HuggingFaceRerankProvider(model_name="BAAI/bge-reranker-v2-m3", use_fp16=True)
            provider.score("q", ["d1"])

        self.assertEqual(captured["model_name"], "BAAI/bge-reranker-v2-m3")
        self.assertTrue(captured["use_fp16"])

    def test_use_fp16_false_passed_to_flag_reranker(self):
        from app.retrieval.rerank import HuggingFaceRerankProvider

        captured = {}

        class FakeFlagReranker:
            def __init__(self, model_name, use_fp16=False):
                captured["model_name"] = model_name
                captured["use_fp16"] = use_fp16

            def compute_score(self, pairs, normalize=True):
                return [0.5] * len(pairs)

        with mock.patch.dict("sys.modules", {"FlagEmbedding": mock.MagicMock(FlagReranker=FakeFlagReranker)}):
            provider = HuggingFaceRerankProvider(model_name="BAAI/bge-reranker-v2-m3", use_fp16=False)
            provider.score("q", ["d1"])

        self.assertEqual(captured["use_fp16"], False)

    def test_use_fp16_defaults_to_false(self):
        from app.retrieval.rerank import HuggingFaceRerankProvider

        provider = HuggingFaceRerankProvider(model_name="BAAI/bge-reranker-v2-m3")
        self.assertFalse(provider._use_fp16)  # noqa: SLF001


# =============================================================================
# TASK-075-F04: model_name public property
# =============================================================================


class HuggingFaceRerankProviderApiTests(unittest.TestCase):
    """HuggingFaceRerankProvider public API surface."""

    def test_model_name_is_public_property(self):
        from app.retrieval.rerank import HuggingFaceRerankProvider

        provider = HuggingFaceRerankProvider(model_name="custom/model-x")
        self.assertEqual(provider.model_name, "custom/model-x")

    def test_model_name_property_is_read_only(self):
        from app.retrieval.rerank import HuggingFaceRerankProvider

        provider = HuggingFaceRerankProvider(model_name="m")
        with self.assertRaises(AttributeError):
            provider.model_name = "other"  # noqa


if __name__ == "__main__":
    unittest.main()
