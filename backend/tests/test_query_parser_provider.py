"""Tests for TDD-03: QueryParserProvider interface + Mock provider.

Also tests for TDD-04: OpenAICompatibleQueryParserProvider (HTTP).
"""
from __future__ import annotations

import json
import unittest
from unittest.mock import MagicMock, patch

import httpx

from app.retrieval.query_parser import QueryParserError
from app.retrieval.query_parser_provider import (
    MockQueryParserProvider,
    OpenAICompatibleQueryParserProvider,
    QueryParserProvider,
)


class TestQueryParserProviderIsAbstract(unittest.TestCase):
    """Verify QueryParserProvider cannot be instantiated directly."""

    def test_cannot_instantiate_abc(self) -> None:
        with self.assertRaises(TypeError):
            QueryParserProvider()  # type: ignore[abstract]

    def test_abstract_methods_exist(self) -> None:
        self.assertTrue(hasattr(QueryParserProvider, "probe"))
        self.assertTrue(hasattr(QueryParserProvider, "parse"))
        self.assertTrue(hasattr(QueryParserProvider.probe, "__isabstractmethod__"))
        self.assertTrue(hasattr(QueryParserProvider.parse, "__isabstractmethod__"))


class TestMockQueryParserProviderConstruction(unittest.TestCase):
    """Verify MockQueryParserProvider instantiation."""

    def test_default_constructor(self) -> None:
        provider = MockQueryParserProvider()
        self.assertIsInstance(provider, QueryParserProvider)
        self.assertIsInstance(provider, MockQueryParserProvider)

    def test_constructor_with_responses(self) -> None:
        provider = MockQueryParserProvider(responses=[{"key": "val"}])
        self.assertIsInstance(provider, MockQueryParserProvider)

    def test_constructor_with_empty_list(self) -> None:
        provider = MockQueryParserProvider(responses=[])
        self.assertIsInstance(provider, MockQueryParserProvider)


class TestMockQueryParserProviderProbe(unittest.TestCase):
    """Mock is always healthy."""

    def test_probe_returns_true(self) -> None:
        provider = MockQueryParserProvider()
        self.assertTrue(provider.probe())

    def test_probe_always_true_regardless_of_state(self) -> None:
        provider = MockQueryParserProvider(responses=[Exception("fail")])
        self.assertTrue(provider.probe())


class TestMockQueryParserProviderParse(unittest.TestCase):
    """Verify parse behavior with queued responses."""

    def test_returns_dict_response(self) -> None:
        expected = {"semantic_query": "test", "overall_confidence": 0.9}
        provider = MockQueryParserProvider(responses=[expected])
        result = provider.parse(prompt="system prompt", query="user query", timeout=5.0)
        self.assertEqual(result, expected)

    def test_pops_responses_in_order(self) -> None:
        resp1 = {"seq": 1}
        resp2 = {"seq": 2}
        provider = MockQueryParserProvider(responses=[resp1, resp2])
        self.assertEqual(
            provider.parse(prompt="p", query="q", timeout=1.0), resp1
        )
        self.assertEqual(
            provider.parse(prompt="p", query="q", timeout=1.0), resp2
        )

    def test_raises_queued_exception(self) -> None:
        provider = MockQueryParserProvider(
            responses=[QueryParserError("llm output bad")]
        )
        with self.assertRaises(QueryParserError) as cm:
            provider.parse(prompt="p", query="q", timeout=1.0)
        self.assertEqual(str(cm.exception), "llm output bad")

    def test_raises_generic_exception(self) -> None:
        provider = MockQueryParserProvider(responses=[RuntimeError("network")])
        with self.assertRaises(RuntimeError) as cm:
            provider.parse(prompt="p", query="q", timeout=1.0)
        self.assertEqual(str(cm.exception), "network")

    def test_raises_query_parser_error_when_queue_empty(self) -> None:
        provider = MockQueryParserProvider()
        with self.assertRaises(QueryParserError):
            provider.parse(prompt="p", query="q", timeout=1.0)

    def test_raises_query_parser_error_after_all_responses_consumed(self) -> None:
        provider = MockQueryParserProvider(responses=[{"ok": True}])
        provider.parse(prompt="p", query="q", timeout=1.0)  # consume
        with self.assertRaises(QueryParserError):
            provider.parse(prompt="p", query="q", timeout=1.0)  # empty

    def test_timeout_is_keyword_only(self) -> None:
        """parse() requires timeout as a keyword argument (PEP 3102)."""
        provider = MockQueryParserProvider(responses=[{"ok": True}])
        with self.assertRaises(TypeError):
            provider.parse("prompt", "query", 5.0)  # positional timeout

    def test_positional_prompt_and_query_work(self) -> None:
        """prompt and query can be passed positionally; timeout must be keyword."""
        provider = MockQueryParserProvider(responses=[{"ok": True}])
        result = provider.parse("my prompt", "my query", timeout=3.0)
        self.assertEqual(result, {"ok": True})

    def test_prompt_and_query_passed_through(self) -> None:
        """Mock ignores prompt/query but signature accepts them."""
        provider = MockQueryParserProvider(responses=[{"result": "ok"}])
        result = provider.parse(
            prompt="you are a parser",
            query="find notes about AI",
            timeout=5.0,
        )
        self.assertEqual(result, {"result": "ok"})

    def test_response_queue_exhaustion_message(self) -> None:
        provider = MockQueryParserProvider(responses=[])
        with self.assertRaises(QueryParserError) as cm:
            provider.parse(prompt="p", query="q", timeout=1.0)
        self.assertIn("exhausted", str(cm.exception).lower())


