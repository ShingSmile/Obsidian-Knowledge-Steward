"""Tests for T21b's generic action loop (backend/app/relations/agent_loop.py).

The model is faked at the HTTP layer (mocked ``urlopen`` replying from a
script of JSON replies), so the real ``llm.chat()`` and ledger code run.
"""
from __future__ import annotations

import json
import tempfile
import unittest
from unittest import mock
from urllib import error as urllib_error

from app.relations.agent_loop import AgentResult, run_agent
from tests.test_relations_judges import _chat_config, _chat_response_payload, _ctx, _Response


def _reply(action: str, args: object = None, thought: str = "想一下") -> str:
    payload: dict[str, object] = {"thought": thought, "action": action}
    if args is not None:
        payload["args"] = args
    return json.dumps(payload, ensure_ascii=False)


class _Script:
    """``urlopen`` stand-in: answers each request with the next scripted reply."""

    def __init__(self, replies: list[object]) -> None:
        self.replies = list(replies)
        self.requests: list[dict] = []

    def __call__(self, request, timeout=None):  # noqa: ANN001 - urlopen's signature
        self.requests.append(json.loads(request.data.decode("utf-8")))
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, tuple):  # (content, finish_reason)
            return _Response(_chat_response_payload(content=reply[0], finish_reason=reply[1]))
        return _Response(_chat_response_payload(content=reply))

    def last_user_message(self, request_index: int) -> str:
        message = self.requests[request_index]["messages"][-1]
        assert message["role"] == "user"
        return message["content"]


def _run(replies: list[object], tools: dict | None = None, **overrides) -> tuple[AgentResult, _Script, list]:
    script = _Script(replies)
    calls: list[tuple[str, dict]] = []

    def echo(text: str, times: int = 1) -> dict:
        calls.append(("echo", {"text": text, "times": times}))
        return {"echo": text * times}

    params = dict(
        system_prompt="系统提示词",
        task="任务说明",
        tools=tools if tools is not None else {"echo": echo},
        system="C",
        prompt_version="test_v1",
        max_steps=6,
        max_observation_chars=1000,
    )
    params.update(overrides)
    with tempfile.TemporaryDirectory() as tmp:
        ctx = _ctx(tmp, chat_config=_chat_config())
        with mock.patch("app.relations.llm.urllib_request.urlopen", side_effect=script):
            result = run_agent(ctx=ctx, **params)
        records = ctx.ledger.records()
    return result, script, records


class HappyPathTests(unittest.TestCase):
    def test_action_then_finish_goes_through_chat_and_ledger_with_the_callers_system(self) -> None:
        result, script, records = _run([_reply("echo", {"text": "ab", "times": 2}), _reply("finish", {"answer": 1})])
        self.assertEqual(result.stop_reason, "finished")
        self.assertEqual(result.result, {"answer": 1})
        self.assertIsNone(result.error)
        self.assertEqual([s.status for s in result.steps], ["ok", "finished"])
        self.assertEqual([s.action for s in result.steps], ["echo", "finish"])
        self.assertEqual(result.steps[0].args, {"text": "ab", "times": 2})
        # One ledger row per model call, billed to the caller's system and prompt version.
        self.assertEqual(len(records), 2)
        self.assertEqual({r.system for r in records}, {"C"})
        self.assertEqual({r.prompt_version for r in records}, {"test_v1"})
        self.assertEqual(result.call_ids, [r.call_id for r in records])
        self.assertEqual([s.call_id for s in result.steps], result.call_ids)
        # The first request is system prompt + task; the second carries the action's result.
        first = script.requests[0]["messages"]
        self.assertEqual([m["role"] for m in first], ["system", "user"])
        self.assertEqual((first[0]["content"], first[1]["content"]), ("系统提示词", "任务说明"))
        second = script.requests[1]["messages"]
        self.assertEqual([m["role"] for m in second], ["system", "user", "assistant", "user"])
        self.assertIn('{"echo": "abab"}', second[-1]["content"])
        self.assertIn('{"echo": "abab"}', result.steps[0].observation)

    def test_code_fenced_reply_is_accepted(self) -> None:
        result, _, _ = _run(["```json\n" + _reply("finish", {"x": 1}) + "\n```"])
        self.assertEqual((result.stop_reason, result.result), ("finished", {"x": 1}))

    def test_rejects_bad_setup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            common = dict(system_prompt="s", task="t", system="C", prompt_version="v", max_observation_chars=10)
            with self.assertRaises(ValueError):
                run_agent(ctx=_ctx(tmp), tools={}, max_steps=3, **common)  # no chat config
            ctx = _ctx(tmp, chat_config=_chat_config())
            with self.assertRaises(ValueError):
                run_agent(ctx=ctx, tools={"finish": lambda: 1}, max_steps=3, **common)
            with self.assertRaises(ValueError):
                run_agent(ctx=ctx, tools={}, max_steps=0, **common)


