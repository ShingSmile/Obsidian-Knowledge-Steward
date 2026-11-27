"""Tests for T03: the chat-completions client (backend/app/relations/llm.py).

Mirrors the urllib-mocking style of
``test_ask_answer_benchmark_judge.py``: ``urllib.request.urlopen`` is
always mocked (no test here ever touches the network), using a small
``_Response`` context-manager fake for success responses, and real
``urllib.error.HTTPError`` / builtin ``TimeoutError`` instances as
``side_effect`` entries for failures. ``time.sleep`` is mocked out so the
retry/backoff tests run instantly.
"""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock
from urllib import error as urllib_error

from app.relations.ledger import Ledger
from app.relations.llm import ChatModelConfig, ChatResult, chat, load_chat_config
from app.relations import llm as llm_module


def _success_payload(
    *,
    content: str = "ok",
    prompt_tokens: int = 100,
    completion_tokens: int = 20,
    finish_reason: str = "stop",
    usage_extra: dict[str, object] | None = None,
    include_usage: bool = True,
) -> bytes:
    body: dict[str, object] = {
        "choices": [
            {
                "message": {"role": "assistant", "content": content},
                "finish_reason": finish_reason,
            }
        ],
    }
    if include_usage:
        usage: dict[str, object] = {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
        }
        if usage_extra:
            usage.update(usage_extra)
        body["usage"] = usage
    return json.dumps(body, ensure_ascii=False).encode("utf-8")


class _Response:
    """Fakes the context manager ``urllib.request.urlopen()`` returns."""

    def __init__(self, payload: bytes) -> None:
        self._payload = payload

    def __enter__(self) -> "_Response":
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def read(self) -> bytes:
        return self._payload


def _config(**overrides: object) -> ChatModelConfig:
    defaults: dict[str, object] = {
        "provider": "deepseek",
        "base_url": "https://api.deepseek.com",
        "api_key": "sk-test",
        "model": "deepseek-flash",
    }
    defaults.update(overrides)
    return ChatModelConfig(**defaults)  # type: ignore[arg-type]


def _http_error(code: int, msg: str = "error") -> urllib_error.HTTPError:
    return urllib_error.HTTPError(
        url="https://api.deepseek.com/v1/chat/completions",
        code=code,
        msg=msg,
        hdrs=None,
        fp=None,
    )


def _call_chat(*, config: ChatModelConfig, ledger: Ledger, messages: list[dict[str, object]] | None = None) -> ChatResult:
    return chat(
        messages or [{"role": "user", "content": "hi"}],
        config=config,
        ledger=ledger,
        run_id="r1",
        system="B",
        new_note_key="note-1",
        prompt_version="v1",
    )


class BuildChatCompletionsUrlTests(unittest.TestCase):
    """The base_url -> chat/completions URL rule's three cases (task card:
    "单测覆盖这三种")."""

    def test_base_url_already_ending_in_chat_completions_is_used_as_is(self) -> None:
        self.assertEqual(
            llm_module._build_chat_completions_url("https://judge.example/chat/completions"),
            "https://judge.example/chat/completions",
        )

    def test_base_url_ending_in_v1_gets_chat_completions_appended(self) -> None:
        self.assertEqual(
            llm_module._build_chat_completions_url("https://api.deepseek.com/v1"),
            "https://api.deepseek.com/v1/chat/completions",
        )

    def test_base_url_ending_in_versioned_path_like_volcano_ark_gets_chat_completions_appended(self) -> None:
        self.assertEqual(
            llm_module._build_chat_completions_url("https://ark.cn-beijing.volces.com/api/v3"),
            "https://ark.cn-beijing.volces.com/api/v3/chat/completions",
        )

    def test_bare_base_url_gets_v1_chat_completions_appended(self) -> None:
        self.assertEqual(
            llm_module._build_chat_completions_url("https://api.deepseek.com"),
            "https://api.deepseek.com/v1/chat/completions",
        )

    def test_trailing_slash_is_stripped_before_matching(self) -> None:
        self.assertEqual(
            llm_module._build_chat_completions_url("https://api.deepseek.com/v1/"),
            "https://api.deepseek.com/v1/chat/completions",
        )