class TestOpenAICompatibleQueryParserProviderConstruction(unittest.TestCase):
    """Verify OpenAICompatibleQueryParserProvider construction."""

    def test_constructor_defaults(self) -> None:
        provider = OpenAICompatibleQueryParserProvider(
            base_url="https://api.openai.com",
            api_key="sk-test",
            model="gpt-4o-mini",
        )
        self.assertIsInstance(provider, QueryParserProvider)
        self.assertIsInstance(provider, OpenAICompatibleQueryParserProvider)
        self.assertEqual(provider._base_url, "https://api.openai.com")
        self.assertEqual(provider._api_key, "sk-test")
        self.assertEqual(provider._model, "gpt-4o-mini")
        self.assertEqual(provider._temperature, 0.0)
        self.assertEqual(provider._timeout, 5.0)

    def test_constructor_explicit_params(self) -> None:
        provider = OpenAICompatibleQueryParserProvider(
            base_url="https://api.openai.com/",
            api_key="sk-test",
            model="gpt-4o-mini",
            temperature=0.7,
            timeout=10.0,
        )
        self.assertEqual(provider._temperature, 0.7)
        self.assertEqual(provider._timeout, 10.0)

    def test_base_url_strips_trailing_slash(self) -> None:
        provider = OpenAICompatibleQueryParserProvider(
            base_url="https://api.openai.com/",
            api_key="sk-test",
            model="gpt-4o-mini",
        )
        self.assertEqual(provider._base_url, "https://api.openai.com")