class CorrectionTests(unittest.TestCase):
    def test_bad_replies_get_a_correction_and_each_costs_one_step(self) -> None:
        result, script, records = _run([
            "这不是 JSON",
            json.dumps(["not", "an", "object"]),
            json.dumps({"thought": "没有动作"}),
            _reply("nope", {}),
            _reply("echo", {"wrong": 1}),
            _reply("echo", "not an object"),
            _reply("finish", {"done": True}),
        ], max_steps=7)
        self.assertEqual(
            [s.status for s in result.steps],
            ["invalid_reply", "invalid_reply", "invalid_reply", "unknown_action", "bad_args", "bad_args", "finished"],
        )
        self.assertEqual((result.stop_reason, result.result), ("finished", {"done": True}))
        self.assertEqual(len(records), 7)
        self.assertIn("没法读", script.last_user_message(1))
        self.assertIn('"action"', script.last_user_message(1))  # the reply format is restated
        self.assertIn("没有叫「nope」的动作", script.last_user_message(4))
        self.assertIn("echo、finish", script.last_user_message(4))
        self.assertIn("动作「echo」的参数不对", script.last_user_message(5))

    def test_first_object_is_run_and_the_rest_dropped_and_history_keeps_only_the_first(self) -> None:
        first = _reply("echo", {"text": "a"})
        both = first + "\n" + _reply("finish", {"made": "up"}) + "\n然后我会继续查"
        result, script, _ = _run([both, _reply("finish", {"done": 1})])
        self.assertEqual([s.status for s in result.steps], ["ok", "finished"])
        self.assertEqual((result.stop_reason, result.result), ("finished", {"done": 1}))
        self.assertTrue(result.steps[0].trailing_ignored)
        self.assertFalse(result.steps[1].trailing_ignored)
        self.assertTrue(result.steps[0].to_dict()["trailing_ignored"])
        history = script.requests[1]["messages"]
        self.assertEqual([m["role"] for m in history], ["system", "user", "assistant", "user"])
        self.assertEqual(history[2]["content"], first)  # nothing of the made-up continuation
        self.assertIn('{"echo": "a"}', history[3]["content"])

    def test_trailing_text_after_a_finish_is_dropped_too(self) -> None:
        result, _, _ = _run([_reply("finish", {"x": 1}) + "\n以上是我的结果。"])
        self.assertEqual((result.stop_reason, result.result), ("finished", {"x": 1}))
        self.assertTrue(result.steps[0].trailing_ignored)

    def test_code_fenced_first_object_with_trailing_content(self) -> None:
        result, _, _ = _run(["```json\n" + _reply("finish", {"x": 1}) + "\n```\n再补一句"])
        self.assertEqual((result.stop_reason, result.result), ("finished", {"x": 1}))
        self.assertTrue(result.steps[0].trailing_ignored)

    def test_first_object_invalid_is_still_corrected_and_the_raw_reply_is_kept(self) -> None:
        bad = json.dumps({"thought": "没有动作"}) + "\n" + _reply("finish", {})
        result, script, _ = _run([bad, _reply("finish", {})])
        self.assertEqual([s.status for s in result.steps], ["invalid_reply", "finished"])
        self.assertIn("缺少 action", script.last_user_message(1))
        self.assertEqual(result.steps[0].reply, bad)
        self.assertFalse(result.steps[0].trailing_ignored)
        self.assertEqual(script.requests[1]["messages"][2]["content"], bad)  # an unreadable reply stays as sent
        # A first object with an unknown action is corrected as before, and its trailing part is not kept either.
        first = _reply("nope", {})
        result, script, _ = _run([first + "\n" + _reply("finish", {}), _reply("finish", {})])
        self.assertEqual([s.status for s in result.steps], ["unknown_action", "finished"])
        self.assertTrue(result.steps[0].trailing_ignored)
        self.assertEqual(script.requests[1]["messages"][2]["content"], first)

    def test_cut_off_reply_is_corrected(self) -> None:
        result, script, _ = _run([(_reply("echo", {"text": "a"})[:10], "length"), _reply("finish", {})])
        self.assertEqual([s.status for s in result.steps], ["invalid_reply", "finished"])
        self.assertIn("截断", script.last_user_message(1))

    def test_action_error_is_fed_back_and_the_loop_goes_on(self) -> None:
        def broken() -> dict:
            raise RuntimeError("磁盘读不出来")

        result, script, _ = _run([_reply("broken", {}), _reply("finish", {"ok": True})], tools={"broken": broken})
        self.assertEqual(result.stop_reason, "finished")
        self.assertEqual([s.status for s in result.steps], ["tool_error", "finished"])
        message = script.last_user_message(1)
        self.assertIn("动作「broken」执行出错", message)
        self.assertIn("RuntimeError: 磁盘读不出来", message)

    def test_long_result_is_truncated_and_says_so(self) -> None:
        long_text = "字" * 500
        result, script, _ = _run(
            [_reply("long", {}), _reply("finish", {})], tools={"long": lambda: long_text}, max_observation_chars=50
        )
        step = result.steps[0]
        self.assertTrue(step.truncated)
        self.assertEqual(step.observation_chars, len(json.dumps(long_text, ensure_ascii=False)))
        message = script.last_user_message(1)
        self.assertIn("已截断", message)
        self.assertIn('"' + "字" * 49, message)
        self.assertNotIn("字" * 60, message)

    def test_step_record_keeps_digest_chars_of_each_observation(self) -> None:
        long_text = "字" * 500
        tools = {"long": lambda: long_text}
        replies = [_reply("long", {}), _reply("finish", {})]
        default, _, _ = _run(replies, tools=tools)  # default unchanged: 200 characters
        self.assertEqual(default.steps[0].observation, ('"' + long_text)[:200])
        longer, _, _ = _run(replies, tools=tools, digest_chars=1000)
        self.assertEqual(longer.steps[0].observation, json.dumps(long_text, ensure_ascii=False))
        shorter, _, _ = _run(replies, tools=tools, digest_chars=10)
        self.assertEqual(shorter.steps[0].observation, '"' + "字" * 9)
        with self.assertRaises(ValueError):
            _run(replies, tools=tools, digest_chars=0)

    def test_result_check_gives_one_correction(self) -> None:
        def check(result: dict) -> None:
            if "answer" not in result:
                raise ValueError("缺少 answer")

        result, script, _ = _run(
            [_reply("finish", {}), _reply("finish", {"answer": 2})], check_result=check
        )
        self.assertEqual((result.stop_reason, result.result), ("finished", {"answer": 2}))
        self.assertEqual([s.status for s in result.steps], ["result_rejected", "finished"])
        self.assertIn("没有通过检查：缺少 answer", script.last_user_message(1))

        result, _, records = _run([_reply("finish", {}), _reply("finish", {})], check_result=check)
        self.assertEqual(result.stop_reason, "invalid_result")
        self.assertIsNone(result.result)
        self.assertIn("缺少 answer", result.error)
        self.assertEqual(len(records), 2)