class LoadChatConfigTests(unittest.TestCase):
    def test_reads_ks_relation_vars(self) -> None:
        env = {
            "KS_RELATION_PROVIDER": "deepseek",
            "KS_RELATION_BASE_URL": "https://api.deepseek.com",
            "KS_RELATION_API_KEY": "sk-relation",
            "KS_RELATION_MODEL": "deepseek-flash",
        }
        config = load_chat_config(env)
        self.assertEqual(config.provider, "deepseek")
        self.assertEqual(config.base_url, "https://api.deepseek.com")
        self.assertEqual(config.api_key, "sk-relation")
        self.assertEqual(config.model, "deepseek-flash")

    def test_falls_back_to_ks_cloud_vars_when_relation_vars_are_unset(self) -> None:
        env = {
            "KS_CLOUD_PROVIDER_NAME": "cloud-provider",
            "KS_CLOUD_BASE_URL": "https://cloud.example",
            "KS_CLOUD_API_KEY": "sk-cloud",
            "KS_CLOUD_CHAT_MODEL": "cloud-model",
        }
        config = load_chat_config(env)
        self.assertEqual(config.provider, "cloud-provider")
        self.assertEqual(config.base_url, "https://cloud.example")
        self.assertEqual(config.api_key, "sk-cloud")
        self.assertEqual(config.model, "cloud-model")

    def test_relation_vars_take_precedence_over_cloud_vars(self) -> None:
        env = {
            "KS_RELATION_BASE_URL": "https://relation.example",
            "KS_CLOUD_BASE_URL": "https://cloud.example",
        }
        config = load_chat_config(env)
        self.assertEqual(config.base_url, "https://relation.example")

    def test_missing_everything_yields_empty_strings_not_a_crash(self) -> None:
        config = load_chat_config({})
        self.assertEqual(config.provider, "")
        self.assertEqual(config.base_url, "")
        self.assertEqual(config.api_key, "")
        self.assertEqual(config.model, "")

    def test_defaults_match_task_card(self) -> None:
        config = load_chat_config({})
        self.assertEqual(config.timeout_s, 120)
        self.assertEqual(config.max_retries, 2)
        self.assertTrue(config.json_mode)
        self.assertEqual(config.max_tokens, 8000)
        self.assertEqual(config.temperature, 0.0)


class ChatUsageParsingTests(unittest.TestCase):
    """Acceptance points 1 and 2: both usage shapes, and usage_missing."""

    def test_openai_style_cached_tokens_are_read_from_prompt_tokens_details(self) -> None:
        payload = _success_payload(
            prompt_tokens=1000,
            completion_tokens=50,
            usage_extra={"prompt_tokens_details": {"cached_tokens": 400}},
        )
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Ledger(Path(tmp) / "ledger.jsonl")
            with mock.patch("app.relations.llm.urllib_request.urlopen", return_value=_Response(payload)):
                result = _call_chat(config=_config(), ledger=ledger)

        self.assertIsInstance(result, ChatResult)
        self.assertEqual(result.usage.status, "ok")
        self.assertEqual(result.usage.input_tokens, 1000)
        self.assertEqual(result.usage.cached_input_tokens, 400)
        self.assertEqual(result.usage.output_tokens, 50)
        self.assertNotIn("usage_missing", result.usage.flags)

    def test_deepseek_style_cached_tokens_are_read_from_prompt_cache_hit_tokens(self) -> None:
        # Real deepseek-flash responses (2026-11-26 smoke test) carry both
        # the DeepSeek-native fields *and* the OpenAI-shaped mirror with a
        # matching value; prompt_cache_hit_tokens must win either way.
        payload = _success_payload(
            prompt_tokens=1000,
            completion_tokens=50,
            usage_extra={
                "prompt_cache_hit_tokens": 300,
                "prompt_cache_miss_tokens": 700,
                "prompt_tokens_details": {"cached_tokens": 300},
                "completion_tokens_details": {"reasoning_tokens": 35},
            },
        )
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Ledger(Path(tmp) / "ledger.jsonl")
            with mock.patch("app.relations.llm.urllib_request.urlopen", return_value=_Response(payload)):
                result = _call_chat(config=_config(), ledger=ledger)

        self.assertEqual(result.usage.input_tokens, 1000)
        self.assertEqual(result.usage.cached_input_tokens, 300)
        # output_tokens is completion_tokens as-is: reasoning_tokens is
        # already included in it, there is no separate field to add.
        self.assertEqual(result.usage.output_tokens, 50)

    def test_deepseek_style_wins_even_when_it_disagrees_with_openai_shaped_mirror(self) -> None:
        """Documents the precedence choice: prompt_cache_hit_tokens, when present,
        is read before prompt_tokens_details.cached_tokens -- not merged/averaged."""
        payload = _success_payload(
            usage_extra={
                "prompt_cache_hit_tokens": 111,
                "prompt_tokens_details": {"cached_tokens": 999},
            },
        )
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Ledger(Path(tmp) / "ledger.jsonl")
            with mock.patch("app.relations.llm.urllib_request.urlopen", return_value=_Response(payload)):
                result = _call_chat(config=_config(), ledger=ledger)

        self.assertEqual(result.usage.cached_input_tokens, 111)

    def test_missing_usage_records_zero_tokens_and_usage_missing_flag(self) -> None:
        payload = _success_payload(include_usage=False)
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Ledger(Path(tmp) / "ledger.jsonl")
            with mock.patch("app.relations.llm.urllib_request.urlopen", return_value=_Response(payload)):
                result = _call_chat(config=_config(), ledger=ledger)

        self.assertEqual(result.usage.input_tokens, 0)
        self.assertEqual(result.usage.cached_input_tokens, 0)
        self.assertEqual(result.usage.output_tokens, 0)
        self.assertIn("usage_missing", result.usage.flags)
        # A missing usage block is not itself a call failure: the HTTP
        # attempt succeeded and produced a usable response.
        self.assertEqual(result.usage.status, "ok")

    def test_finish_reason_length_adds_truncated_flag(self) -> None:
        payload = _success_payload(finish_reason="length")
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Ledger(Path(tmp) / "ledger.jsonl")
            with mock.patch("app.relations.llm.urllib_request.urlopen", return_value=_Response(payload)):
                result = _call_chat(config=_config(), ledger=ledger)

        self.assertIn("truncated", result.usage.flags)

    def test_finish_reason_stop_does_not_add_truncated_flag(self) -> None:
        payload = _success_payload(finish_reason="stop")
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Ledger(Path(tmp) / "ledger.jsonl")
            with mock.patch("app.relations.llm.urllib_request.urlopen", return_value=_Response(payload)):
                result = _call_chat(config=_config(), ledger=ledger)

        self.assertNotIn("truncated", result.usage.flags)