class TestOpenAICompatibleQueryParserProviderProbe(unittest.TestCase):
    """Verify probe() behaviour with mocked HTTP."""

    def test_probe_returns_true_on_success(self) -> None:
        provider = OpenAICompatibleQueryParserProvider(
            base_url="https://api.openai.com",
            api_key="sk-test",
            model="gpt-4o-mini",
        )
        with patch.object(httpx.Client, "post") as mock_post:
            mock_post.return_value = MagicMock(status_code=200)
            self.assertTrue(provider.probe())

    def test_probe_returns_true_on_http_error(self) -> None:
        """probe() checks reachability, so HTTP error still returns True."""
        provider = OpenAICompatibleQueryParserProvider(
            base_url="https://api.openai.com",
            api_key="sk-test",
            model="gpt-4o-mini",
        )
        with patch.object(httpx.Client, "post") as mock_post:
            mock_response = MagicMock()
            mock_response.status_code = 500
            mock_response.raise_for_status.side_effect = httpx.HTTPStatusError(
                "Internal Server Error",
                request=MagicMock(),
                response=mock_response,
            )
            mock_post.return_value = mock_response
            self.assertTrue(provider.probe())

    def test_probe_returns_false_on_timeout(self) -> None:
        provider = OpenAICompatibleQueryParserProvider(
            base_url="https://api.openai.com",
            api_key="sk-test",
            model="gpt-4o-mini",
        )
        with patch.object(httpx.Client, "post") as mock_post:
            mock_post.side_effect = httpx.TimeoutException("timeout")
            self.assertFalse(provider.probe())

    def test_probe_returns_false_on_connection_error(self) -> None:
        provider = OpenAICompatibleQueryParserProvider(
            base_url="https://api.openai.com",
            api_key="sk-test",
            model="gpt-4o-mini",
        )
        with patch.object(httpx.Client, "post") as mock_post:
            mock_post.side_effect = httpx.ConnectError("connection refused")
            self.assertFalse(provider.probe())

    def test_probe_uses_configured_timeout(self) -> None:
        """Verify probe respects the provider's configured timeout."""
        provider = OpenAICompatibleQueryParserProvider(
            base_url="https://api.openai.com",
            api_key="sk-test",
            model="gpt-4o-mini",
        )
        with patch.object(httpx.Client, "post") as mock_post:
            mock_post.return_value = MagicMock(status_code=200)
            provider.probe()
            _, kwargs = mock_post.call_args
            timeout = kwargs["timeout"]
            # Default is 5.0
            self.assertEqual(timeout.connect, 5.0)

    def test_probe_sends_minimal_ping_message(self) -> None:
        """Verify probe sends 'ping' as the user message."""
        provider = OpenAICompatibleQueryParserProvider(
            base_url="https://api.openai.com",
            api_key="sk-test",
            model="gpt-4o-mini",
        )
        with patch.object(httpx.Client, "post") as mock_post:
            mock_post.return_value = MagicMock(status_code=200)
            provider.probe()
            _, kwargs = mock_post.call_args
            messages = kwargs["json"]["messages"]
            self.assertEqual(len(messages), 1)
            self.assertEqual(messages[0]["role"], "user")
            self.assertEqual(messages[0]["content"], "ping")
            self.assertEqual(kwargs["json"]["max_tokens"], 10)