class StopTests(unittest.TestCase):
    def test_budget_used_up(self) -> None:
        result, script, records = _run([_reply("echo", {"text": "a"})] * 3, max_steps=3)
        self.assertEqual(result.stop_reason, "budget")
        self.assertIsNone(result.result)
        self.assertEqual(len(result.steps), 3)
        self.assertEqual(len(records), 3)
        # The model is told before its last call that only one step is left.
        self.assertIn("只剩最后一步", script.last_user_message(2))
        self.assertNotIn("只剩最后一步", script.last_user_message(1))

    def test_budget_used_up_by_corrections(self) -> None:
        result, _, _ = _run(["坏的"] * 2, max_steps=2)
        self.assertEqual((result.stop_reason, result.result, len(result.steps)), ("budget", None, 2))

    def test_model_service_unavailable(self) -> None:
        for failure in (
            urllib_error.HTTPError("http://x", 503, "Service Unavailable", {}, None),
            urllib_error.URLError(ConnectionRefusedError("refused")),
        ):
            result, _, records = _run([_reply("echo", {"text": "a"}), failure])
            self.assertEqual(result.stop_reason, "error")
            self.assertIsNone(result.result)
            self.assertEqual([s.status for s in result.steps], ["ok", "model_error"])
            self.assertTrue(result.error)
            self.assertEqual([r.status for r in records], ["ok", "failed"])


if __name__ == "__main__":
    unittest.main()