class ChatRetryTests(unittest.TestCase):
    """Acceptance point 3: 429/5xx/timeout retry; ok/failed outcomes;
    every HTTP attempt is appended to the ledger."""

    def test_429_then_success_retries_once_and_records_both_attempts(self) -> None:
        success = _Response(_success_payload(prompt_tokens=10, completion_tokens=5))
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Ledger(Path(tmp) / "ledger.jsonl")
            with (
                mock.patch(
                    "app.relations.llm.urllib_request.urlopen",
                    side_effect=[_http_error(429), success],
                ) as mock_urlopen,
                mock.patch("app.relations.llm.time.sleep") as mock_sleep,
            ):
                result = _call_chat(config=_config(max_retries=2), ledger=ledger)

            self.assertEqual(mock_urlopen.call_count, 2)
            mock_sleep.assert_called_once_with(1.0)
            self.assertEqual(result.usage.status, "ok")
            self.assertEqual(result.usage.input_tokens, 10)
            records = ledger.records()
            self.assertEqual(len(records), 2)
            self.assertEqual(records[0].status, "failed")
            self.assertEqual(records[1].status, "ok")
            self.assertNotEqual(records[0].call_id, records[1].call_id)

    def test_timeout_then_success_retries(self) -> None:
        success = _Response(_success_payload())
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Ledger(Path(tmp) / "ledger.jsonl")
            with (
                mock.patch(
                    "app.relations.llm.urllib_request.urlopen",
                    side_effect=[TimeoutError("timed out"), success],
                ),
                mock.patch("app.relations.llm.time.sleep"),
            ):
                result = _call_chat(config=_config(), ledger=ledger)

            self.assertEqual(result.usage.status, "ok")
            records = ledger.records()
            self.assertEqual(len(records), 2)
            self.assertEqual(records[0].error, "timed out")

    def test_5xx_exhausting_all_retries_records_failed_and_every_attempt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Ledger(Path(tmp) / "ledger.jsonl")
            with (
                mock.patch(
                    "app.relations.llm.urllib_request.urlopen",
                    side_effect=[_http_error(500), _http_error(503), _http_error(500)],
                ) as mock_urlopen,
                mock.patch("app.relations.llm.time.sleep") as mock_sleep,
            ):
                result = _call_chat(config=_config(max_retries=2), ledger=ledger)

            self.assertEqual(mock_urlopen.call_count, 3)
            self.assertEqual(mock_sleep.call_count, 2)
            mock_sleep.assert_has_calls([mock.call(1.0), mock.call(2.0)])
            self.assertEqual(result.usage.status, "failed")
            self.assertIsNone(result.text)
            records = ledger.records()
            self.assertEqual(len(records), 3)
            self.assertTrue(all(record.status == "failed" for record in records))

    def test_non_retryable_4xx_fails_immediately_without_retry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Ledger(Path(tmp) / "ledger.jsonl")
            with (
                mock.patch(
                    "app.relations.llm.urllib_request.urlopen",
                    side_effect=[_http_error(400)],
                ) as mock_urlopen,
                mock.patch("app.relations.llm.time.sleep") as mock_sleep,
            ):
                result = _call_chat(config=_config(max_retries=2), ledger=ledger)

            self.assertEqual(mock_urlopen.call_count, 1)
            mock_sleep.assert_not_called()
            self.assertEqual(result.usage.status, "failed")
            self.assertEqual(len(ledger.records()), 1)

    def test_urlerror_with_non_timeout_reason_is_not_retried(self) -> None:
        """Documents the retry boundary: a bare connection-level URLError
        (e.g. DNS failure) is not one of "429 / 5xx / 超时" unless its
        .reason is itself a timeout, so it fails immediately."""
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Ledger(Path(tmp) / "ledger.jsonl")
            with (
                mock.patch(
                    "app.relations.llm.urllib_request.urlopen",
                    side_effect=[urllib_error.URLError("name or service not known")],
                ) as mock_urlopen,
                mock.patch("app.relations.llm.time.sleep") as mock_sleep,
            ):
                result = _call_chat(config=_config(max_retries=2), ledger=ledger)

        self.assertEqual(mock_urlopen.call_count, 1)
        mock_sleep.assert_not_called()
        self.assertEqual(result.usage.status, "failed")

    def test_max_retries_zero_makes_exactly_one_attempt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Ledger(Path(tmp) / "ledger.jsonl")
            with (
                mock.patch(
                    "app.relations.llm.urllib_request.urlopen",
                    side_effect=[_http_error(503)],
                ) as mock_urlopen,
                mock.patch("app.relations.llm.time.sleep") as mock_sleep,
            ):
                result = _call_chat(config=_config(max_retries=0), ledger=ledger)

        self.assertEqual(mock_urlopen.call_count, 1)
        mock_sleep.assert_not_called()
        self.assertEqual(result.usage.status, "failed")


