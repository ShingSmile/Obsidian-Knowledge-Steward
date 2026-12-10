"""Tests for T03: the chat-completions client (backend/app/relations/llm.py).

Mirrors the urllib-mocking style of
``test_ask_answer_benchmark_judge.py``: ``urllib.request.urlopen`` is
always mocked (no test here ever touches the network), using a small
``_Response`` context-manager fake for success responses, and real
``urllib.error.HTTPError`` / builtin ``TimeoutError`` instances as
``side_effect`` entries for failures. ``time.sleep`` is mocked out so the
retry/backoff tests run instantly.

The one exception is ``ChatRealConnectionTests`` (W9 item 1): it drives the
real ``urllib`` / ``http.client`` stack, but only against a tiny socket
server the test itself starts on ``127.0.0.1`` -- still no outside network.
"""
from __future__ import annotations

from datetime import datetime, timezone
import http.client
import json
from pathlib import Path
import socket
import tempfile
import threading
import unittest
from unittest import mock
import uuid
from urllib import error as urllib_error
from urllib import request as urllib_request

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


if __name__ == "__main__":
    unittest.main()