class TestOpenAICompatibleQueryParserProviderParse(unittest.TestCase):
    """Verify parse() behaviour with mocked HTTP."""

    def _make_provider(self) -> OpenAICompatibleQueryParserProvider:
        return OpenAICompatibleQueryParserProvider(
            base_url="https://api.openai.com",
            api_key="sk-test",
            model="gpt-4o-mini",
        )

    def _build_success_response(self, content: str) -> MagicMock:
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = {
            "choices": [{"message": {"content": content}}],
        }
        return resp

    def test_parse_returns_dict(self) -> None:
        provider = self._make_provider()
        payload = '{"semantic_query": "test", "overall_confidence": 0.9}'
        with patch.object(httpx.Client, "post") as mock_post:
            mock_post.return_value = self._build_success_response(payload)
            result = provider.parse(prompt="prompt", query="query", timeout=5.0)
        self.assertEqual(result, {"semantic_query": "test", "overall_confidence": 0.9})

    def test_parse_passes_correct_request_body(self) -> None:
        provider = self._make_provider()
        with patch.object(httpx.Client, "post") as mock_post:
            mock_post.return_value = self._build_success_response('{"ok": true}')
            provider.parse(prompt="system text", query="user query", timeout=5.0)

        _, kwargs = mock_post.call_args
        self.assertEqual(kwargs["json"]["model"], "gpt-4o-mini")
        self.assertEqual(kwargs["json"]["temperature"], 0.0)
        self.assertEqual(kwargs["json"]["response_format"], {"type": "json_object"})
        messages = kwargs["json"]["messages"]
        self.assertEqual(len(messages), 2)
        self.assertEqual(messages[0], {"role": "system", "content": "system text"})
        self.assertEqual(messages[1], {"role": "user", "content": "user query"})

    def test_parse_passes_authorization_header(self) -> None:
        provider = self._make_provider()
        with patch.object(httpx.Client, "post") as mock_post:
            mock_post.return_value = self._build_success_response('{"ok": true}')
            provider.parse(prompt="p", query="q", timeout=5.0)

        _, kwargs = mock_post.call_args
        self.assertEqual(
            kwargs["headers"]["Authorization"],
            "Bearer sk-test",
        )

    def test_parse_url_ends_with_v1_chat_completions(self) -> None:
        provider = self._make_provider()
        with patch.object(httpx.Client, "post") as mock_post:
            mock_post.return_value = self._build_success_response('{"ok": true}')
            provider.parse(prompt="p", query="q", timeout=5.0)

        url, _ = mock_post.call_args
        self.assertEqual(url[0], "https://api.openai.com/v1/chat/completions")

    def test_parse_raises_on_4xx(self) -> None:
        provider = self._make_provider()
        with patch.object(httpx.Client, "post") as mock_post:
            mock_response = MagicMock()
            mock_response.status_code = 400
            mock_response.raise_for_status.side_effect = httpx.HTTPStatusError(
                "Bad Request",
                request=MagicMock(),
                response=mock_response,
            )
            mock_post.return_value = mock_response
            with self.assertRaises(QueryParserError) as cm:
                provider.parse(prompt="p", query="q", timeout=5.0)
        self.assertIn("provider http 400", str(cm.exception))

    def test_parse_raises_on_5xx(self) -> None:
        provider = self._make_provider()
        with patch.object(httpx.Client, "post") as mock_post:
            mock_response = MagicMock()
            mock_response.status_code = 500
            mock_response.raise_for_status.side_effect = httpx.HTTPStatusError(
                "Internal Server Error",
                request=MagicMock(),
                response=mock_response,
            )
            mock_post.return_value = mock_response
            with self.assertRaises(QueryParserError) as cm:
                provider.parse(prompt="p", query="q", timeout=5.0)
        self.assertIn("provider http 500", str(cm.exception))

    def test_parse_raises_on_timeout(self) -> None:
        provider = self._make_provider()
        with patch.object(httpx.Client, "post") as mock_post:
            mock_post.side_effect = httpx.TimeoutException("timeout")
            with self.assertRaises(QueryParserError) as cm:
                provider.parse(prompt="p", query="q", timeout=5.0)
        self.assertEqual(str(cm.exception), "timeout")

    def test_parse_raises_on_request_error(self) -> None:
        provider = self._make_provider()
        with patch.object(httpx.Client, "post") as mock_post:
            mock_post.side_effect = httpx.ConnectError("connection refused")
            with self.assertRaises(QueryParserError) as cm:
                provider.parse(prompt="p", query="q", timeout=5.0)
        self.assertEqual(str(cm.exception), "provider request error")

    def test_parse_raises_on_json_decode_failure_in_content(self) -> None:
        provider = self._make_provider()
        with patch.object(httpx.Client, "post") as mock_post:
            mock_post.return_value = self._build_success_response(
                "not valid json object"
            )
            with self.assertRaises(QueryParserError) as cm:
                provider.parse(prompt="p", query="q", timeout=5.0)
        self.assertEqual(str(cm.exception), "json decode failed")

    def test_parse_raises_on_missing_choices_key(self) -> None:
        provider = self._make_provider()
        with patch.object(httpx.Client, "post") as mock_post:
            mock_response = MagicMock()
            mock_response.status_code = 200
            mock_response.json.return_value = {"wrong": "structure"}
            mock_post.return_value = mock_response
            with self.assertRaises(QueryParserError) as cm:
                provider.parse(prompt="p", query="q", timeout=5.0)
        self.assertEqual(str(cm.exception), "json decode failed")

    def test_parse_forwards_timeout_to_httpx(self) -> None:
        provider = self._make_provider()
        with patch.object(httpx.Client, "post") as mock_post:
            mock_post.return_value = self._build_success_response('{"ok": true}')
            provider.parse(prompt="p", query="q", timeout=7.5)

        _, kwargs = mock_post.call_args
        self.assertEqual(kwargs["timeout"].connect, 7.5)