class ChatPayloadTests(unittest.TestCase):
    """The call shape the task card's "拟议变化" describes: model/temperature/
    max_tokens/response_format/Authorization header."""

    def test_default_payload_and_headers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Ledger(Path(tmp) / "ledger.jsonl")
            with mock.patch(
                "app.relations.llm.urllib_request.urlopen",
                return_value=_Response(_success_payload()),
            ) as mock_urlopen:
                _call_chat(config=_config(), ledger=ledger, messages=[{"role": "user", "content": "hi"}])

        request = mock_urlopen.call_args.args[0]
        sent_payload = json.loads(request.data.decode("utf-8"))
        self.assertEqual(sent_payload["model"], "deepseek-flash")
        self.assertEqual(sent_payload["temperature"], 0.0)
        self.assertEqual(sent_payload["max_tokens"], 8000)
        self.assertEqual(sent_payload["messages"], [{"role": "user", "content": "hi"}])
        self.assertEqual(sent_payload["response_format"], {"type": "json_object"})
        self.assertEqual(request.get_header("Content-type"), "application/json")
        self.assertEqual(request.get_header("Authorization"), "Bearer sk-test")
        self.assertEqual(request.full_url, "https://api.deepseek.com/v1/chat/completions")

    def test_json_mode_false_omits_response_format(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Ledger(Path(tmp) / "ledger.jsonl")
            with mock.patch(
                "app.relations.llm.urllib_request.urlopen",
                return_value=_Response(_success_payload()),
            ) as mock_urlopen:
                _call_chat(config=_config(json_mode=False), ledger=ledger)

        request = mock_urlopen.call_args.args[0]
        sent_payload = json.loads(request.data.decode("utf-8"))
        self.assertNotIn("response_format", sent_payload)

    def test_no_api_key_omits_authorization_header(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Ledger(Path(tmp) / "ledger.jsonl")
            with mock.patch(
                "app.relations.llm.urllib_request.urlopen",
                return_value=_Response(_success_payload()),
            ) as mock_urlopen:
                _call_chat(config=_config(api_key=""), ledger=ledger)

        request = mock_urlopen.call_args.args[0]
        self.assertIsNone(request.get_header("Authorization"))

    def test_record_carries_run_id_system_new_note_key_and_prompt_version(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Ledger(Path(tmp) / "ledger.jsonl")
            with mock.patch(
                "app.relations.llm.urllib_request.urlopen",
                return_value=_Response(_success_payload()),
            ):
                result = chat(
                    [{"role": "user", "content": "hi"}],
                    config=_config(),
                    ledger=ledger,
                    run_id="run-xyz",
                    system="C",
                    new_note_key="note-42",
                    prompt_version="prompt-v9",
                )

        self.assertEqual(result.usage.run_id, "run-xyz")
        self.assertEqual(result.usage.system, "C")
        self.assertEqual(result.usage.new_note_key, "note-42")
        self.assertEqual(result.usage.prompt_version, "prompt-v9")
        self.assertEqual(result.usage.kind, "chat")


if __name__ == "__main__":
    unittest.main()
