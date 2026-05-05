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


if __name__ == "__main__":
    unittest.main()
