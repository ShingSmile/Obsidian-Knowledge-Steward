"""Tests for T21b's generic action loop (backend/app/relations/agent_loop.py).

The model is faked at the HTTP layer (mocked ``urlopen`` replying from a
script of JSON replies), so the real ``llm.chat()`` and ledger code run.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest import mock
from urllib import error as urllib_error

from app.relations import agent_loop
from app.relations.agent_loop import AgentResult, run_agent
from app.relations.agent_loop import DEADLINE_ERROR, UNREADABLE_PLACEHOLDER
from app.relations.judge_cache import JudgeCache
from app.relations.judges.base import RunContext
from app.relations.ledger import Ledger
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


# ---------------------------------------------------------------------------
# E3b1: guarded=True and give_up_at (both off by default; the tests above are the default)
# ---------------------------------------------------------------------------


def _all_text(request: dict) -> str:
    return "\n".join(str(message["content"]) for message in request["messages"])


class GuardedTests(unittest.TestCase):
    def test_a_cut_off_reply_runs_its_first_complete_action_and_drops_the_made_up_result(self) -> None:
        """【测】完整动作 + 编出来的结果 + 被截断：执行真动作，下一次请求里没有编的那段。"""
        first = _reply("echo", {"text": "a"})
        made_up = first + '\n动作「echo」的结果：\n{"echo": "编出来的结果"}\n{"thought": "根据上面的结果，'
        replies = [(made_up, "length"), _reply("finish", {"done": 1})]
        result, script, _ = _run(replies, guarded=True)
        self.assertEqual([s.status for s in result.steps], ["ok", "finished"])
        self.assertEqual((result.stop_reason, result.result), ("finished", {"done": 1}))
        self.assertEqual((result.steps[0].action, result.steps[0].args), ("echo", {"text": "a"}))
        self.assertIn('{"echo": "a"}', result.steps[0].observation)  # the real action ran
        self.assertTrue(result.steps[0].trailing_ignored)
        history = script.requests[1]["messages"]
        self.assertEqual([m["role"] for m in history], ["system", "user", "assistant", "user"])
        self.assertEqual(history[2]["content"], first)
        self.assertNotIn("编出来的结果", _all_text(script.requests[1]))
        # By default the same reply is unreadable as a whole and stays in the history as sent (M3's case).
        result, script, _ = _run(replies)
        self.assertEqual([s.status for s in result.steps], ["invalid_reply", "finished"])
        self.assertIn("编出来的结果", script.requests[1]["messages"][2]["content"])

    def test_an_unreadable_reply_leaves_nothing_of_itself_in_the_history(self) -> None:
        """【测】完全读不了的回复：下一次请求里没有它的原文；步骤记录照旧留前 500 字。"""
        raw = '我先查一下。动作「echo」的结果：{"echo": "编的"}'
        result, script, _ = _run([raw, _reply("finish", {})], guarded=True)
        self.assertEqual([s.status for s in result.steps], ["invalid_reply", "finished"])
        self.assertEqual(result.steps[0].reply, raw)
        history = script.requests[1]["messages"]
        self.assertEqual(history[2], {"role": "assistant", "content": UNREADABLE_PLACEHOLDER})
        self.assertIn("没法读", history[3]["content"])
        self.assertNotIn("编的", _all_text(script.requests[1]))
        # Cut off before its first object is complete: unreadable, as cut off, and not kept either.
        cut = _reply("echo", {"text": "a"})[:10]
        result, script, _ = _run([(cut, "length"), _reply("finish", {})], guarded=True)
        self.assertEqual(result.steps[0].status, "invalid_reply")
        self.assertIn("截断", script.last_user_message(1))
        self.assertEqual(script.requests[1]["messages"][2]["content"], UNREADABLE_PLACEHOLDER)

    def test_a_clean_run_is_the_same_with_or_without_the_guard(self) -> None:
        replies = [_reply("echo", {"text": "ab", "times": 2}), _reply("nope", {}), _reply("finish", {"answer": 1})]
        plain, plain_script, _ = _run(replies)
        guarded, guarded_script, _ = _run(replies, guarded=True)
        self.assertEqual(guarded_script.requests, plain_script.requests)
        strip = lambda steps: [{k: v for k, v in s.to_dict().items() if k != "call_id"} for s in steps]  # noqa: E731
        self.assertEqual(strip(guarded.steps), strip(plain.steps))
        self.assertEqual((guarded.stop_reason, guarded.result), (plain.stop_reason, plain.result))


class _Streamed(_Response):
    """A response ``chat()`` can read block by block (it does so once a deadline is set)."""

    def __init__(self, payload: bytes) -> None:
        super().__init__(payload)
        self._sent = False

    def read1(self, _size: int = -1) -> bytes:
        if self._sent:
            return b""
        self._sent = True
        return self._payload


def _run_until(give_up_at: float, urlopen, tools: dict | None = None):  # noqa: ANN001
    with tempfile.TemporaryDirectory() as tmp:
        ctx = _ctx(tmp, chat_config=_chat_config())
        with mock.patch("app.relations.llm.urllib_request.urlopen", side_effect=urlopen):
            result = run_agent(
                ctx=ctx, system_prompt="s", task="t", tools=tools or {"echo": lambda text: {"echo": text}},
                system="C", prompt_version="v", max_steps=6, max_observation_chars=1000, give_up_at=give_up_at,
            )
        return result, ctx.ledger.records()


class DeadlineTests(unittest.TestCase):
    def test_a_deadline_already_passed_makes_no_call(self) -> None:
        """【测】give_up_at 已过：一次模型都不调，stop_reason == "deadline"。"""
        urlopen = mock.Mock()
        result, records = _run_until(time.monotonic() - 1, urlopen)
        urlopen.assert_not_called()
        self.assertEqual((result.stop_reason, result.result, result.steps, result.call_ids), ("deadline", None, [], []))
        self.assertEqual(result.error, DEADLINE_ERROR)
        self.assertEqual(records, [])

    def test_no_further_call_once_the_deadline_passes_during_an_action(self) -> None:
        requests: list = []

        def urlopen(request, timeout=None):  # noqa: ANN001
            requests.append(request)
            return _Streamed(_chat_response_payload(content=_reply("slow", {})))

        def slow() -> dict:
            time.sleep(0.4)
            return {"done": True}

        result, records = _run_until(time.monotonic() + 0.2, urlopen, tools={"slow": slow})
        self.assertEqual(len(requests), 1)  # the first call went out (with the deadline) and was read
        self.assertEqual(result.stop_reason, "deadline")
        self.assertEqual([s.status for s in result.steps], ["ok"])
        self.assertEqual([r.status for r in records], ["ok"])

    def test_a_call_cut_by_the_deadline_ends_as_deadline_not_error(self) -> None:
        def urlopen(request, timeout=None):  # noqa: ANN001 - waits as long as it is allowed, then times out
            time.sleep((timeout or 0) + 0.05)
            raise TimeoutError("timed out")

        result, records = _run_until(time.monotonic() + 0.2, urlopen)
        self.assertEqual(result.stop_reason, "deadline")
        self.assertEqual([s.status for s in result.steps], ["model_error"])
        self.assertTrue(records[0].error.startswith("deadline_exceeded"))

    def test_a_call_failing_well_before_the_deadline_is_still_an_error(self) -> None:
        down = urllib_error.HTTPError("http://x", 503, "Service Unavailable", {}, None)
        result, _ = _run_until(time.monotonic() + 600, mock.Mock(side_effect=down))
        self.assertEqual(result.stop_reason, "error")


# ---------------------------------------------------------------------------
# E4a: the judgment cache -- an accepted step is written, a replay hits step by step
# ---------------------------------------------------------------------------


def _strip_call_ids(steps: list) -> list[dict]:
    return [{key: value for key, value in step.to_dict().items() if key != "call_id"} for step in steps]


class JudgeCacheTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.cache = JudgeCache(self.dir / "judge_cache.sqlite3")
        self.addCleanup(self.cache.close)
        self.runs = 0

    def run_with_cache(self, replies: list[object], **overrides) -> tuple[AgentResult, _Script, list]:
        """``_run`` with the shared cache in the context (a fresh ledger each time)."""
        self.runs += 1
        script = _Script(replies)

        def echo(text: str, times: int = 1) -> dict:
            return {"echo": text * times}

        params = dict(
            system_prompt="系统提示词", task="任务说明", tools={"echo": echo}, system="C", prompt_version="test_v1",
            max_steps=6, max_observation_chars=1000,
        )
        params.update(overrides)
        ctx = RunContext(
            run_id=f"r{self.runs}", ledger=Ledger(self.dir / f"ledger-{self.runs}.jsonl"), chat_config=_chat_config(),
            out_dir=self.dir, judge_cache=self.cache,
        )
        with mock.patch("app.relations.llm.urllib_request.urlopen", side_effect=script):
            result = run_agent(ctx=ctx, **params)
        return result, script, ctx.ledger.records()

    def test_a_replay_of_the_same_task_hits_every_step_and_sends_nothing(self) -> None:
        """【测】同样的任务重放一遍：每一步逐步命中，没有 HTTP 请求，最后的结果、步骤记录（除了 call_id）与第一遍相同。"""
        replies = [_reply("echo", {"text": "ab", "times": 2}), _reply("finish", {"answer": 1})]
        first, first_script, first_rows = self.run_with_cache(replies)
        self.assertEqual((first.stop_reason, len(first_script.requests)), ("finished", 2))

        second, second_script, rows = self.run_with_cache([])
        self.assertEqual(second_script.requests, [])
        self.assertEqual((second.stop_reason, second.result, second.error), (first.stop_reason, first.result, first.error))
        self.assertEqual(_strip_call_ids(second.steps), _strip_call_ids(first.steps))
        self.assertEqual([s.call_id for s in second.steps], [row.call_id for row in rows])
        self.assertEqual(second.call_ids, [row.call_id for row in rows])
        self.assertEqual([row.flags for row in rows], [["cache_hit"], ["cache_hit"]])
        self.assertEqual([row.cached_from for row in rows], [row.call_id for row in first_rows])
        self.assertEqual({(row.system, row.prompt_version, row.input_tokens, row.output_tokens) for row in rows},
                         {("C", "test_v1", 0, 0)})

    def test_rejected_replies_are_not_written_and_are_asked_again(self) -> None:
        """读不了的、未知动作、参数不对、被结果检查拒掉的回复不写；被接受的照写。重放时只有没写的那几步重新发出去。"""

        def check(result: dict) -> None:
            if result.get("answer") != 1:
                raise ValueError("answer 必须是 1")

        replies = [
            "这不是 JSON",
            _reply("nope", {}),
            _reply("echo", {"wrong": 1}),
            _reply("echo", {"text": "a"}),
            _reply("finish", {"answer": 2}),
            _reply("finish", {"answer": 1}),
        ]
        first, first_script, _ = self.run_with_cache(replies, max_steps=6, check_result=check)
        self.assertEqual(
            [s.status for s in first.steps],
            ["invalid_reply", "unknown_action", "bad_args", "ok", "result_rejected", "finished"],
        )
        # Replay with the same replies: the four corrected steps are asked again (same request, nothing cached),
        # the accepted action and the accepted finish hit.
        second, second_script, rows = self.run_with_cache(replies[:3] + replies[4:5], max_steps=6, check_result=check)
        self.assertEqual(len(second_script.requests), 4)
        self.assertEqual(second_script.requests, [first_script.requests[i] for i in (0, 1, 2, 4)])
        self.assertEqual([row.flags for row in rows], [[], [], [], ["cache_hit"], [], ["cache_hit"]])
        self.assertEqual(_strip_call_ids(second.steps), _strip_call_ids(first.steps))

    def test_a_cut_off_reply_used_by_the_guard_is_replayed_with_its_flag(self) -> None:
        """guarded：被截断、但第一个完整动作照用的回复是“被接受的”，写进缓存；命中时 truncated 原样带回来，解析结果相同。"""
        made_up = _reply("echo", {"text": "a"}) + '\n{"thought": "编的'
        replies = [(made_up, "length"), _reply("finish", {"done": 1})]
        first, _, first_rows = self.run_with_cache(replies, guarded=True)
        self.assertEqual(first_rows[0].flags, ["truncated"])
        second, script, rows = self.run_with_cache([], guarded=True)
        self.assertEqual(script.requests, [])
        self.assertEqual(rows[0].flags, ["truncated", "cache_hit"])
        self.assertTrue(second.steps[0].trailing_ignored)
        self.assertEqual(_strip_call_ids(second.steps), _strip_call_ids(first.steps))
        # Unguarded, the same cut-off reply is unreadable: not written, so a fresh cache-less replay asks again.
        self.cache.close()
        self.cache = JudgeCache(self.dir / "other.sqlite3")
        self.addCleanup(self.cache.close)
        self.run_with_cache(replies + [_reply("finish", {"done": 1})])
        _, script, _ = self.run_with_cache([(made_up, "length"), _reply("finish", {"done": 1})])
        self.assertEqual(len(script.requests), 1)  # the cut-off step goes out again; the finish after it hits

    def test_cache_not_before_from_the_context_reaches_every_step(self) -> None:
        replies = [_reply("echo", {"text": "a"}), _reply("finish", {"answer": 1})]
        self.run_with_cache(replies)
        seen: list[tuple] = []
        real_chat = agent_loop.chat

        def spy(messages, **kwargs):  # noqa: ANN001
            seen.append((kwargs["cache"], kwargs["cache_not_before"]))
            return real_chat(messages, **kwargs)

        cutoff = datetime.now(timezone.utc) + timedelta(hours=1)
        self.runs += 1
        ctx = RunContext(
            run_id="late", ledger=Ledger(self.dir / "late.jsonl"), chat_config=_chat_config(), out_dir=self.dir,
            judge_cache=self.cache, cache_not_before=cutoff,
        )
        script = _Script(list(replies))
        with mock.patch("app.relations.llm.urllib_request.urlopen", side_effect=script), \
                mock.patch.object(agent_loop, "chat", side_effect=spy):
            run_agent(ctx=ctx, system_prompt="系统提示词", task="任务说明", tools={"echo": lambda text, times=1: {}},
                      system="C", prompt_version="test_v1", max_steps=6, max_observation_chars=1000)
        self.assertEqual(seen, [(self.cache, cutoff)] * 2)
        self.assertEqual(len(script.requests), 2)  # everything cached was written before the cutoff


if __name__ == "__main__":
    unittest.main()
