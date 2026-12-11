"""Tests for T03: the chat-completions client (backend/app/relations/llm.py).

Mirrors the urllib-mocking style of
``test_ask_answer_benchmark_judge.py``: ``urllib.request.urlopen`` is
always mocked (no test here ever touches the network), using a small
``_Response`` context-manager fake for success responses, and real
``urllib.error.HTTPError`` / builtin ``TimeoutError`` instances as
``side_effect`` entries for failures. ``time.sleep`` is mocked out so the
retry/backoff tests run instantly.

The exceptions are ``ChatRealConnectionTests`` (W9 item 1) and
``ChatDeadlineRealConnectionTests`` (E2): they drive the real ``urllib`` /
``http.client`` stack, but only against a tiny socket server the test itself
starts on ``127.0.0.1`` -- still no outside network.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import http.client
import json
from pathlib import Path
import socket
import tempfile
import threading
import time
import unittest
from unittest import mock
import uuid
from urllib import error as urllib_error
from urllib import request as urllib_request

from app.relations.judge_cache import JudgeCache, remember, request_key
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
    body_extra: dict[str, object] | None = None,
) -> bytes:
    body: dict[str, object] = {
        "choices": [
            {
                "message": {"role": "assistant", "content": content},
                "finish_reason": finish_reason,
            }
        ],
    }
    if body_extra:
        body.update(body_extra)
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


def _NO_JITTER():  # noqa: N802 - reads as a constant at the call sites
    """E2 multiplies each retry sleep by a random factor in [0.5, 1.5]; the
    tests below that check the 1 s / 2 s base backoff pin that factor to 1."""
    return mock.patch("app.relations.llm._retry_jitter", return_value=1.0)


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


_SERVED_KEYS = ("reasoning_tokens", "served_model", "system_fingerprint")


class _FixedDatetime(datetime):
    """``llm.datetime`` stand-in: ``now()`` is always 2026-12-10 08:00 UTC."""

    @classmethod
    def now(cls, tz=None):  # noqa: ANN001, ANN206
        return datetime(2026, 12, 10, 8, 0, tzinfo=timezone.utc)


class ChatServedFieldsTests(unittest.TestCase):
    """E0: the reply's reasoning-token count, model name and fingerprint go
    into the ledger row of the successful attempt -- and when the reply has
    none of them, the row is byte-for-byte what it was before E0."""

    def _ledger_lines(self, *responses: object, max_retries: int = 0) -> tuple[ChatResult, list[str]]:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Ledger(Path(tmp) / "ledger.jsonl")
            with (
                mock.patch("app.relations.llm.urllib_request.urlopen", side_effect=list(responses)),
                mock.patch("app.relations.llm.time.sleep"),
            ):
                result = _call_chat(config=_config(max_retries=max_retries), ledger=ledger)
            return result, ledger.path.read_text(encoding="utf-8").splitlines()

    def test_reply_with_all_three_records_them_with_the_right_values(self) -> None:
        payload = _success_payload(
            completion_tokens=50,
            usage_extra={"completion_tokens_details": {"reasoning_tokens": 35}},
            body_extra={"model": "deepseek-flash-served", "system_fingerprint": "fp_0601_abc"},
        )
        result, lines = self._ledger_lines(_Response(payload))

        self.assertEqual(result.usage.reasoning_tokens, 35)
        self.assertEqual(result.usage.served_model, "deepseek-flash-served")
        self.assertEqual(result.usage.system_fingerprint, "fp_0601_abc")
        # output_tokens keeps its meaning: completion_tokens, reasoning included.
        self.assertEqual(result.usage.output_tokens, 50)
        # The configured model name is unchanged; the served one is a separate field.
        self.assertEqual(result.usage.model, "deepseek-flash")
        row = json.loads(lines[0])
        self.assertEqual(
            {key: row[key] for key in _SERVED_KEYS},
            {"reasoning_tokens": 35, "served_model": "deepseek-flash-served", "system_fingerprint": "fp_0601_abc"},
        )

    def test_reasoning_tokens_zero_is_a_value_not_absent(self) -> None:
        payload = _success_payload(usage_extra={"completion_tokens_details": {"reasoning_tokens": 0}})
        result, lines = self._ledger_lines(_Response(payload))
        self.assertEqual(result.usage.reasoning_tokens, 0)
        self.assertEqual(json.loads(lines[0])["reasoning_tokens"], 0)

    def test_missing_or_wrongly_typed_values_leave_the_keys_out(self) -> None:
        cases = {
            "absent": ({}, {}),
            "thinking off, no details": ({"prompt_cache_hit_tokens": 0}, {"model": None}),
            "string count": ({"completion_tokens_details": {"reasoning_tokens": "35"}}, {"model": ""}),
            "bool count": ({"completion_tokens_details": {"reasoning_tokens": True}}, {"model": 7}),
            "details not a dict": ({"completion_tokens_details": [35]}, {"system_fingerprint": ""}),
            "float count": ({"completion_tokens_details": {"reasoning_tokens": 3.5}}, {"system_fingerprint": 5}),
        }
        for name, (usage_extra, body_extra) in cases.items():
            with self.subTest(case=name):
                payload = _success_payload(usage_extra=usage_extra, body_extra=body_extra)
                result, lines = self._ledger_lines(_Response(payload))
                self.assertEqual(result.usage.status, "ok")
                for key in _SERVED_KEYS:
                    self.assertIsNone(getattr(result.usage, key))
                    self.assertNotIn(key, json.loads(lines[0]))

    def test_reply_without_them_writes_the_pre_e0_line_byte_for_byte(self) -> None:
        # The exact line the pre-E0 code wrote for this reply (field order,
        # ``null`` for the optional fields that already existed).
        old_line = (
            '{"call_id":"00000000000000000000000000000001","run_id":"r1","system":"B","kind":"chat",'
            '"new_note_key":"note-1","provider":"deepseek","model":"deepseek-flash","prompt_version":"v1",'
            '"input_tokens":100,"cached_input_tokens":40,"output_tokens":20,"latency_ms":0,"status":"ok",'
            '"error":null,"started_at":"2026-12-10T08:00:00Z","flags":[]}'
        )
        payload = _success_payload(usage_extra={"prompt_cache_hit_tokens": 40})
        with (
            mock.patch.object(llm_module.uuid, "uuid4", return_value=uuid.UUID(int=1)),
            mock.patch.object(llm_module, "datetime", _FixedDatetime),
            mock.patch.object(llm_module, "_elapsed_ms", return_value=0),
        ):
            _result, lines = self._ledger_lines(_Response(payload))
        self.assertEqual(lines, [old_line])

    def test_failed_attempts_carry_none_of_them(self) -> None:
        payload = _success_payload(
            usage_extra={"completion_tokens_details": {"reasoning_tokens": 12}},
            body_extra={"model": "served", "system_fingerprint": "fp_1"},
        )
        result, lines = self._ledger_lines(_http_error(429), _Response(payload), max_retries=1)
        failed, ok = (json.loads(line) for line in lines)
        self.assertEqual((failed["status"], ok["status"]), ("failed", "ok"))
        for key in _SERVED_KEYS:
            self.assertNotIn(key, failed)
        self.assertEqual((ok["reasoning_tokens"], ok["served_model"], ok["system_fingerprint"]), (12, "served", "fp_1"))
        self.assertEqual(result.usage.served_model, "served")

    def test_exhausted_retries_return_a_failed_row_without_them(self) -> None:
        result, lines = self._ledger_lines(_http_error(503), _http_error(503), max_retries=1)
        self.assertEqual(result.usage.status, "failed")
        for line in lines:
            for key in _SERVED_KEYS:
                self.assertNotIn(key, json.loads(line))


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
                _NO_JITTER(),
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
                _NO_JITTER(),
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


# ---------------------------------------------------------------- W9 第 1 项：回复收到一半连接断了


def _chunked_reply_then_disconnect(*chunks: bytes) -> bytes:
    """200 + ``Transfer-Encoding: chunked`` + the given chunks, no final
    ``0`` chunk: the server closes right after, so the body never ends."""
    head = (
        b"HTTP/1.1 200 OK\r\n"
        b"Content-Type: application/json\r\n"
        b"Transfer-Encoding: chunked\r\n"
        b"\r\n"
    )
    return head + b"".join(b"%x\r\n%s\r\n" % (len(chunk), chunk) for chunk in chunks)


def _complete_reply(body: bytes) -> bytes:
    return (
        b"HTTP/1.1 200 OK\r\n"
        b"Content-Type: application/json\r\n"
        b"Content-Length: %d\r\n"
        b"Connection: close\r\n"
        b"\r\n" % len(body)
    ) + body


_KEEPALIVE_THEN_DISCONNECT = _chunked_reply_then_disconnect(b"\n", b"\n", b"\n")


class _ScriptedServer:
    """A socket-only HTTP server on ``127.0.0.1`` (random port), one
    connection at a time on a background thread.

    For the n-th request (0-based) it reads the whole request -- headers up
    to the blank line, then ``Content-Length`` bytes of body, so closing
    afterwards is a clean FIN rather than a reset -- sends ``replies(n)``
    as raw bytes, and closes the connection. ``urllib`` sends
    ``Connection: close``, so every ``chat()`` attempt is a new connection.
    """

    _ACCEPT_POLL_SECONDS = 0.1
    _CONNECTION_TIMEOUT_SECONDS = 5.0

    def __init__(self, replies) -> None:  # noqa: ANN001 - Callable[[int], bytes]
        self._replies = replies
        self.requests_seen = 0
        self.errors: list[BaseException] = []
        self._stop = threading.Event()
        self._listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._listener.bind(("127.0.0.1", 0))
        self._listener.listen(8)
        self._listener.settimeout(self._ACCEPT_POLL_SECONDS)
        self.port = self._listener.getsockname()[1]
        self._thread = threading.Thread(target=self._serve, name="w9-scripted-server", daemon=True)
        self._thread.start()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/v1"

    def close(self) -> None:
        """Stop accepting, wait for the thread, close the listener (idempotent)."""
        self._stop.set()
        self._thread.join(timeout=10)
        self._listener.close()
        if self._thread.is_alive():
            raise AssertionError("scripted server thread did not exit")

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                connection, _address = self._listener.accept()
            except socket.timeout:
                continue
            except OSError as exc:  # pragma: no cover - listener closed under us
                self.errors.append(exc)
                return
            with connection:
                connection.settimeout(self._CONNECTION_TIMEOUT_SECONDS)
                try:
                    self._read_request(connection)
                    index = self.requests_seen
                    self.requests_seen += 1
                    connection.sendall(self._replies(index))
                except Exception as exc:  # noqa: BLE001 - surfaced by the test via .errors
                    self.errors.append(exc)

    @staticmethod
    def _read_request(connection: socket.socket) -> None:
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = connection.recv(65536)
            if not chunk:
                raise ConnectionError("client closed before the request headers ended")
            data += chunk
        head, _, body = data.partition(b"\r\n\r\n")
        length = 0
        for line in head.split(b"\r\n")[1:]:
            name, _, value = line.partition(b":")
            if name.strip().lower() == b"content-length":
                length = int(value.strip())
        while len(body) < length:
            chunk = connection.recv(65536)
            if not chunk:
                raise ConnectionError("client closed before the request body ended")
            body += chunk


class ChatRealConnectionTests(unittest.TestCase):
    """W9 item 1: a reply cut off mid-read, through the real ``urllib`` /
    ``http.client`` stack. ``urlopen`` is swapped for an opener with no
    proxy handler so local proxy settings cannot get in the way."""

    def start_server(self, replies) -> _ScriptedServer:  # noqa: ANN001
        server = _ScriptedServer(replies)
        self.addCleanup(server.close)
        return server

    def run_chat(self, server: _ScriptedServer, ledger: Ledger) -> tuple[ChatResult, mock.MagicMock]:
        direct_open = urllib_request.build_opener(urllib_request.ProxyHandler({})).open
        with (
            mock.patch("app.relations.llm.urllib_request.urlopen", direct_open),
            mock.patch("app.relations.llm.time.sleep") as mock_sleep,
            _NO_JITTER(),
        ):
            result = _call_chat(config=_config(base_url=server.base_url, timeout_s=5), ledger=ledger)
        return result, mock_sleep

    def test_reply_always_cut_off_is_recorded_retried_and_never_raises(self) -> None:
        server = self.start_server(lambda _index: _KEEPALIVE_THEN_DISCONNECT)
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Ledger(Path(tmp) / "ledger.jsonl")
            result, mock_sleep = self.run_chat(server, ledger)
            records = ledger.records()
        server.close()

        self.assertEqual(server.errors, [])
        self.assertEqual(server.requests_seen, 3)
        self.assertEqual(len(records), 3)
        for record in records:
            self.assertEqual(record.status, "failed")
            self.assertTrue(
                (record.error or "").startswith("IncompleteRead(3 bytes read, 0 non-blank"), record.error
            )
        self.assertEqual(result.usage.status, "failed")
        self.assertIsNone(result.text)
        self.assertEqual(mock_sleep.call_args_list, [mock.call(1.0), mock.call(2.0)])

    def test_reply_cut_off_once_then_complete_returns_the_complete_reply(self) -> None:
        good = _complete_reply(_success_payload(content="the real answer", prompt_tokens=321, completion_tokens=45))
        server = self.start_server(lambda index: _KEEPALIVE_THEN_DISCONNECT if index == 0 else good)
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Ledger(Path(tmp) / "ledger.jsonl")
            result, mock_sleep = self.run_chat(server, ledger)
            records = ledger.records()
        server.close()

        self.assertEqual(server.errors, [])
        self.assertEqual(server.requests_seen, 2)
        self.assertEqual(result.text, "the real answer")
        self.assertEqual(result.usage.status, "ok")
        self.assertEqual([record.status for record in records], ["failed", "ok"])
        self.assertEqual((records[1].input_tokens, records[1].output_tokens), (321, 45))
        self.assertEqual(result.usage.call_id, records[1].call_id)
        self.assertEqual(mock_sleep.call_args_list, [mock.call(1.0)])

    def test_error_text_has_byte_counts_but_not_the_received_bytes(self) -> None:
        # 50 bytes arrive: 1 + 4 blank (space, tab, CR, LF) + 45 of body
        # text that would carry note content in real life.
        body_start = b'{"choices":[{"message":{"content":"MARKER-123'
        self.assertEqual(len(body_start), 45)
        reply = _chunked_reply_then_disconnect(b"\n", b" \t\r\n", body_start)
        server = self.start_server(lambda _index: reply)
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Ledger(Path(tmp) / "ledger.jsonl")
            result, _mock_sleep = self.run_chat(server, ledger)
            records = ledger.records()
            ledger_text = (Path(tmp) / "ledger.jsonl").read_text(encoding="utf-8")
        server.close()

        self.assertEqual(server.errors, [])
        self.assertEqual(len(records), 3)
        for record in records:
            self.assertTrue((record.error or "").startswith("IncompleteRead(50 bytes read, 45 non-blank"), record.error)
            self.assertNotIn("MARKER-123", record.error or "")
        self.assertNotIn("MARKER-123", ledger_text)
        self.assertNotIn("MARKER-123", result.usage.error or "")

    def test_cut_inside_a_chunk_counts_the_bytes_of_that_chunk_and_what_it_still_owed(self) -> None:
        # One complete blank chunk, then a chunk announced as 0x100 bytes of
        # which only 45 arrive. http.client keeps those 45 on __cause__.
        body_start = b'{"choices":[{"message":{"content":"MARKER-123'
        self.assertEqual(len(body_start), 45)
        reply = _chunked_reply_then_disconnect(b"\n") + b"100\r\n" + body_start
        server = self.start_server(lambda _index: reply)
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Ledger(Path(tmp) / "ledger.jsonl")
            result, _mock_sleep = self.run_chat(server, ledger)
            records = ledger.records()
            ledger_text = (Path(tmp) / "ledger.jsonl").read_text(encoding="utf-8")
        server.close()

        self.assertEqual(server.errors, [])
        self.assertEqual(len(records), 3)
        for record in records:
            self.assertEqual(record.error, "IncompleteRead(46 bytes read, 45 non-blank, 211 more expected)")
        self.assertNotIn("MARKER-123", ledger_text)
        self.assertNotIn("MARKER-123", result.usage.error or "")


class ChatDisconnectClassificationTests(unittest.TestCase):
    """W9 item 1: which transport failures retry, and the IncompleteRead text."""

    def test_dropped_or_reset_connections_are_retryable(self) -> None:
        for exc in (
            http.client.IncompleteRead(b"\n\n"),
            http.client.RemoteDisconnected("Remote end closed connection without response"),
            ConnectionResetError(104, "Connection reset by peer"),
            http.client.BadStatusLine(""),
        ):
            with self.subTest(exc=type(exc).__name__):
                self.assertTrue(llm_module._is_retryable(exc))

    def test_never_connected_and_definite_answers_are_not_retryable(self) -> None:
        for exc in (
            urllib_error.URLError(ConnectionRefusedError(111, "Connection refused")),
            _http_error(400),
            json.JSONDecodeError("Expecting value", "", 0),
        ):
            with self.subTest(exc=type(exc).__name__):
                self.assertFalse(llm_module._is_retryable(exc))

    def test_t03_rules_are_unchanged(self) -> None:
        self.assertTrue(llm_module._is_retryable(TimeoutError("timed out")))
        self.assertTrue(llm_module._is_retryable(urllib_error.URLError(TimeoutError("timed out"))))
        self.assertTrue(llm_module._is_retryable(_http_error(429)))
        self.assertTrue(llm_module._is_retryable(_http_error(503)))
        self.assertFalse(llm_module._is_retryable(_http_error(404)))
        self.assertFalse(llm_module._is_retryable(urllib_error.URLError("name or service not known")))

    def test_connection_reset_then_success_retries_once(self) -> None:
        success = _Response(_success_payload())
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Ledger(Path(tmp) / "ledger.jsonl")
            with (
                mock.patch(
                    "app.relations.llm.urllib_request.urlopen",
                    side_effect=[ConnectionResetError(104, "Connection reset by peer"), success],
                ) as mock_urlopen,
                mock.patch("app.relations.llm.time.sleep") as mock_sleep,
                _NO_JITTER(),
            ):
                result = _call_chat(config=_config(), ledger=ledger)
            records = ledger.records()

        self.assertEqual(mock_urlopen.call_count, 2)
        mock_sleep.assert_called_once_with(1.0)
        self.assertEqual(result.usage.status, "ok")
        self.assertEqual([record.status for record in records], ["failed", "ok"])

    def test_incomplete_read_with_known_length_also_reports_bytes_still_expected(self) -> None:
        class _CutOffResponse(_Response):
            def read(self) -> bytes:
                raise http.client.IncompleteRead(b" secret\n", 92)

        with tempfile.TemporaryDirectory() as tmp:
            ledger = Ledger(Path(tmp) / "ledger.jsonl")
            with mock.patch("app.relations.llm.urllib_request.urlopen", return_value=_CutOffResponse(b"")):
                result = _call_chat(config=_config(max_retries=0), ledger=ledger)

        self.assertEqual(result.usage.error, "IncompleteRead(8 bytes read, 6 non-blank, 92 more expected)")

    def test_incomplete_read_whose_cause_is_not_an_incomplete_read_counts_only_its_own_bytes(self) -> None:
        exc = http.client.IncompleteRead(b"\n")
        exc.__cause__ = ValueError("invalid literal for int() with base 16: b''")
        self.assertEqual(llm_module._failure_text(exc), "IncompleteRead(1 bytes read, 0 non-blank)")


# ---------------------------------------------------------------- E2：截止时间、每篇预算、重试的抖动


_KEEPALIVE_HEAD = (
    b"HTTP/1.1 200 OK\r\n"
    b"Content-Type: application/json\r\n"
    b"Transfer-Encoding: chunked\r\n"
    b"\r\n"
)
_KEEPALIVE_CHUNK = b"1\r\n\n\r\n"  # one blank keep-alive line as its own chunk


class _KeepAliveServer:
    """E2: a socket-only HTTP server on ``127.0.0.1`` that answers every
    request with ``200`` + chunked headers and then one blank keep-alive line
    every ``interval`` seconds -- the reply body itself never comes, like a
    provider that is still queueing. After ``keepalive_for`` seconds
    (``None``: never) it stops sending but keeps the connection open.

    ``closed_after`` lists, per connection, how many seconds after the
    headers the server saw the client close it.
    """

    _ACCEPT_POLL_SECONDS = 0.1
    _CLOSE_POLL_SECONDS = 0.05

    def __init__(self, *, interval: float = 1.0, keepalive_for: float | None = None) -> None:
        self.interval = interval
        self.keepalive_for = keepalive_for
        self.closed_after: list[float] = []
        self.errors: list[BaseException] = []
        self._stop = threading.Event()
        self._listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._listener.bind(("127.0.0.1", 0))
        self._listener.listen(8)
        self._listener.settimeout(self._ACCEPT_POLL_SECONDS)
        self.port = self._listener.getsockname()[1]
        self._thread = threading.Thread(target=self._serve, name="e2-keepalive-server", daemon=True)
        self._thread.start()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/v1"

    def close(self) -> None:
        self._stop.set()
        self._thread.join(timeout=10)
        self._listener.close()
        if self._thread.is_alive():
            raise AssertionError("keep-alive server thread did not exit")

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                connection, _address = self._listener.accept()
            except socket.timeout:
                continue
            except OSError as exc:  # pragma: no cover - listener closed under us
                self.errors.append(exc)
                return
            with connection:
                try:
                    connection.settimeout(5.0)
                    _ScriptedServer._read_request(connection)
                    connection.sendall(_KEEPALIVE_HEAD)
                    self._keep_alive(connection)
                except Exception as exc:  # noqa: BLE001 - surfaced by the test via .errors
                    self.errors.append(exc)

    def _keep_alive(self, connection: socket.socket) -> None:
        started = time.monotonic()
        next_send = started
        connection.settimeout(self._CLOSE_POLL_SECONDS)
        while not self._stop.is_set():
            now = time.monotonic()
            sending = self.keepalive_for is None or now - started < self.keepalive_for
            if sending and now >= next_send:
                try:
                    connection.sendall(_KEEPALIVE_CHUNK)
                except OSError:
                    break  # the client is gone
                next_send += self.interval
            try:
                if not connection.recv(1):
                    break  # the client closed its end
            except socket.timeout:
                continue
            except OSError:
                break
        self.closed_after.append(time.monotonic() - started)


def _direct_open():  # noqa: ANN202
    """``urlopen`` without any proxy handler, so local proxy settings cannot get in the way."""
    return urllib_request.build_opener(urllib_request.ProxyHandler({})).open


class ChatDeadlineRealConnectionTests(unittest.TestCase):
    """E2 acceptance: the call deadline, through the real ``urllib`` /
    ``http.client`` stack against a local socket server that keeps sending
    keep-alive lines -- the socket timeout alone never fires there."""

    def run_chat(self, server, **config: object) -> tuple[ChatResult, list, float]:  # noqa: ANN001
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Ledger(Path(tmp) / "ledger.jsonl")
            started = time.monotonic()
            with mock.patch("app.relations.llm.urllib_request.urlopen", _direct_open()):
                result = _call_chat(config=_config(base_url=server.base_url, **config), ledger=ledger)
            elapsed = time.monotonic() - started
            return result, ledger.records(), elapsed

    def test_three_second_deadline_gives_up_in_three_to_five_seconds_and_records_one_failure(self) -> None:
        server = _KeepAliveServer(interval=1.0)
        self.addCleanup(server.close)
        result, records, elapsed = self.run_chat(server, call_deadline_s=3, timeout_s=30, max_retries=0)
        time.sleep(0.2)  # let the server notice the closed connection
        server.close()

        self.assertGreaterEqual(elapsed, 3.0)
        self.assertLess(elapsed, 5.0)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0].status, "failed")
        self.assertRegex(records[0].error or "", r"^deadline_exceeded\([34]\.\ds\)$")
        self.assertGreaterEqual(records[0].latency_ms, 3000)
        self.assertEqual((result.usage.status, result.text), ("failed", None))
        # chat() closed the connection when it gave up (the server saw it go within ~3-4 s).
        self.assertEqual(server.errors, [])
        self.assertEqual(len(server.closed_after), 1)
        self.assertLess(server.closed_after[0], 4.5)

    def test_without_a_deadline_it_keeps_waiting_until_the_socket_times_out(self) -> None:
        # Keep-alive lines for 3.5 s, then silence: with no deadline the
        # attempt lasts past 3 s and ends only when one socket read waits
        # longer than timeout_s -- the same "timed out" failure as before E2.
        server = _KeepAliveServer(interval=1.0, keepalive_for=3.5)
        self.addCleanup(server.close)
        result, records, elapsed = self.run_chat(server, timeout_s=1.5, max_retries=0)
        server.close()

        self.assertGreaterEqual(elapsed, 4.0)
        self.assertLess(elapsed, 8.0)
        self.assertEqual([(record.status, record.error) for record in records], [("failed", "timed out")])
        self.assertEqual(result.usage.status, "failed")
        self.assertEqual(server.errors, [])

    def test_cut_off_replies_read_against_a_deadline_are_recorded_exactly_as_without_one(self) -> None:
        body_start = b'{"choices":[{"message":{"content":"MARKER-123'
        short_content_length = (
            b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 100\r\n"
            b"Connection: close\r\n\r\n" + b'{"choices"'
        )
        cases = {
            "keep-alive lines, then closed": _KEEPALIVE_THEN_DISCONNECT,
            "closed after whole chunks": _chunked_reply_then_disconnect(b"\n", b" \t\r\n", body_start),
            "closed inside a chunk": _chunked_reply_then_disconnect(b"\n") + b"100\r\n" + body_start,
            "Content-Length not reached": short_content_length,
            "complete reply": _complete_reply(_success_payload(content="the real answer")),
        }
        for name, reply in cases.items():
            with self.subTest(case=name):
                outcomes = []
                for deadline in (None, 10):
                    server = _ScriptedServer(lambda _index, reply=reply: reply)
                    try:
                        result, records, _elapsed = self.run_chat(server, timeout_s=5, max_retries=0, call_deadline_s=deadline)
                    finally:
                        server.close()
                    self.assertEqual(server.errors, [])
                    outcomes.append(([(r.status, r.error, r.input_tokens) for r in records], result.text))
                self.assertEqual(outcomes[0], outcomes[1])
                for _status, error, _tokens in outcomes[1][0]:
                    self.assertNotIn("MARKER-123", error or "")
        self.assertEqual(
            outcomes[1], ([("ok", None, 100)], "the real answer")  # the last case: the complete reply
        )


class _BlankLinesForever(_Response):
    """A fake reply whose body never ends: every ``read1`` waits ``pause`` s and returns one blank line."""

    def __init__(self, pause: float = 0.05) -> None:
        super().__init__(b"")
        self.pause = pause

    def read1(self, _size: int = -1) -> bytes:
        time.sleep(self.pause)
        return b"\n"


class ChatDeadlineAndBudgetTests(unittest.TestCase):
    """E2: ``call_deadline_s``, ``give_up_at`` and the retry jitter, with a fake ``urlopen``."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ledger = Ledger(Path(tmp.name) / "ledger.jsonl")

    def call(self, *, config: ChatModelConfig, give_up_at: float | None = None) -> ChatResult:
        return chat(
            [{"role": "user", "content": "hi"}],
            config=config,
            ledger=self.ledger,
            run_id="r1",
            system="B",
            new_note_key="note-1",
            prompt_version="v1",
            give_up_at=give_up_at,
        )

    def test_give_up_at_already_passed_sends_nothing_and_records_budget_exhausted(self) -> None:
        with (
            mock.patch("app.relations.llm.urllib_request.urlopen") as mock_urlopen,
            mock.patch("app.relations.llm.time.sleep") as mock_sleep,
        ):
            result = self.call(config=_config(), give_up_at=time.monotonic() - 1)

        mock_urlopen.assert_not_called()
        mock_sleep.assert_not_called()
        records = self.ledger.records()
        self.assertEqual(
            [(r.status, r.error, r.latency_ms, r.input_tokens, r.output_tokens) for r in records],
            [("failed", "budget_exhausted", 0, 0, 0)],
        )
        self.assertEqual((result.usage, result.text), (records[0], None))

    def test_give_up_at_cuts_the_attempt_in_flight_and_starts_no_other(self) -> None:
        responses = [_BlankLinesForever(), _BlankLinesForever()]
        started = time.monotonic()
        with (
            mock.patch("app.relations.llm.urllib_request.urlopen", side_effect=responses) as mock_urlopen,
            mock.patch("app.relations.llm.time.sleep", wraps=time.sleep) as mock_sleep,
        ):
            result = self.call(config=_config(call_deadline_s=30, max_retries=2), give_up_at=started + 0.5)
        elapsed = time.monotonic() - started

        self.assertGreaterEqual(elapsed, 0.5)
        self.assertLess(elapsed, 1.5)
        self.assertEqual(mock_urlopen.call_count, 1)
        self.assertLessEqual(mock_urlopen.call_args.kwargs["timeout"], 0.5)  # waits capped by the time left
        # No retry sleep: the deadline_exceeded attempt is retryable, but the budget is spent.
        self.assertFalse([c for c in mock_sleep.call_args_list if c.args and c.args[0] >= 0.5])
        records = self.ledger.records()
        self.assertEqual(len(records), 1)
        self.assertRegex(records[0].error or "", r"^deadline_exceeded\(0\.\ds\)$")
        self.assertEqual((result.usage.status, result.text), ("failed", None))

    def test_call_deadline_fails_each_attempt_and_is_retried_like_a_timeout(self) -> None:
        responses = [_BlankLinesForever(), _BlankLinesForever()]
        with (
            mock.patch("app.relations.llm.urllib_request.urlopen", side_effect=responses) as mock_urlopen,
            mock.patch("app.relations.llm._RETRY_BASE_DELAY_SECONDS", 0.0),
        ):
            result = self.call(config=_config(call_deadline_s=0.3, max_retries=1))

        self.assertEqual(mock_urlopen.call_count, 2)
        records = self.ledger.records()
        self.assertEqual([r.status for r in records], ["failed", "failed"])
        for record in records:
            self.assertRegex(record.error or "", r"^deadline_exceeded\(0\.\ds\)$")
            self.assertGreaterEqual(record.latency_ms, 300)
        self.assertEqual(result.usage, records[1])

    def test_a_retry_sleep_that_would_end_past_give_up_at_is_skipped(self) -> None:
        with (
            mock.patch(
                "app.relations.llm.urllib_request.urlopen",
                side_effect=[_http_error(503), _Response(_success_payload())],
            ) as mock_urlopen,
            mock.patch("app.relations.llm.time.sleep") as mock_sleep,
            _NO_JITTER(),
        ):
            result = self.call(config=_config(max_retries=2), give_up_at=time.monotonic() + 0.5)

        self.assertEqual(mock_urlopen.call_count, 1)
        mock_sleep.assert_not_called()  # the 1 s sleep would end after give_up_at
        self.assertEqual([r.status for r in self.ledger.records()], ["failed"])
        self.assertEqual(result.usage.status, "failed")

    def test_retry_sleep_is_base_delay_times_the_jitter_factor(self) -> None:
        with (
            mock.patch(
                "app.relations.llm.urllib_request.urlopen",
                side_effect=[_http_error(500), _http_error(503), _http_error(500)],
            ),
            mock.patch("app.relations.llm.time.sleep") as mock_sleep,
            mock.patch("app.relations.llm.random.uniform", return_value=0.7) as mock_uniform,
        ):
            self.call(config=_config(max_retries=2))

        self.assertEqual(mock_sleep.call_args_list, [mock.call(1.0 * 0.7), mock.call(2.0 * 0.7)])
        self.assertEqual(mock_uniform.call_args_list, [mock.call(0.5, 1.5), mock.call(0.5, 1.5)])

    def test_no_retry_means_no_sleep_and_no_jitter_draw(self) -> None:
        with (
            mock.patch("app.relations.llm.urllib_request.urlopen", side_effect=[_http_error(400)]),
            mock.patch("app.relations.llm.time.sleep") as mock_sleep,
            mock.patch("app.relations.llm.random.uniform") as mock_uniform,
        ):
            self.call(config=_config(max_retries=2))
        mock_sleep.assert_not_called()
        mock_uniform.assert_not_called()

    def test_jitter_factor_stays_within_half_and_one_and_a_half(self) -> None:
        factors = [llm_module._retry_jitter() for _ in range(200)]
        self.assertTrue(all(0.5 <= factor <= 1.5 for factor in factors))
        self.assertGreater(len(set(factors)), 1)

    def test_without_deadline_or_budget_the_request_and_ledger_rows_are_the_pre_e2_ones(self) -> None:
        # The request body and ledger lines the pre-E2 llm.py (c23a40f) wrote
        # for this exact call: a 503, then a reply (uuid / clock / latency fixed).
        old_body = (
            '{"model": "deepseek-flash", "temperature": 0.0, "max_tokens": 8000, "messages": '
            '[{"role": "system", "content": "规则"}, {"role": "user", "content": "新章节"}], '
            '"response_format": {"type": "json_object"}}'
        ).encode("utf-8")
        common = (
            '"call_id":"00000000000000000000000000000001","run_id":"r1","system":"B","kind":"chat",'
            '"new_note_key":"note-1","provider":"deepseek","model":"deepseek-flash","prompt_version":"b_v2",'
        )
        old_lines = [
            "{" + common + '"input_tokens":0,"cached_input_tokens":0,"output_tokens":0,"latency_ms":0,'
            '"status":"failed","error":"HTTP Error 503: error","started_at":"2026-12-10T08:00:00Z","flags":[]}',
            "{" + common + '"input_tokens":100,"cached_input_tokens":40,"output_tokens":20,"latency_ms":0,'
            '"status":"ok","error":null,"started_at":"2026-12-10T08:00:00Z","flags":[]}',
        ]
        payload = json.dumps(
            {
                "choices": [{"message": {"role": "assistant", "content": "答"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 20, "prompt_cache_hit_tokens": 40},
            },
            ensure_ascii=False,
        ).encode("utf-8")
        config = _config()
        self.assertIsNone(config.call_deadline_s)
        with (
            # _Response has read() only: the no-deadline path must not need read1().
            mock.patch(
                "app.relations.llm.urllib_request.urlopen", side_effect=[_http_error(503), _Response(payload)]
            ) as mock_urlopen,
            mock.patch("app.relations.llm.time.sleep"),
            mock.patch.object(llm_module.uuid, "uuid4", return_value=uuid.UUID(int=1)),
            mock.patch.object(llm_module, "datetime", _FixedDatetime),
            mock.patch.object(llm_module, "_elapsed_ms", return_value=0),
        ):
            result = chat(
                [{"role": "system", "content": "规则"}, {"role": "user", "content": "新章节"}],
                config=config,
                ledger=self.ledger,
                run_id="r1",
                system="B",
                new_note_key="note-1",
                prompt_version="b_v2",
            )

        self.assertEqual(result.text, "答")
        self.assertEqual([c.args[0].data for c in mock_urlopen.call_args_list], [old_body, old_body])
        self.assertEqual([c.kwargs for c in mock_urlopen.call_args_list], [{"timeout": 120}, {"timeout": 120}])
        self.assertEqual(self.ledger.path.read_text(encoding="utf-8").splitlines(), old_lines)


# ---------------------------------------------------------------- E3a：关掉思考


class ChatThinkingTests(unittest.TestCase):
    """【测】E3a 第 1 节：默认配置下请求体和改之前逐字节相同；``thinking="disabled"`` 时只多 ``thinking`` 这一个键。"""

    # The request body the pre-E3a llm.py (ca21607) sent for these messages with _config().
    OLD_BODY = (
        '{"model": "deepseek-flash", "temperature": 0.0, "max_tokens": 8000, "messages": '
        '[{"role": "system", "content": "规则"}, {"role": "user", "content": "新章节"}], '
        '"response_format": {"type": "json_object"}}'
    ).encode("utf-8")
    MESSAGES = [{"role": "system", "content": "规则"}, {"role": "user", "content": "新章节"}]

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ledger = Ledger(Path(tmp.name) / "ledger.jsonl")

    def _sent(self, config: ChatModelConfig, payload: bytes | None = None) -> tuple[bytes, ChatResult]:
        with mock.patch(
            "app.relations.llm.urllib_request.urlopen", return_value=_Response(payload or _success_payload())
        ) as mock_urlopen:
            result = _call_chat(config=config, ledger=self.ledger, messages=self.MESSAGES)
        self.assertEqual(mock_urlopen.call_count, 1)
        return mock_urlopen.call_args.args[0].data, result

    def test_default_config_sends_the_pre_e3a_body_byte_for_byte(self) -> None:
        config = _config()
        self.assertIsNone(config.thinking)
        body, _ = self._sent(config)
        self.assertEqual(body, self.OLD_BODY)
        self.assertNotIn(b"thinking", body)

    def test_thinking_disabled_adds_exactly_one_key(self) -> None:
        body, _ = self._sent(_config(thinking="disabled"))
        self.assertEqual(body, self.OLD_BODY[:-1] + b', "thinking": {"type": "disabled"}}')
        sent = json.loads(body.decode("utf-8"))
        self.assertEqual(sent, {**json.loads(self.OLD_BODY.decode("utf-8")), "thinking": {"type": "disabled"}})
        # json_mode off: the key still comes after everything else, nothing else moves.
        body, _ = self._sent(_config(thinking="disabled", json_mode=False))
        self.assertEqual(list(json.loads(body.decode("utf-8"))), ["model", "temperature", "max_tokens", "messages", "thinking"])

    def test_reply_without_reasoning_details_writes_no_reasoning_tokens_and_no_new_ledger_field(self) -> None:
        # The provider leaves completion_tokens_details out when thinking is off (主控 checked, 2026-12-10).
        _, default_result = self._sent(_config(), _success_payload(usage_extra={
            "completion_tokens_details": {"reasoning_tokens": 12},
        }))
        _, off_result = self._sent(_config(thinking="disabled"))
        self.assertEqual(default_result.usage.reasoning_tokens, 12)
        self.assertIsNone(off_result.usage.reasoning_tokens)
        rows = [json.loads(line) for line in self.ledger.path.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(rows), 2)
        self.assertEqual(set(rows[1]), set(rows[0]) - {"reasoning_tokens"})
        self.assertFalse(any("thinking" in key for row in rows for key in row))

    def test_other_thinking_values_are_refused(self) -> None:
        for value in ("enabled", "off", "", True):
            with self.subTest(value=value), self.assertRaises(ValueError):
                _config(thinking=value)
        self.assertIsNone(load_chat_config({"KS_RELATION_MODEL": "m"}).thinking)  # no env var turns it off


# ---------------------------------------------------------------- E4a：判断缓存


class ChatJudgeCacheTests(unittest.TestCase):
    """E4a 第 2 节：``chat(cache=...)`` 先查后调；写入由调用方（``judge_cache.remember``）做。"""

    MESSAGES = [{"role": "system", "content": "规则"}, {"role": "user", "content": "新章节"}]
    # The request body and ledger line the pre-E4a llm.py (cb87c6c) sent / wrote for MESSAGES with
    # _config() and the reply below (uuid / clock / latency fixed) -- the same bytes as before E2/E3a.
    OLD_BODY = ChatThinkingTests.OLD_BODY
    OLD_LINE = (
        '{"call_id":"00000000000000000000000000000001","run_id":"r1","system":"B","kind":"chat",'
        '"new_note_key":"note-1","provider":"deepseek","model":"deepseek-flash","prompt_version":"v1",'
        '"input_tokens":100,"cached_input_tokens":40,"output_tokens":20,"latency_ms":0,"status":"ok",'
        '"error":null,"started_at":"2026-12-10T08:00:00Z","flags":[]}'
    )

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.ledger = Ledger(self.dir / "ledger.jsonl")
        self.cache = JudgeCache(self.dir / "judge_cache.sqlite3")
        self.addCleanup(self.cache.close)

    def call(self, *responses: object, config: ChatModelConfig | None = None, **kwargs: object) -> tuple:
        with mock.patch("app.relations.llm.urllib_request.urlopen", side_effect=list(responses)) as mock_urlopen:
            result = chat(
                self.MESSAGES, config=config or _config(), ledger=self.ledger, run_id="r1", system="B",
                new_note_key="note-1", prompt_version="v1", **kwargs,
            )
        return result, mock_urlopen

    def lines(self) -> list[str]:
        return self.ledger.path.read_text(encoding="utf-8").splitlines()

    def test_without_a_cache_the_body_ledger_line_and_result_are_the_pre_e4a_ones(self) -> None:
        """【测】不给缓存时，请求体、账本行和返回值与改之前逐字节相同（不传、显式传 None 都一样）。"""
        payload = _success_payload(content="答", usage_extra={"prompt_cache_hit_tokens": 40})
        for kwargs in ({}, {"cache": None, "cache_not_before": None}, {"cache_not_before": datetime.now(timezone.utc)}):
            with self.subTest(kwargs=sorted(kwargs)):
                self.ledger.path.unlink(missing_ok=True)
                with (
                    mock.patch.object(llm_module.uuid, "uuid4", return_value=uuid.UUID(int=1)),
                    mock.patch.object(llm_module, "datetime", _FixedDatetime),
                    mock.patch.object(llm_module, "_elapsed_ms", return_value=0),
                ):
                    result, mock_urlopen = self.call(_Response(payload), **kwargs)
                self.assertEqual([c.args[0].data for c in mock_urlopen.call_args_list], [self.OLD_BODY])
                self.assertEqual(self.lines(), [self.OLD_LINE])
                self.assertEqual(result, ChatResult(text="答", usage=result.usage, flags=[]))
                self.assertEqual(result.usage.model_dump_json(), self.OLD_LINE)
                self.assertEqual((result.cache_key, result.from_cache), (None, False))
        self.assertIsNone(self.cache.get(request_key("https://api.deepseek.com/v1/chat/completions", self.OLD_BODY)))

    def test_a_miss_sends_as_usual_carries_the_key_and_writes_nothing(self) -> None:
        payload = _success_payload(content="答")
        result, mock_urlopen = self.call(_Response(payload), cache=self.cache)
        self.assertEqual(mock_urlopen.call_count, 1)
        sent = mock_urlopen.call_args.args[0]
        self.assertEqual(sent.data, self.OLD_BODY)
        self.assertEqual(result.cache_key, request_key(sent.full_url, sent.data))
        self.assertFalse(result.from_cache)
        self.assertEqual(result.text, "答")
        self.assertIsNone(self.cache.get(result.cache_key))  # chat() never writes
        self.assertNotIn("cached_from", json.loads(self.lines()[0]))

    def test_a_hit_sends_nothing_and_adds_one_zero_token_row(self) -> None:
        """【测】命中时没有任何 HTTP 请求；账本多一行零 token、带 cache_hit 和 cached_from 的行；返回的文字和标记
        与当初相同（truncated 也带回来）。"""
        payload = _success_payload(
            content='{"thought": "t", "action": "finish", "args": {}}\n多出来的',
            finish_reason="length",
            usage_extra={"prompt_cache_hit_tokens": 40, "completion_tokens_details": {"reasoning_tokens": 9}},
            body_extra={"model": "served-1", "system_fingerprint": "fp_1"},
        )
        first, _ = self.call(_Response(payload), cache=self.cache)
        self.assertTrue(remember(self.cache, first))

        second, mock_urlopen = self.call(cache=self.cache)
        self.assertEqual(mock_urlopen.call_count, 0)
        self.assertEqual((second.text, second.flags), (first.text, first.flags))
        self.assertEqual(second.flags, ["truncated"])
        self.assertEqual((second.cache_key, second.from_cache), (first.cache_key, True))
        row = second.usage
        self.assertEqual(
            (row.status, row.input_tokens, row.cached_input_tokens, row.output_tokens, row.reasoning_tokens),
            ("ok", 0, 0, 0, None),
        )
        self.assertEqual(row.flags, ["truncated", "cache_hit"])
        self.assertEqual(row.cached_from, first.usage.call_id)
        self.assertNotEqual(row.call_id, first.usage.call_id)
        self.assertEqual((row.served_model, row.system_fingerprint), ("served-1", "fp_1"))
        self.assertEqual((row.run_id, row.system, row.new_note_key, row.prompt_version, row.model),
                         ("r1", "B", "note-1", "v1", "deepseek-flash"))
        self.assertIsNone(row.error)
        records = self.ledger.records()
        self.assertEqual(len(records), 2)
        self.assertEqual(records[1], row)
        line = json.loads(self.lines()[1])
        self.assertEqual(line["cached_from"], first.usage.call_id)
        self.assertNotIn("reasoning_tokens", line)
        # A hit's text is never written again (it already is the cached one).
        self.assertFalse(remember(self.cache, second))

    def test_a_hit_is_served_even_after_give_up_at(self) -> None:
        first, _ = self.call(_Response(_success_payload(content="答")), cache=self.cache)
        remember(self.cache, first)
        result, mock_urlopen = self.call(cache=self.cache, give_up_at=time.monotonic() - 1)
        self.assertEqual((mock_urlopen.call_count, result.text, result.usage.status), (0, "答", "ok"))
        # Without a hit the budget rule is unchanged: nothing is sent, budget_exhausted.
        other, mock_urlopen = self.call(cache=self.cache, give_up_at=time.monotonic() - 1, config=_config(model="m2"))
        self.assertEqual((mock_urlopen.call_count, other.usage.error), (0, "budget_exhausted"))
        self.assertIsNotNone(other.cache_key)
        self.assertFalse(remember(self.cache, other))

    def test_any_request_change_is_a_miss(self) -> None:
        first, _ = self.call(_Response(_success_payload(content="答")), cache=self.cache)
        remember(self.cache, first)
        for config in (_config(model="m2"), _config(temperature=0.5), _config(max_tokens=10), _config(thinking="disabled"),
                       _config(json_mode=False), _config(base_url="https://other.invalid")):
            with self.subTest(config=config):
                result, mock_urlopen = self.call(_Response(_success_payload(content="另一个")), cache=self.cache,
                                                 config=config)
                self.assertEqual((mock_urlopen.call_count, result.text, result.from_cache), (1, "另一个", False))
        # The API key is not part of the request body: changing it still hits.
        result, mock_urlopen = self.call(cache=self.cache, config=_config(api_key="sk-other"))
        self.assertEqual((mock_urlopen.call_count, result.text), (0, "答"))

    def test_entries_written_before_cache_not_before_are_ignored_and_then_overwritten(self) -> None:
        """【测】cache_not_before 晚于条目的写入时间时当作没命中，之后成功的新回复覆盖旧条目。"""
        first, _ = self.call(_Response(_success_payload(content="旧回复")), cache=self.cache)
        remember(self.cache, first)
        cutoff = datetime.now(timezone.utc) + timedelta(microseconds=1)
        while datetime.now(timezone.utc) <= cutoff:
            pass
        fresh, mock_urlopen = self.call(_Response(_success_payload(content="新回复")), cache=self.cache,
                                        cache_not_before=cutoff)
        self.assertEqual((mock_urlopen.call_count, fresh.text, fresh.from_cache), (1, "新回复", False))
        self.assertEqual(fresh.cache_key, first.cache_key)
        remember(self.cache, fresh)
        again, mock_urlopen = self.call(cache=self.cache, cache_not_before=cutoff)
        self.assertEqual((mock_urlopen.call_count, again.text, again.usage.cached_from), (0, "新回复", fresh.usage.call_id))
        # Without the cutoff the new entry is what is left.
        plain, _ = self.call(cache=self.cache)
        self.assertEqual(plain.text, "新回复")

    def test_a_broken_cache_file_just_sends_the_request(self) -> None:
        broken_path = self.dir / "broken.sqlite3"
        broken_path.write_bytes(b"not a database" * 50)
        with self.assertLogs("app.relations.judge_cache", level="WARNING"):
            broken = JudgeCache(broken_path)
        self.addCleanup(broken.close)
        result, mock_urlopen = self.call(_Response(_success_payload(content="答")), cache=broken)
        self.assertEqual((mock_urlopen.call_count, result.text, result.usage.status), (1, "答", "ok"))
        self.assertFalse(remember(broken, result))



if __name__ == "__main__":
    unittest.main()
