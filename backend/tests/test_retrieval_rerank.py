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


if __name__ == "__main__":
    unittest.main()
