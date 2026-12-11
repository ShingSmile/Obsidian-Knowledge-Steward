"""W13：互链取舍（`app.writeback.link_select`）和它接进线上分析（`analyze._Run._compile`）。

测试名里的 `t1`…`t9` 对应 W13 卡“任务方案与取舍”第 10 节“必须有的测试”的编号。笔记内容全是编造的。
接进分析的用例用 `test_writeback_analyze` 的夹具（临时库、假向量、假对话，产品库在临时目录里），只是把
`KS_RELATION_LINK_SELECT` 去掉（默认开）。假对话认出取舍请求（看 system 消息），按旧章节里的
“取舍：留新 / 留旧 / 不留”作答，没有标记的按“留新”。
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest import mock
import urllib.error

from app.config import Settings
from app.contracts.writeback import ItemStatus, Relation
from app.indexing.store import connect_sqlite
from app.relations import materials
from app.relations.judge_cache import JudgeCache
from app.relations.ledger import Ledger
from app.relations.llm import ChatModelConfig
from app.writeback import analyze, link_select
from app.writeback.analyze import AnalysisResult, AnalyzeDeps, AnalyzeRejected, analyze_note
from app.writeback.compile import JudgedPair, SectionInput
from app.writeback.fingerprint import marker_token
from app.writeback.jobs import counts_from_result
from app.writeback.link_select import (
    GAIN_MAX_CHARS,
    PREFIX_FROM_NEW,
    PREFIX_FROM_OLD,
    PROMPT_PATH,
    PROMPT_PATHS,
    PROMPT_VERSION,
    PROMPT_VERSION_NO_THINKING,
    LinkToSelect,
    LinkVerdict,
    build_user_message,
    clean_gain,
    display_order,
    load_prompt,
    parse_decisions,
    prompt_version_for,
    select_links,
)
from app.writeback.store import list_relation_proposals, load_relation_proposal, update_item
from tests.test_writeback_analyze import (
    CHAT_MODEL,
    CHAT_USAGE,
    CONTENT_PROBES,
    ENV,
    LINK_SELECT_PROMPT,
    LINK_SELECT_PROMPT_NO_THINKING,
    LINK_SELECT_PROMPTS,
    PHASE_NAMES,
    PRICES,
    FakeChat,
    _Base,
    _note,
    select_gain,
)

SELECT_KEYS = ("links_select_on", "links_select_input", "links_not_selected", "links_select_failed")
SELECT_ENV = {key: value for key, value in ENV.items() if key != "KS_RELATION_LINK_SELECT"}  # 默认开
FIXED_PROPOSAL_ID = "prop_00000000w13a"

KEEP_NEW = "\n\n取舍：留新"
KEEP_OLD = "\n\n取舍：留旧"
DROP = "\n\n取舍：不留"


def _select_counts(result: AnalysisResult) -> tuple[int, ...]:
    """（开关，送去取舍的对数，没留的对数，失败）"""
    return tuple(getattr(result, key) for key in SELECT_KEYS)


def _link(new_heading: str, old_path: str, *, new_text: str = "新章节正文", old_text: str = "旧章节正文") -> LinkToSelect:
    return LinkToSelect(
        new_note_path="收件箱/新.md",
        new_heading_path=new_heading,
        new_text=new_text,
        old_note_path=old_path,
        old_heading_path=f"{old_path} 的小节",
        old_text=old_text,
    )


def _decisions(*entries: dict) -> str:
    return json.dumps({"decisions": list(entries)}, ensure_ascii=False)


# ---------------------------------------------------------------- t1：parse_decisions


class ParseDecisionsTests(unittest.TestCase):
    def test_t1_normal_reply_both_directions(self) -> None:
        verdicts = parse_decisions(
            _decisions(
                {"candidate": 1, "keep": True, "from": "new", "gain": "新章节只提了令牌桶，旧笔记有压测数字"},
                {"candidate": 2, "keep": False},
                {"candidate": 3, "keep": True, "from": "old", "gain": "旧笔记留了冷启动的问题，这里给了做法"},
            ),
            3,
        )
        self.assertEqual(
            verdicts,
            (
                LinkVerdict(keep=True, gap_side="new", gain="新章节只提了令牌桶，旧笔记有压测数字"),
                LinkVerdict(keep=False, gap_side=None, gain=None),
                LinkVerdict(keep=True, gap_side="old", gain="旧笔记留了冷启动的问题，这里给了做法"),
            ),
        )
        self.assertEqual(verdicts[0].sentence, PREFIX_FROM_NEW + "新章节只提了令牌桶，旧笔记有压测数字")
        self.assertIsNone(verdicts[1].sentence)
        self.assertEqual(verdicts[2].sentence, PREFIX_FROM_OLD + "旧笔记留了冷启动的问题，这里给了做法")
        self.assertEqual((PREFIX_FROM_NEW, PREFIX_FROM_OLD), ("读这一节时：", "读旧笔记那一节时："))

    def test_t1_missing_number_is_not_kept(self) -> None:
        verdicts = parse_decisions(_decisions({"candidate": 2, "keep": True, "from": "new", "gain": "有数据"}), 3)
        self.assertEqual([verdict.keep for verdict in verdicts], [False, True, False])

    def test_t1_duplicate_number_uses_the_first(self) -> None:
        verdicts = parse_decisions(
            _decisions(
                {"candidate": 1, "keep": False},
                {"candidate": 1, "keep": True, "from": "new", "gain": "后面这条不算"},
                {"candidate": 2, "keep": True, "from": "old", "gain": "第一次"},
                {"candidate": "2", "keep": False},
            ),
            2,
        )
        self.assertEqual(verdicts, (LinkVerdict(False, None, None), LinkVerdict(True, "old", "第一次")))

    def test_t1_keep_must_be_json_true(self) -> None:
        for keep in ("true", 1, "yes", None):
            with self.subTest(keep=keep):
                verdicts = parse_decisions(_decisions({"candidate": 1, "keep": keep, "from": "new", "gain": "有数据"}), 1)
                self.assertEqual(verdicts, (LinkVerdict(False, None, None),))

    def test_t1_invalid_from_is_not_kept(self) -> None:
        for side in ("both", "New", "", None, 1):
            with self.subTest(side=side):
                verdicts = parse_decisions(_decisions({"candidate": 1, "keep": True, "from": side, "gain": "有数据"}), 1)
                self.assertEqual(verdicts, (LinkVerdict(False, None, None),))
        missing = parse_decisions(_decisions({"candidate": 1, "keep": True, "gain": "有数据"}), 1)
        self.assertEqual(missing, (LinkVerdict(False, None, None),))

    def test_t1_empty_or_blank_gain_is_not_kept(self) -> None:
        for gain in ("", "   ", "\n\t 　", None, 42):
            with self.subTest(gain=gain):
                verdicts = parse_decisions(_decisions({"candidate": 1, "keep": True, "from": "old", "gain": gain}), 1)
                self.assertEqual(verdicts, (LinkVerdict(False, None, None),))

    def test_t1_gain_with_newlines_is_squashed_and_long_gain_is_cut(self) -> None:
        verdicts = parse_decisions(
            _decisions({"candidate": 1, "keep": True, "from": "new", "gain": "  新章节缺数据，\n\n  旧笔记\t有压测   结果 \n"}), 1
        )
        self.assertEqual(verdicts[0].gain, "新章节缺数据， 旧笔记 有压测 结果")
        long_gain = "字" * (GAIN_MAX_CHARS + 30)
        verdicts = parse_decisions(_decisions({"candidate": 1, "keep": True, "from": "new", "gain": long_gain}), 1)
        self.assertEqual(verdicts[0].gain, "字" * GAIN_MAX_CHARS + "…")
        self.assertEqual(GAIN_MAX_CHARS, 200)
        exact = "字" * GAIN_MAX_CHARS
        self.assertEqual(clean_gain(exact), exact)  # 刚好 200 字不截

    def test_t1_not_json_is_none(self) -> None:
        for text in ("这不是 JSON", "", "{\"decisions\": [", "```json\n{oops}\n```"):
            with self.subTest(text=text):
                self.assertIsNone(parse_decisions(text, 2))

    def test_t1_wrong_shape_is_none(self) -> None:
        for payload in ([], {"judgments": []}, {"decisions": {"candidate": 1}}, {"decisions": None}, "decisions", 3):
            with self.subTest(payload=payload):
                self.assertIsNone(parse_decisions(json.dumps(payload), 2))

    def test_t1_numbers_as_digit_strings_code_fence_and_out_of_range(self) -> None:
        text = "```json\n" + _decisions(
            {"candidate": " 2 ", "keep": True, "from": "old", "gain": "字符串编号"},
            {"candidate": 0, "keep": True, "from": "new", "gain": "范围外"},
            {"candidate": 9, "keep": True, "from": "new", "gain": "范围外"},
            {"candidate": True, "keep": True, "from": "new", "gain": "布尔不算编号"},
            {"candidate": 1.0, "keep": True, "from": "new", "gain": "小数不算编号"},
            "不是对象",
        ) + "\n```"
        verdicts = parse_decisions(text, 2)
        self.assertEqual(verdicts, (LinkVerdict(False, None, None), LinkVerdict(True, "old", "字符串编号")))
        self.assertEqual(parse_decisions(_decisions(), 0), ())


# ---------------------------------------------------------------- t2：build_user_message


class BuildUserMessageTests(unittest.TestCase):
    def test_t2_numbering_is_continuous_across_new_sections(self) -> None:
        # 输入里两个新章节交错出现：按新章节分组（按第一次出现的顺序），候选全篇从 1 连续编号。
        links = [_link("新 > 甲", "旧/一.md"), _link("新 > 乙", "旧/二.md"), _link("新 > 甲", "旧/三.md")]
        links[1] = replace(links[1], new_text="乙的正文")
        message = build_user_message(links)
        self.assertEqual(display_order(links), [0, 2, 1])
        numbers = [int(line.removeprefix("## 候选 ")) for line in message.splitlines() if line.startswith("## 候选 ")]
        self.assertEqual(numbers, [1, 2, 3])
        # 候选 1、2 在“新 > 甲”下面，候选 3 在“新 > 乙”下面。
        jia, yi = message.index("- 章节位置：新 > 甲"), message.index("- 章节位置：新 > 乙")
        self.assertLess(jia, message.index("## 候选 1"))
        self.assertLess(message.index("## 候选 2"), yi)
        self.assertLess(yi, message.index("## 候选 3"))
        self.assertLess(message.index("- 所在笔记：旧/三.md"), yi)
        self.assertTrue(message.startswith("新笔记：收件箱/新.md"))
        last = message.splitlines()[-1]
        self.assertIn("json", last)
        self.assertIn("3 个候选", last)

    def test_t2_each_new_section_text_appears_once(self) -> None:
        jia = "甲章节的正文，独一无二的一句。"
        links = [_link("新 > 甲", f"旧/{n}.md", new_text=jia) for n in range(3)]
        message = build_user_message(links)
        self.assertEqual(message.count(jia), 1)
        self.assertEqual(message.count("# 新章节 "), 1)
        self.assertEqual(message.count("## 候选 "), 3)

    def test_t2_texts_over_the_judge_limit_are_cut_and_marked(self) -> None:
        limit = materials._V2_SECTION_MAX_CHARS
        self.assertIs(link_select.SECTION_MAX_CHARS, limit)  # 和判断器材料包同一个上限
        long_new, long_old = "新" * (limit + 7), "旧" * (limit + 1)
        message = build_user_message([_link("新 > 甲", "旧/一.md", new_text=long_new, old_text=long_old)])
        self.assertIn(f"- 正文（已截断：原文共 {limit + 7} 字，这里只有前 {limit} 字）：\n{'新' * limit}\n", message)
        self.assertIn(f"- 正文（已截断：原文共 {limit + 1} 字，这里只有前 {limit} 字）：\n{'旧' * limit}\n", message)
        self.assertNotIn("新" * (limit + 1), message)
        self.assertNotIn("旧" * (limit + 1), message)
        exact = build_user_message([_link("新 > 甲", "旧/一.md", new_text="新" * limit)])
        self.assertNotIn("已截断", exact)
        self.assertIn(f"- 正文：\n{'新' * limit}\n", exact)

    def test_t2_no_judge_reason_or_confidence(self) -> None:
        # 分析里送去取舍的输入由 `_link_to_select` 从章节对造：判断器的理由和把握都不带。
        pair = JudgedPair(
            relation="link",
            new_section=SectionInput(note_path="收件箱/新.md", text="## 甲\n新的正文", heading_path=None),
            old_section=SectionInput(note_path="旧/一.md", text="## 乙\n旧的正文", heading_path="一 > 乙"),
            confidence=0.8765,
            reason="判断器说两段互补的理由",
        )
        message = build_user_message([analyze._link_to_select(pair)])
        for probe in ("判断器说两段互补的理由", "0.8765", "把握", "理由"):
            self.assertNotIn(probe, message)
        self.assertIn("- 章节位置：（开头部分）", message)  # 新章节没有标题路径
        self.assertIn("- 章节位置：一 > 乙", message)
        self.assertIn("## 甲\n新的正文", message)

    def test_t2_rejects_empty_input_and_mixed_new_notes(self) -> None:
        with self.assertRaises(ValueError):
            build_user_message([])
        with self.assertRaises(ValueError):
            build_user_message([_link("甲", "旧/一.md"), replace(_link("乙", "旧/二.md"), new_note_path="别的.md")])


# ---------------------------------------------------------------- select_links 本身（重试、对应、轨迹）


class _Reply:
    def __init__(self, payload: bytes) -> None:
        self._payload = payload

    def __enter__(self) -> "_Reply":
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def read(self) -> bytes:
        return self._payload


class ScriptedChat:
    """替换 `urlopen`：按 `script` 依次作答。元素是 `(content, finish_reason)`，或者一个要抛的异常。"""

    def __init__(self, script: list) -> None:
        self.script = list(script)
        self.requests: list[dict] = []

    def __call__(self, request, timeout=None):  # noqa: ANN001
        self.requests.append(json.loads(request.data.decode("utf-8")))
        step = self.script.pop(0)
        if isinstance(step, BaseException):
            raise step
        content, finish_reason = step
        body = {"choices": [{"message": {"content": content}, "finish_reason": finish_reason}], "usage": dict(CHAT_USAGE)}
        return _Reply(json.dumps(body, ensure_ascii=False).encode("utf-8"))


class SelectLinksTests(unittest.TestCase):
    CONFIG = ChatModelConfig(provider="fake", base_url="https://chat.invalid/v1", api_key="k", model=CHAT_MODEL)

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.out = Path(tmp.name) / "run"
        self.ledger = Ledger(self.out / "ledger.jsonl")
        patcher = mock.patch("app.relations.llm._RETRY_BASE_DELAY_SECONDS", 0.0)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_select(self, links: list[LinkToSelect], script: list) -> tuple:
        chat = ScriptedChat(script)
        with mock.patch("app.relations.llm.urllib_request.urlopen", side_effect=chat):
            selection = select_links(
                links, chat_config=self.CONFIG, ledger=self.ledger, run_id="run-1",
                new_note_key="收件箱/新.md", out_dir=self.out,
            )
        return selection, chat

    def traces(self) -> list[dict]:
        path = self.out / "traces.jsonl"
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []

    def test_verdicts_follow_the_input_order_not_the_display_order(self) -> None:
        links = [_link("新 > 甲", "旧/一.md"), replace(_link("新 > 乙", "旧/二.md"), new_text="乙"), _link("新 > 甲", "旧/三.md")]
        # 显示顺序：候选 1 = 旧/一，候选 2 = 旧/三，候选 3 = 旧/二。
        reply = _decisions(
            {"candidate": 1, "keep": True, "from": "new", "gain": "一"},
            {"candidate": 2, "keep": False},
            {"candidate": 3, "keep": True, "from": "old", "gain": "二"},
        )
        selection, chat = self.run_select(links, [(reply, "stop")])
        self.assertEqual(selection.status, "ok")
        self.assertEqual(
            selection.verdicts,
            (LinkVerdict(True, "new", "一"), LinkVerdict(True, "old", "二"), LinkVerdict(False, None, None)),
        )
        self.assertEqual(len(chat.requests), 1)
        messages = chat.requests[0]["messages"]
        self.assertEqual(messages[0], {"role": "system", "content": LINK_SELECT_PROMPT})
        self.assertEqual(messages[1], {"role": "user", "content": build_user_message(links)})
        self.assertEqual(selection.call_ids, tuple(row.call_id for row in self.ledger.records()))

    def test_bad_reply_is_retried_once_then_fails(self) -> None:
        selection, chat = self.run_select([_link("甲", "旧/一.md")], [("不是 JSON", "stop"), ('{"judgments": []}', "stop")])
        self.assertEqual((selection.status, selection.verdicts), ("failed", ()))
        self.assertEqual(len(chat.requests), 2)
        self.assertEqual(len(selection.call_ids), 2)
        self.assertEqual([trace["attempt"] for trace in self.traces()], [1, 2])

    def test_truncated_reply_is_retried(self) -> None:
        good = _decisions({"candidate": 1, "keep": True, "from": "new", "gain": "有数据"})
        selection, chat = self.run_select([_link("甲", "旧/一.md")], [(good, "length"), (good, "stop")])
        self.assertEqual(selection.status, "ok")
        self.assertEqual(selection.verdicts, (LinkVerdict(True, "new", "有数据"),))
        self.assertEqual(len(chat.requests), 2)
        self.assertEqual([trace["parsed"] is None for trace in self.traces()], [True, False])

    def test_request_failure_is_not_called_again(self) -> None:
        # chat() 自己重试 2 次（3 次 HTTP 尝试都进账本）后返回失败；取舍不再调第二轮。
        errors = [urllib.error.HTTPError("https://chat.invalid", 503, "down", None, None) for _ in range(3)]
        selection, chat = self.run_select([_link("甲", "旧/一.md")], errors)
        self.assertEqual((selection.status, selection.verdicts), ("failed", ()))
        self.assertEqual(len(chat.requests), 3)
        self.assertEqual(len(selection.call_ids), 1)
        rows = self.ledger.records()
        self.assertEqual([row.status for row in rows], ["failed"] * 3)
        self.assertEqual(len(self.traces()), 1)

    def test_ledger_rows_and_trace_lines(self) -> None:
        good = _decisions({"candidate": 1, "keep": True, "from": "old", "gain": "有做法"})
        self.run_select([_link("甲", "旧/一.md")], [("不是 JSON", "stop"), (good, "stop")])
        rows = self.ledger.records()
        self.assertEqual(len(rows), 2)
        for row in rows:
            self.assertEqual(
                (row.kind, row.system, row.prompt_version, row.new_note_key, row.run_id, row.model),
                ("chat", "B", "link_select_v1", "收件箱/新.md", "run-1", CHAT_MODEL),
            )
        traces = self.traces()
        self.assertEqual([trace["system"] for trace in traces], ["link_select", "link_select"])
        self.assertEqual([trace["call_id"] for trace in traces], [row.call_id for row in rows])
        self.assertEqual(traces[1]["parsed"], [{"keep": True, "gap_side": "old", "gain": "有做法"}])
        self.assertEqual(set(traces[0]), {
            "run_id", "system", "new_note_key", "attempt", "call_id", "status", "flags", "messages", "raw_response", "parsed",
        })

    def test_empty_input_makes_no_call(self) -> None:
        selection, chat = self.run_select([], [])
        self.assertEqual((selection.status, selection.verdicts, selection.call_ids), ("ok", (), ()))
        self.assertEqual(chat.requests, [])
        self.assertFalse(self.out.exists())

    # E3a：取舍那一次调用单独关掉思考。

    # sha256 of the request body the pre-E3a code (ca21607) sent for [_link("甲", "旧/一.md")] with CONFIG.
    PRE_E3A_BODY_SHA256 = "135126279aea68a3135aa3d29da1227a78293464248164ef98edfb0602e4cab4"

    def bodies(self, thinking: str | None, script: list) -> list[bytes]:
        chat = ScriptedChat(script)
        sent: list[bytes] = []

        def urlopen(request, timeout=None):  # noqa: ANN001
            sent.append(request.data)
            return chat(request, timeout)

        with mock.patch("app.relations.llm.urllib_request.urlopen", side_effect=urlopen):
            select_links(
                [_link("甲", "旧/一.md")], chat_config=self.CONFIG, ledger=self.ledger, run_id="run-1",
                new_note_key="收件箱/新.md", out_dir=self.out, thinking=thinking,
            )
        return sent

    def test_e3a_default_request_body_is_the_pre_e3a_bytes(self) -> None:
        import hashlib

        [body] = self.bodies(None, [(_decisions({"candidate": 1, "keep": False}), "stop")])
        self.assertEqual(hashlib.sha256(body).hexdigest(), self.PRE_E3A_BODY_SHA256)

    def test_e3a_thinking_disabled_adds_that_key_and_e3c_swaps_the_prompt_on_every_attempt(self) -> None:
        """关掉思考时每一次尝试的请求体 = 带思考时的请求体，只是系统消息换成 v2 的原文（E3c）、末尾多 thinking 那一项。"""
        good = _decisions({"candidate": 1, "keep": False})
        [default] = self.bodies(None, [(good, "stop")])
        off = self.bodies("disabled", [("不是 JSON", "stop"), (good, "stop")])  # the second ask carries it too
        self.assertEqual(len(off), 2)
        v1_json = json.dumps(LINK_SELECT_PROMPT, ensure_ascii=False).encode("utf-8")
        v2_json = json.dumps(LINK_SELECT_PROMPT_NO_THINKING, ensure_ascii=False).encode("utf-8")
        self.assertEqual(default.count(v1_json), 1)
        for body in off:
            self.assertEqual(body, default.replace(v1_json, v2_json)[:-1] + b', "thinking": {"type": "disabled"}}')
        self.assertIsNone(self.CONFIG.thinking)  # the caller's config is not changed

    # E3c：关掉思考时用 link_select_v2。

    # sha256 of link_select_v1.md as committed before E3c (f148715): the with-thinking system message.
    V1_PROMPT_SHA256 = "16b93265ecbc7d084290eb6b5eef095697dc00323e22be118d0fd8c25a5ad1ab"

    def test_e3c_with_thinking_the_messages_and_version_are_the_ones_before(self) -> None:
        """【测】带思考（默认）时系统消息是 v1 的原文（文件和 E3c 之前逐字节相同），请求体和 E3a 之前逐字节相同，
        账本行的版本号是 link_select_v1，轨迹里的消息也是 v1。"""
        [body] = self.bodies(None, [(_decisions({"candidate": 1, "keep": False}), "stop")])
        self.assertEqual(hashlib.sha256(body).hexdigest(), self.PRE_E3A_BODY_SHA256)
        self.assertEqual(hashlib.sha256(PROMPT_PATH.read_bytes()).hexdigest(), self.V1_PROMPT_SHA256)
        self.assertEqual(PROMPT_PATH, PROMPT_PATHS["link_select_v1"])
        self.assertEqual(json.loads(body)["messages"][0], {"role": "system", "content": LINK_SELECT_PROMPT})
        self.assertEqual([row.prompt_version for row in self.ledger.records()], ["link_select_v1"])
        self.assertEqual([trace["messages"][0]["content"] for trace in self.traces()], [LINK_SELECT_PROMPT])

    def test_e3c_thinking_disabled_sends_the_v2_text_and_records_link_select_v2(self) -> None:
        """【测】关掉思考时系统消息是 v2 的原文、版本号是 link_select_v2：每一次尝试（含不合格后的重试）的请求、
        账本行、轨迹都是；user 段不变，结论照常对应。"""
        links = [_link("甲", "旧/一.md")]
        good = _decisions({"candidate": 1, "new_gap": "依据", "keep": True, "from": "new", "gain": "有数据"})
        chat = ScriptedChat([("不是 JSON", "stop"), (good, "stop")])
        with mock.patch("app.relations.llm.urllib_request.urlopen", side_effect=chat):
            selection = select_links(
                links, chat_config=self.CONFIG, ledger=self.ledger, run_id="run-1",
                new_note_key="收件箱/新.md", out_dir=self.out, thinking="disabled",
            )
        self.assertEqual((selection.status, selection.verdicts), ("ok", (LinkVerdict(True, "new", "有数据"),)))
        v2 = PROMPT_PATHS["link_select_v2"].read_text(encoding="utf-8")
        self.assertEqual(v2, LINK_SELECT_PROMPT_NO_THINKING)
        self.assertNotEqual(v2, LINK_SELECT_PROMPT)
        self.assertEqual(PROMPT_VERSION_NO_THINKING, "link_select_v2")
        expected = [{"role": "system", "content": v2}, {"role": "user", "content": build_user_message(links)}]
        self.assertEqual([request["messages"] for request in chat.requests], [expected, expected])
        rows = self.ledger.records()
        self.assertEqual([row.prompt_version for row in rows], ["link_select_v2", "link_select_v2"])
        traces = self.traces()
        self.assertEqual([trace["messages"] for trace in traces], [expected, expected])
        self.assertEqual([trace["call_id"] for trace in traces], [row.call_id for row in rows])

    def test_e3c_the_prompt_follows_the_thinking_this_call_is_sent_with(self) -> None:
        """选哪一版看这一次调用实际的思考设置：`chat_config` 本身已经关掉思考、`thinking` 不给时也用 v2。"""
        self.assertEqual(prompt_version_for(None), "link_select_v1")
        self.assertEqual(prompt_version_for("disabled"), "link_select_v2")
        self.assertEqual(load_prompt(), LINK_SELECT_PROMPT)
        self.assertEqual(load_prompt("link_select_v2"), LINK_SELECT_PROMPT_NO_THINKING)
        chat = ScriptedChat([(_decisions({"candidate": 1, "keep": False}), "stop")])
        with mock.patch("app.relations.llm.urllib_request.urlopen", side_effect=chat):
            select_links(
                [_link("甲", "旧/一.md")], chat_config=replace(self.CONFIG, thinking="disabled"), ledger=self.ledger,
                run_id="run-1", new_note_key="收件箱/新.md", out_dir=self.out,
            )
        self.assertEqual(chat.requests[0]["messages"][0]["content"], LINK_SELECT_PROMPT_NO_THINKING)
        self.assertEqual(chat.requests[0]["thinking"], {"type": "disabled"})
        self.assertEqual([row.prompt_version for row in self.ledger.records()], ["link_select_v2"])

    # E4a：判断缓存

    def run_cached(self, links: list[LinkToSelect], script: list, cache: JudgeCache, **kwargs) -> tuple:
        chat = ScriptedChat(script)
        with mock.patch("app.relations.llm.urllib_request.urlopen", side_effect=chat):
            selection = select_links(
                links, chat_config=self.CONFIG, ledger=self.ledger, run_id="run-1",
                new_note_key="收件箱/新.md", out_dir=self.out, cache=cache, **kwargs,
            )
        return selection, chat

    def open_cache(self, name: str = "judge_cache") -> JudgeCache:
        cache = JudgeCache(self.out.parent / f"{name}.sqlite3")
        self.addCleanup(cache.close)
        return cache

    def test_e4a_the_same_input_a_second_time_sends_nothing_and_gives_the_same_verdicts(self) -> None:
        """【测】同样的输入第二次调用不发请求，结论相同。只有合格的回复被写进去（第一次不是 JSON 的那条没写）。"""
        cache = self.open_cache()
        links = [_link("新 > 甲", "旧/一.md"), _link("新 > 甲", "旧/二.md")]
        good = _decisions({"candidate": 1, "keep": True, "from": "new", "gain": "一"}, {"candidate": 2, "keep": False})
        first, chat = self.run_cached(links, [("不是 JSON", "stop"), (good, "stop")], cache)
        self.assertEqual((first.status, len(chat.requests)), ("ok", 2))
        second, chat = self.run_cached(links, [], cache)
        self.assertEqual(chat.requests, [])
        self.assertEqual((second.status, second.verdicts), (first.status, first.verdicts))
        rows = self.ledger.records()
        self.assertEqual([row.flags for row in rows], [[], [], ["cache_hit"]])
        self.assertEqual(rows[2].cached_from, rows[1].call_id)
        self.assertEqual(second.call_ids, (rows[2].call_id,))
        self.assertEqual(self.traces()[-1]["parsed"], self.traces()[1]["parsed"])
        # A different input is a different request.
        _third, chat = self.run_cached(links[:1], [(_decisions({"candidate": 1, "keep": False}), "stop")], cache)
        self.assertEqual(len(chat.requests), 1)

    def test_e4a_failed_selections_are_not_written(self) -> None:
        """不合格的、请求失败的回复不写，同样的输入再来一遍全部重问。E3d 起的例外：带思考、被截断的第一次写进去，
        所以“两次都被截断”时再来一遍只重问第二问（不带思考、被截断的那次照旧不写）；不带思考时两次都重问。"""
        links = [_link("甲", "旧/一.md")]
        cut_off = (_decisions({"candidate": 1, "keep": False}), "length")
        cases = {
            "two bad replies": ([("不是 JSON", "stop"), ('{"judgments": []}', "stop")], {}, 2),
            "cut off twice without thinking": ([cut_off] * 2, {"thinking": "disabled"}, 2),
            "request failed": ([urllib.error.HTTPError("https://chat.invalid", 503, "down", None, None)] * 3, {}, 3),
            "cut off with thinking, then without (E3d)": ([cut_off] * 2, {}, 1),
        }
        for index, (name, (script, kwargs, asked_again)) in enumerate(cases.items()):
            with self.subTest(case=name):
                cache = self.open_cache(f"failed-{index}")
                selection, _ = self.run_cached(links, list(script), cache, **kwargs)
                self.assertEqual(selection.status, "failed")
                again, chat = self.run_cached(links, list(script), cache, **kwargs)
                self.assertEqual((again.status, len(chat.requests)), ("failed", asked_again))

    def test_e4a_cache_and_cut_off_time_reach_chat(self) -> None:
        cache = self.open_cache()
        cutoff = datetime.now(timezone.utc)
        reply = (_decisions({"candidate": 1, "keep": False}), "stop")
        with mock.patch.object(link_select, "chat", wraps=link_select.chat) as spy:
            self.run_cached([_link("甲", "旧/一.md")], [reply], cache, cache_not_before=cutoff)
        self.assertEqual((spy.call_args.kwargs["cache"], spy.call_args.kwargs["cache_not_before"]), (cache, cutoff))
        with mock.patch.object(link_select, "chat", wraps=link_select.chat) as spy:
            self.run_select([_link("甲", "旧/一.md")], [reply])
        self.assertEqual((spy.call_args.kwargs["cache"], spy.call_args.kwargs["cache_not_before"]), (None, None))

    # E3d：带思考的那一次写不完时，第二次换成不带思考、v2。

    GOOD = _decisions({"candidate": 1, "keep": True, "from": "new", "gain": "有数据"})
    # 被截断的两种回复：写了一半的 JSON；一个字的正文都没有（推理把输出上限用完了，`chat()` 给的文字是 None）。
    CUT_OFF = {"with_text": '{"decisions": [{"candidate": 1, "keep": tr', "no_text": ""}

    def run_raw(self, links: list[LinkToSelect], script: list, **kwargs) -> tuple:
        """和 `run_select` 一样，另外按顺序记下每个请求体的原样字节。`kwargs` 原样传给 `select_links`
        （可以换 `chat_config`、给 `thinking` / `cache`）。"""
        chat = ScriptedChat(script)
        sent: list[bytes] = []

        def urlopen(request, timeout=None):  # noqa: ANN001
            sent.append(request.data)
            return chat(request, timeout)

        arguments = {"chat_config": self.CONFIG, **kwargs}
        with mock.patch("app.relations.llm.urllib_request.urlopen", side_effect=urlopen):
            selection = select_links(
                links, ledger=self.ledger, run_id="run-1", new_note_key="收件箱/新.md", out_dir=self.out, **arguments,
            )
        return selection, sent

    def test_e3d_cut_off_with_thinking_asks_again_without_thinking_and_with_v2(self) -> None:
        """【测】第一次带思考且被截断：第二次的请求体关掉了思考、系统消息是 v2 的原文（user 段不变；就是
        `thinking="disabled"` 时发的那一份），账本两行的版本号依次是 v1、v2，轨迹里的消息是各自实际发的；第二次合格
        就返回它的结论。第一次的回复有文字、没有文字都一样。【测】不带缓存和带缓存（第一次见到这个输入）发出去的请求相同。"""
        links = [_link("甲", "旧/一.md")]
        v1_json = json.dumps(LINK_SELECT_PROMPT, ensure_ascii=False).encode("utf-8")
        v2_json = json.dumps(LINK_SELECT_PROMPT_NO_THINKING, ensure_ascii=False).encode("utf-8")
        v1_messages = [{"role": "system", "content": LINK_SELECT_PROMPT}, {"role": "user", "content": build_user_message(links)}]
        v2_messages = [{"role": "system", "content": LINK_SELECT_PROMPT_NO_THINKING}, v1_messages[1]]
        for name, cut_off in self.CUT_OFF.items():
            for cached in (False, True):
                with self.subTest(first_reply=name, cache=cached):
                    rows_start, traces_start = len(self.ledger.records()), len(self.traces())
                    cache = self.open_cache(f"switch-{name}") if cached else None
                    selection, sent = self.run_raw(links, [(cut_off, "length"), (self.GOOD, "stop")], cache=cache)
                    self.assertEqual((selection.status, selection.verdicts), ("ok", (LinkVerdict(True, "new", "有数据"),)))
                    self.assertEqual(len(sent), 2)
                    self.assertEqual(hashlib.sha256(sent[0]).hexdigest(), self.PRE_E3A_BODY_SHA256)  # 第一次照旧
                    self.assertEqual(sent[1], sent[0].replace(v1_json, v2_json)[:-1] + b', "thinking": {"type": "disabled"}}')
                    rows = self.ledger.records()[rows_start:]
                    self.assertEqual([row.prompt_version for row in rows], ["link_select_v1", "link_select_v2"])
                    self.assertEqual([row.flags for row in rows], [["truncated"], []])
                    self.assertEqual(selection.call_ids, tuple(row.call_id for row in rows))
                    traces = self.traces()[traces_start:]
                    self.assertEqual([trace["messages"] for trace in traces], [v1_messages, v2_messages])
                    self.assertEqual([trace["parsed"] is None for trace in traces], [True, False])
                    self.assertEqual(traces[0]["raw_response"], cut_off or None)
        self.assertIsNone(self.CONFIG.thinking)  # the caller's config is not changed

    def test_e3d_a_bad_reply_that_is_not_cut_off_is_asked_again_byte_for_byte(self) -> None:
        """【测】第一次（带思考）不合格但没被截断（不是 JSON、形状不对）：第二次的请求和第一次逐字节相同，账本两行都是
        v1（现有行为）。这时第二次就算被截断也不再问第三次（总共最多两次）。"""
        cases = {
            "not JSON": ([("不是 JSON", "stop"), (self.GOOD, "stop")], "ok"),
            "wrong shape": ([('{"judgments": []}', "stop"), (self.GOOD, "stop")], "ok"),
            "not JSON, then cut off": ([("不是 JSON", "stop"), ("", "length")], "failed"),
        }
        for name, (script, status) in cases.items():
            with self.subTest(case=name):
                rows_start = len(self.ledger.records())
                selection, sent = self.run_raw([_link("甲", "旧/一.md")], script)
                self.assertEqual(selection.status, status)
                self.assertEqual(len(sent), 2)
                self.assertEqual(sent[1], sent[0])
                self.assertEqual(hashlib.sha256(sent[0]).hexdigest(), self.PRE_E3A_BODY_SHA256)
                self.assertEqual([row.prompt_version for row in self.ledger.records()[rows_start:]], ["link_select_v1"] * 2)

    def test_e3d_cut_off_without_thinking_is_asked_again_byte_for_byte(self) -> None:
        """【测】第一次本来就不带思考、被截断：第二次的请求和第一次逐字节相同（都是 v2、都关掉思考，现有行为）。
        `thinking="disabled"` 和 `chat_config` 本身关掉思考两种都是；第一次的回复有文字、没有文字都一样。"""
        ways = {"thinking argument": {"thinking": "disabled"}, "config": {"chat_config": replace(self.CONFIG, thinking="disabled")}}
        for way, kwargs in ways.items():
            for name, cut_off in self.CUT_OFF.items():
                with self.subTest(way=way, first_reply=name):
                    rows_start = len(self.ledger.records())
                    selection, sent = self.run_raw([_link("甲", "旧/一.md")], [(cut_off, "length"), (self.GOOD, "stop")], **kwargs)
                    self.assertEqual((selection.status, selection.verdicts), ("ok", (LinkVerdict(True, "new", "有数据"),)))
                    self.assertEqual(len(sent), 2)
                    self.assertEqual(sent[1], sent[0])
                    first = json.loads(sent[0])
                    self.assertEqual((first["thinking"], first["messages"][0]["content"]),
                                     ({"type": "disabled"}, LINK_SELECT_PROMPT_NO_THINKING))
                    rows = self.ledger.records()[rows_start:]
                    self.assertEqual([row.prompt_version for row in rows], ["link_select_v2"] * 2)

    def test_e3d_after_the_switch_there_is_still_no_third_attempt(self) -> None:
        """换了问法之后照旧最多两次：第二次（不带思考）还是被截断、不合格、请求失败，都直接 failed，不再换回来问。"""
        cut_off = (self.CUT_OFF["no_text"], "length")
        down = urllib.error.HTTPError("https://chat.invalid", 503, "down", None, None)
        cases = {
            "cut off again": ([cut_off, cut_off], 2),
            "not JSON": ([cut_off, ("不是 JSON", "stop")], 2),
            "request failed": ([cut_off, down, down, down], 4),  # chat() 自己的 3 次尝试
        }
        for name, (script, http_requests) in cases.items():
            with self.subTest(case=name):
                rows_start = len(self.ledger.records())
                selection, sent = self.run_raw([_link("甲", "旧/一.md")], script)
                self.assertEqual((selection.status, selection.verdicts, len(selection.call_ids)), ("failed", (), 2))
                self.assertEqual(len(sent), http_requests)
                self.assertNotIn("thinking", json.loads(sent[0]))
                for body in sent[1:]:
                    self.assertEqual(json.loads(body)["thinking"], {"type": "disabled"})
                versions = {row.prompt_version for row in self.ledger.records()[rows_start + 1:]}
                self.assertEqual(versions, {"link_select_v2"})

    def test_e3d_with_a_cache_the_cut_off_reply_is_remembered_and_the_same_input_sends_nothing(self) -> None:
        """【测】带缓存：第一次带思考被截断、第二次合格之后，用同样的输入再调一遍：没有任何 HTTP 请求，结论和上一遍
        相同，账本里是两行命中（版本号 v1、v2；第一行照旧带回 truncated）。第一次的回复有文字、没有文字各一遍；
        命中时拿到的文字和当初一样（没有文字的还是 None，轨迹里的原始回复照旧）。"""
        links = [_link("新 > 甲", "旧/一.md"), _link("新 > 甲", "旧/二.md")]
        good = _decisions({"candidate": 1, "keep": True, "from": "new", "gain": "一"}, {"candidate": 2, "keep": False})
        for name, cut_off in self.CUT_OFF.items():
            with self.subTest(first_reply=name):
                cache = self.open_cache(f"remember-{name}")
                rows_start, traces_start = len(self.ledger.records()), len(self.traces())
                first, chat = self.run_cached(links, [(cut_off, "length"), (good, "stop")], cache)
                self.assertEqual((first.status, len(chat.requests)), ("ok", 2))
                second, chat = self.run_cached(links, [], cache)
                self.assertEqual(chat.requests, [])
                self.assertEqual((second.status, second.verdicts), (first.status, first.verdicts))
                rows = self.ledger.records()[rows_start:]
                self.assertEqual([row.prompt_version for row in rows], ["link_select_v1", "link_select_v2"] * 2)
                self.assertEqual([row.flags for row in rows], [["truncated"], [], ["truncated", "cache_hit"], ["cache_hit"]])
                self.assertEqual([row.cached_from for row in rows[2:]], [row.call_id for row in rows[:2]])
                self.assertEqual(second.call_ids, tuple(row.call_id for row in rows[2:]))
                traces = self.traces()[traces_start:]
                self.assertEqual(len(traces), 4)
                self.assertEqual(traces[2]["raw_response"], cut_off or None)
                for later, earlier in zip(traces[2:], traces[:2]):
                    for field in ("attempt", "flags", "messages", "raw_response", "parsed"):
                        self.assertEqual(later[field], earlier[field], field)


# ---------------------------------------------------------------- 接进分析（t3–t9）

W13_NEW = "收件箱/新.md"
# 两个新章节；甲方案的候选：合并、留下的互链（缺口在新笔记）、不留的互链；乙方案的候选：取代、留下的互链
# （缺口在旧笔记）、不动。每个话题 3 篇旧笔记，召回取前 3 个，所以每个新章节的候选就是同话题的三篇。
MIXED = {
    W13_NEW: _note("甲方案", "甲") + "\n" + _note("乙方案", "乙"),
    "旧/甲合.md": _note("甲合", "甲", "甲合并@0.9"),
    "旧/甲链留.md": _note("甲链留", "甲", "甲互链@0.8", extra=KEEP_NEW),
    "旧/甲链弃.md": _note("甲链弃", "甲", "甲互链@0.7", extra=DROP),
    "旧/乙代.md": _note("乙代", "乙", "乙取代@0.9"),
    "旧/乙链留.md": _note("乙链留", "乙", "乙互链@0.8", extra=KEEP_OLD),
    "旧/乙不动.md": _note("乙不动", "乙", "乙不动@0.5"),
}


def _identity_free(item) -> dict:  # noqa: ANN001
    """条目去掉由提案号和序号推出来的部分（条目号、序号、操作编号、标记里的操作编号），其余字段原样。
    取舍去掉一条互链后，后面条目的序号会前移，这些字段跟着变；比较“逐字段相同”时比的是剩下的全部字段。"""
    data = item.model_dump(mode="json")
    data.pop("item_id")
    data.pop("ordinal")
    for op, raw in zip(item.ops, data["ops"]):
        raw.pop("op_id")
        raw.pop("item_id")
        raw["text"] = raw["text"].replace(marker_token(op.op_id), "<标记>")
    return data


class _SelectBase(_Base):
    notes: dict[str, str] = {}

    def analyze(
        self,
        job_id: str = "job-1",
        *,
        note: str = W13_NEW,
        env: dict[str, str] | None = None,
        prices: dict | None = None,
        phases: list[str] | None = None,
        settings: Settings | None = None,
        proposal_id: str | None = None,
    ) -> AnalysisResult:
        return analyze_note(
            note_path=note,
            settings=settings or self.settings,
            job_id=job_id,
            deps=AnalyzeDeps(
                env={**SELECT_ENV, **(env or {})},
                prices=PRICES if prices is None else prices,
                new_proposal_id=(lambda: proposal_id) if proposal_id else None,
            ),
            on_phase=phases.append if phases is not None else None,
        )

    def write_notes(self, notes: dict[str, str]) -> None:
        for rel, content in notes.items():
            self.write_note(rel, content)

    def settings_with_db(self, name: str) -> Settings:
        return Settings(vault_dir=self.vault, index_db_path=self.tmp / name, relation_live_dir=self.live)

    def proposal_in(self, settings: Settings, proposal_id: str | None):  # noqa: ANN201
        self.assertIsNotNone(proposal_id)
        connection = connect_sqlite(settings.index_db_path)
        self.addCleanup(connection.close)
        return load_relation_proposal(connection, proposal_id)

    def run_off_then_on(self) -> tuple:
        """同一个库各跑一次：开关关着（单独的产品库）、开着（另一个产品库），提案号相同。"""
        off_settings, on_settings = self.settings_with_db("product-off.sqlite3"), self.settings_with_db("product-on.sqlite3")
        off = self.analyze("job-off", env={"KS_RELATION_LINK_SELECT": "off"}, settings=off_settings,
                           proposal_id=FIXED_PROPOSAL_ID)
        self.assertEqual(self.chat.select_requests, [])
        on = self.analyze("job-on", settings=on_settings, proposal_id=FIXED_PROPOSAL_ID)
        return off, on, self.proposal_in(off_settings, off.proposal_id), self.proposal_in(on_settings, on.proposal_id)

    @staticmethod
    def by_old(proposal) -> dict:  # noqa: ANN001
        items = {item.old_section.note_path: item for item in proposal.items}
        assert len(items) == len(proposal.items)
        return items

    def select_rows(self, job_id: str) -> list:
        versions = (PROMPT_VERSION, PROMPT_VERSION_NO_THINKING)  # E3c：带思考 v1，关掉思考 v2
        return [row for row in self.ledger_rows(job_id) if row.prompt_version in versions]


class SelectionAppliedTests(_SelectBase):
    def test_t3_dropped_links_get_no_item_kept_links_get_the_sentence_others_unchanged(self) -> None:
        self.write_notes(MIXED)
        phases: list[str] = []
        off_settings = self.settings_with_db("product-off.sqlite3")
        off = self.analyze("job-off", env={"KS_RELATION_LINK_SELECT": "off"}, settings=off_settings,
                           proposal_id=FIXED_PROPOSAL_ID)
        on = self.analyze("job-on", phases=phases, proposal_id=FIXED_PROPOSAL_ID)
        off_items = self.by_old(self.proposal_in(off_settings, off.proposal_id))
        on_items = self.by_old(self.proposal(on.proposal_id))

        # 开关关着时 6 对全在（三条互链都过了规则）；开着时“不留”的那一条没有条目。
        self.assertEqual(set(off_items), set(MIXED) - {W13_NEW})
        self.assertEqual(set(on_items), set(off_items) - {"旧/甲链弃.md"})
        self.assertEqual(_select_counts(on), (1, 3, 1, 0))
        self.assertEqual(_select_counts(off), (0, 0, 0, 0))
        self.assertEqual(len(on_items), on.items_pending + on.items_recorded)
        self.assertEqual(on.items_pending + on.items_recorded + on.links_not_selected,
                         off.items_pending + off.items_recorded)

        # 留下的互链：reason 是“方向前缀 + 清理过的那句话”，句子对应到自己那一对；别的字段和不做取舍时相同。
        for path, prefix in (("旧/甲链留.md", PREFIX_FROM_NEW), ("旧/乙链留.md", PREFIX_FROM_OLD)):
            item = on_items[path]
            self.assertEqual(item.relation, Relation.LINK)
            self.assertTrue(item.reason.startswith(prefix), item.reason)
            self.assertEqual(item.reason, prefix + clean_gain(select_gain(item.old_section.heading_path)))
            self.assertNotEqual(off_items[path].reason, item.reason)
            self.assertEqual(
                {**_identity_free(item), "reason": None}, {**_identity_free(off_items[path]), "reason": None}
            )
        # 合并、取代、不动：逐字段相同（除了由序号推出来的编号）。
        for path, relation in (("旧/甲合.md", Relation.MERGE), ("旧/乙代.md", Relation.SUPERSEDE),
                               ("旧/乙不动.md", Relation.NONE)):
            self.assertEqual(on_items[path].relation, relation)
            self.assertEqual(_identity_free(on_items[path]), _identity_free(off_items[path]), path)

        # 取舍的请求：一次，三个候选，不带判断器的理由；阶段名不变（取舍算在 compiling 里）；计数进任务的 counts。
        self.assertEqual(len(self.chat.select_requests), 1)
        user = self.chat.select_requests[0]["messages"][1]["content"]
        self.assertEqual(user.count("## 候选 "), 3)
        self.assertNotIn("的判断依据", user)
        self.assertEqual(phases, PHASE_NAMES)
        counts = counts_from_result(on)
        self.assertEqual({key: counts[key] for key in SELECT_KEYS}, dict(zip(SELECT_KEYS, (1, 3, 1, 0))))
        self.assertEqual(on.prompt_version, "b_v3")  # E3b2：线上初判的请求格式

    def test_t3_all_links_dropped_and_nothing_else_means_no_proposal(self) -> None:
        self.write_notes({
            W13_NEW: _note("甲方案", "甲"),
            "旧/一.md": _note("甲一", "甲", "甲互链@0.8", extra=DROP),
            "旧/二.md": _note("甲二", "甲", "甲互链@0.8", extra=DROP),
        })
        result = self.analyze()
        self.assertIsNone(result.proposal_id)
        self.assertEqual(_select_counts(result), (1, 2, 2, 0))
        self.assertEqual((result.items_pending, result.items_recorded, result.items_failed), (0, 0, 0))
        self.assertEqual(list_relation_proposals(self.product()), [])

    def test_t3_result_and_files_outside_the_live_dir_carry_no_note_text(self) -> None:
        self.write_notes(MIXED)
        result = self.analyze()
        dumped = json.dumps(result.to_dict(), ensure_ascii=False)
        for probe in (*CONTENT_PROBES, "取舍：", "点过去能看到"):
            self.assertNotIn(probe, dumped)
        traces = (self.live / "runs" / "job-1" / "traces.jsonl").read_text(encoding="utf-8")
        self.assertIn('"system": "link_select"', traces)
        outside = {
            path.relative_to(self.tmp).as_posix()
            for path in self.tmp.rglob("*")
            if path.is_file() and self.live not in path.parents
        }
        self.assertEqual(outside - {f"vault/{rel}" for rel in MIXED}, {"product.sqlite3"})


class SelectionFailureTests(_SelectBase):
    """t4：取舍失败的三种，分析都照样完成，提案和开关关着时相同（提案号相同，条目逐字段相同）。"""

    def assert_same_as_rules_version(self) -> AnalysisResult:
        self.write_notes(MIXED)
        off, on, off_proposal, on_proposal = self.run_off_then_on()
        self.assertEqual(on_proposal.items, off_proposal.items)
        self.assertEqual((on_proposal.summary, on_proposal.notes, on_proposal.status),
                         (off_proposal.summary, off_proposal.notes, off_proposal.status))
        self.assertEqual(_select_counts(on), (1, 3, 0, 1))
        links = [item for item in on_proposal.items if item.relation == Relation.LINK]
        self.assertEqual(len(links), 3)
        for item in links:  # reason 还是判断器的理由
            self.assertRegex(item.reason, r"^第 \d 个候选的判断依据$")
        return on

    def test_t4_request_failure_falls_back_to_the_rules_version(self) -> None:
        self.chat.select_behaviour = "http_500"
        self.assert_same_as_rules_version()
        rows = self.select_rows("job-on")
        self.assertEqual([row.status for row in rows], ["failed"] * 3)  # chat() 的 3 次尝试，取舍不再调
        self.assertEqual(len(self.chat.select_requests), 3)

    def test_t4_two_replies_that_are_not_json_fall_back_to_the_rules_version(self) -> None:
        self.chat.select_behaviour = "bad_json"
        self.assert_same_as_rules_version()
        self.assertEqual([row.status for row in self.select_rows("job-on")], ["ok", "ok"])
        self.assertEqual(len(self.chat.select_requests), 2)

    def test_t4_two_replies_of_the_wrong_shape_fall_back_to_the_rules_version(self) -> None:
        self.chat.select_behaviour = "wrong_shape"
        self.assert_same_as_rules_version()
        self.assertEqual([row.status for row in self.select_rows("job-on")], ["ok", "ok"])
        self.assertEqual(len(self.chat.select_requests), 2)

    def test_t4_exception_inside_selection_falls_back_to_the_rules_version(self) -> None:
        with mock.patch.object(link_select, "build_user_message", side_effect=RuntimeError("取舍里出了意外")):
            self.assert_same_as_rules_version()
        self.assertEqual(self.chat.select_requests, [])
        self.assertEqual(self.select_rows("job-on"), [])

    def test_t4_reply_cut_off_every_time_also_falls_back(self) -> None:
        self.chat.select_behaviour = "disconnect"
        result = self.assert_same_as_rules_version()
        self.assertEqual(result.usage.chat.failed_calls, 3)


class SwitchTests(_SelectBase):
    def test_t5_switch_off_makes_no_selection_request_and_counts_are_zero(self) -> None:
        self.write_notes(MIXED)
        result = self.analyze(env={"KS_RELATION_LINK_SELECT": " OFF "})
        self.assertGreater(len(self.chat.requests), 0)
        self.assertEqual(self.chat.select_requests, [])
        self.assertEqual(self.select_rows("job-1"), [])
        self.assertEqual(_select_counts(result), (0, 0, 0, 0))
        links = [item for item in self.proposal(result.proposal_id).items if item.relation == Relation.LINK]
        self.assertEqual(len(links), 3)
        for item in links:  # 和 W13 之前一样：reason 是判断器的理由
            self.assertRegex(item.reason, r"^第 \d 个候选的判断依据$")

    def test_t5_switch_values(self) -> None:
        for value in ("", "  ", "on", "ON", "1", "true", "True"):
            with self.subTest(value=value):
                self.assertTrue(analyze._link_select_on({"KS_RELATION_LINK_SELECT": value}))
        self.assertTrue(analyze._link_select_on({}))  # 没有这一项 = 开
        for value in ("off", "Off", "0", "false", "FALSE"):
            with self.subTest(value=value):
                self.assertFalse(analyze._link_select_on({"KS_RELATION_LINK_SELECT": value}))

    def test_t5_invalid_switch_value_is_rejected_before_any_call(self) -> None:
        self.write_notes(MIXED)
        for value in ("yes", "no", "2", "of f", "开"):
            with self.subTest(value=value):
                with self.assertRaises(AnalyzeRejected) as raised:
                    self.analyze(env={"KS_RELATION_LINK_SELECT": value})
                self.assertEqual(raised.exception.reason, "invalid_link_select")
        self.assertEqual((self.chat.requests, self.embed.calls), ([], []))
        self.assertFalse(self.live.exists())
        self.assertFalse(self.product_db.exists())

    # E3a：KS_RELATION_LINK_SELECT_THINKING

    def test_e3a_thinking_switch_values(self) -> None:
        default = analyze.DEFAULT_LINK_SELECT_THINKING
        self.assertEqual(analyze._link_select_thinking({}), default)  # 没有这一项 = 默认值（E3c 收成的常量）
        for value in ("", "  "):
            with self.subTest(value=value):
                self.assertEqual(analyze._link_select_thinking({"KS_RELATION_LINK_SELECT_THINKING": value}), default)
        for value in ("on", "ON", " On "):
            with self.subTest(value=value):
                self.assertIsNone(analyze._link_select_thinking({"KS_RELATION_LINK_SELECT_THINKING": value}))
        for value in ("off", "OFF", " Off "):
            with self.subTest(value=value):
                self.assertEqual(analyze._link_select_thinking({"KS_RELATION_LINK_SELECT_THINKING": value}), "disabled")

    def test_e3c_the_default_is_one_constant(self) -> None:
        """换默认值只改 `DEFAULT_LINK_SELECT_THINKING` 一行：空着时跟着它走，写明 on / off 时不受它影响。"""
        self.assertIn(analyze.DEFAULT_LINK_SELECT_THINKING, (None, "disabled"))
        for default in (None, "disabled"):
            with self.subTest(default=default), mock.patch.object(analyze, "DEFAULT_LINK_SELECT_THINKING", default):
                self.assertEqual(analyze._link_select_thinking({}), default)
                self.assertEqual(analyze._link_select_thinking({"KS_RELATION_LINK_SELECT_THINKING": " "}), default)
                self.assertIsNone(analyze._link_select_thinking({"KS_RELATION_LINK_SELECT_THINKING": "on"}))
                self.assertEqual(analyze._link_select_thinking({"KS_RELATION_LINK_SELECT_THINKING": "off"}),
                                 "disabled")

    def test_e3a_invalid_thinking_value_is_rejected_before_any_call(self) -> None:
        self.write_notes(MIXED)
        for value in ("0", "1", "false", "true", "disabled", "of f", "开"):
            with self.subTest(value=value):
                with self.assertRaises(AnalyzeRejected) as raised:
                    self.analyze(env={"KS_RELATION_LINK_SELECT_THINKING": value})
                self.assertEqual(raised.exception.reason, "invalid_link_select_thinking")
        self.assertEqual((self.chat.requests, self.embed.calls), ([], []))
        self.assertFalse(self.live.exists())
        self.assertFalse(self.product_db.exists())

    def test_e3a_thinking_off_changes_only_the_selection_request(self) -> None:
        """【测】开关 off 时取舍的请求体多 thinking 那一项、系统消息换成 v2（E3c），账本行是 link_select_v2；on 时取舍的
        请求没有 thinking、系统消息是 v1，账本行是 link_select_v1；单次判断的请求体不受影响（E3b2 起总是关掉思考，
        和这个开关无关）。空着时和 `DEFAULT_LINK_SELECT_THINKING` 对应的那一种相同。"""
        self.write_notes(MIXED)
        requests, results = {}, {}
        runs = (
            ("on", {"KS_RELATION_LINK_SELECT_THINKING": "on"}),
            ("off", {"KS_RELATION_LINK_SELECT_THINKING": "off"}),
            ("default", {}),
        )
        for name, env in runs:
            start = len(self.chat.requests)
            results[name] = self.analyze(f"job-{name}", env=env, settings=self.settings_with_db(f"product-{name}.sqlite3"),
                                         proposal_id=FIXED_PROPOSAL_ID)
            requests[name] = self.chat.requests[start:]

        def split(batch: list[dict]) -> tuple[list[dict], list[dict]]:
            select = [r for r in batch if r["messages"][0]["content"] in LINK_SELECT_PROMPTS]
            return select, [r for r in batch if r["messages"][0]["content"] not in LINK_SELECT_PROMPTS]

        (on_select, on_judge), (off_select, off_judge), (default_select, default_judge) = (
            split(requests[name]) for name, _ in runs
        )
        self.assertEqual((len(on_select), len(off_select), len(default_select)), (1, 1, 1))
        self.assertGreater(len(on_judge), 0)
        self.assertNotIn("thinking", on_select[0])
        self.assertEqual(on_select[0]["messages"][0], {"role": "system", "content": LINK_SELECT_PROMPT})
        for request in (*on_judge, *off_judge, *default_judge):
            self.assertEqual(request["thinking"], {"type": "disabled"})
        v2_system = {"role": "system", "content": LINK_SELECT_PROMPT_NO_THINKING}
        self.assertEqual(
            off_select[0],
            {**on_select[0], "messages": [v2_system, on_select[0]["messages"][1]], "thinking": {"type": "disabled"}},
        )
        self.assertEqual(list(off_select[0]), [*on_select[0], "thinking"])
        versions = {name: [row.prompt_version for row in self.select_rows(f"job-{name}")] for name, _ in runs}
        self.assertEqual((versions["on"], versions["off"]), (["link_select_v1"], ["link_select_v2"]))
        default_name = "on" if analyze.DEFAULT_LINK_SELECT_THINKING is None else "off"
        self.assertEqual(default_select[0], split(requests[default_name])[0][0])
        self.assertEqual(versions["default"], versions[default_name])

        def as_text(request: dict) -> str:  # the judging threads may send in any order
            return json.dumps(request, ensure_ascii=False)

        self.assertEqual(sorted(map(as_text, off_judge)), sorted(map(as_text, on_judge)))
        self.assertEqual(sorted(map(as_text, default_judge)), sorted(map(as_text, on_judge)))
        for name in ("off", "default"):
            self.assertEqual(_select_counts(results[name]), _select_counts(results["on"]))
        self.assertEqual(_select_counts(results["off"]), (1, 3, 1, 0))


class NoLinkTests(_SelectBase):
    def test_t6_no_link_passing_the_rules_means_no_selection_call(self) -> None:
        self.write_notes({
            W13_NEW: _note("甲方案", "甲"),
            "旧/低.md": _note("甲低", "甲", "甲互链@0.5"),  # P2 去掉
            "旧/合.md": _note("甲合", "甲", "甲合并@0.9"),
        })
        result = self.analyze()
        self.assertEqual(self.chat.select_requests, [])
        self.assertEqual(self.select_rows("job-1"), [])
        self.assertEqual(_select_counts(result), (1, 0, 0, 0))
        self.assertEqual(result.links_low_confidence, 1)
        items = self.by_old(self.proposal(result.proposal_id))
        self.assertEqual(set(items), {"旧/合.md"})

    def test_t6_no_judged_pairs_means_no_selection_call(self) -> None:
        self.write_notes({W13_NEW: "## 只有短节\n\n短。\n", "旧/合.md": _note("甲合", "甲", "甲合并@0.9")})
        result = self.analyze()
        self.assertEqual(self.chat.requests, [])
        self.assertIsNone(result.proposal_id)
        self.assertEqual(_select_counts(result), (1, 0, 0, 0))


class SelectionLedgerTests(_SelectBase):
    def test_t7_every_selection_attempt_has_a_ledger_row_and_counts_in_the_usage(self) -> None:
        self.write_notes(MIXED)
        self.chat.select_behaviour = "bad_json_once"  # 第一次不是 JSON，重试一次
        result = self.analyze()
        self.assertEqual(_select_counts(result), (1, 3, 1, 0))
        rows = self.ledger_rows()
        select_rows = self.select_rows("job-1")
        self.assertEqual(len(select_rows), 2)
        self.assertEqual(len(select_rows), len(self.chat.select_requests))
        for row in select_rows:
            self.assertEqual((row.kind, row.system, row.new_note_key, row.run_id, row.status),
                             ("chat", "B", W13_NEW, "job-1", "ok"))
        judge_rows = [row for row in rows if row.kind == "chat" and row.prompt_version == "b_v3"]
        chat_rows = [row for row in rows if row.kind == "chat"]
        self.assertEqual(len(chat_rows), len(judge_rows) + 2)
        self.assertEqual(len(chat_rows), len(self.chat.requests))
        usage = result.usage.chat
        self.assertEqual(usage.calls, len(chat_rows))
        self.assertEqual(usage.input_tokens, CHAT_USAGE["prompt_tokens"] * len(chat_rows))
        self.assertEqual(usage.output_tokens, CHAT_USAGE["completion_tokens"] * len(chat_rows))
        self.assertEqual(usage.priced_calls, len(chat_rows))
        expected_cost = len(chat_rows) * (600 * 2.0 + 400 * 0.5 + 100 * 8.0) / 1_000_000
        self.assertAlmostEqual(usage.cost, expected_cost, places=6)
        traces = [
            json.loads(line)
            for line in (self.live / "runs" / "job-1" / "traces.jsonl").read_text(encoding="utf-8").splitlines()
        ]
        select_traces = [trace for trace in traces if trace["system"] == "link_select"]
        self.assertEqual([trace["attempt"] for trace in select_traces], [1, 2])
        self.assertEqual([trace["call_id"] for trace in select_traces], [row.call_id for row in select_rows])


class WriteLockTests(_SelectBase):
    @staticmethod
    def try_write(db: Path) -> bool | str:
        """另开一个连接：`BEGIN IMMEDIATE`，写一点东西，提交（提交要拿排他锁，别的连接开着读事务也会失败）。
        不等待（timeout=0）。成功返回 True，被锁住返回错误消息。"""
        other = sqlite3.connect(db, timeout=0)
        try:
            other.execute("BEGIN IMMEDIATE")
            other.execute("CREATE TABLE w13_probe (x INTEGER)")
            other.execute("DROP TABLE w13_probe")
            other.commit()
            return True
        except sqlite3.OperationalError as exc:
            return str(exc)
        finally:
            other.close()

    def test_t8_probe_detects_a_held_write_or_read_transaction(self) -> None:
        # 对照：探针不是空转的，开着写事务或读事务的连接都能让它失败。
        db = self.tmp / "probe.sqlite3"
        holder = sqlite3.connect(db, isolation_level=None)
        self.addCleanup(holder.close)
        holder.execute("CREATE TABLE t (x INTEGER)")
        self.assertIs(self.try_write(db), True)
        holder.execute("BEGIN IMMEDIATE")
        self.assertIn("locked", self.try_write(db))
        holder.execute("ROLLBACK")
        holder.execute("BEGIN")
        holder.execute("SELECT COUNT(*) FROM t").fetchall()
        self.assertIn("locked", self.try_write(db))
        holder.execute("ROLLBACK")
        self.assertIs(self.try_write(db), True)

    def test_t8_no_write_lock_is_held_while_the_model_is_called(self) -> None:
        self.write_notes(MIXED)
        seen: list[bool | str] = []
        self.chat.on_select = lambda: seen.append(self.try_write(self.product_db))
        result = self.analyze()
        self.assertEqual(seen, [True])
        self.assertEqual(_select_counts(result), (1, 3, 1, 0))  # 取舍照常做成


class LibraryChangedTests(_SelectBase):
    """t9（E4a 起）：取舍挪到去重之前，取舍的输入不再取决于库里已有的提案。"""

    TWO_LINKS = {
        W13_NEW: _note("甲方案", "甲"),
        "旧/一.md": _note("甲一", "甲", "甲互链@0.8"),
        "旧/二.md": _note("甲二", "甲", "甲互链@0.8"),
    }

    def record_bodies(self) -> list[bytes]:
        """从这一刻起记下每个取舍请求的请求体（原样的字节）。"""
        bodies: list[bytes] = []
        real = self.chat

        def recording(request, timeout=None):  # noqa: ANN001
            if json.loads(request.data.decode("utf-8"))["messages"][0]["content"] in LINK_SELECT_PROMPTS:
                bodies.append(request.data)
            return real(request, timeout)

        patcher = mock.patch("app.relations.llm.urllib_request.urlopen", side_effect=recording)
        patcher.start()
        self.addCleanup(patcher.stop)
        return bodies

    def test_t9_with_an_earlier_proposal_the_selection_request_is_the_same_and_nothing_new_is_proposed(self) -> None:
        """【测】库里已有这篇笔记上一次的提案时，第二次分析取舍的请求和第一次逐字相同，不产生新的条目。"""
        self.write_notes(self.TWO_LINKS)
        bodies = self.record_bodies()
        first = self.analyze("job-1")
        self.assertEqual(set(self.by_old(self.proposal(first.proposal_id))), {"旧/一.md", "旧/二.md"})
        self.assertEqual(_select_counts(first), (1, 2, 0, 0))
        second = self.analyze("job-2")
        self.assertEqual(len(bodies), 2)
        self.assertEqual(bodies[1], bodies[0])  # both links are asked again, byte for byte
        self.assertEqual(json.loads(bodies[1])["messages"][1]["content"].count("## 候选 "), 2)
        self.assertIsNone(second.proposal_id)
        self.assertEqual((second.items_deduped, second.items_pending, second.items_recorded), (2, 0, 0))
        # Both were asked (input 2); the second pass dropped both as already proposed, so none is "not selected".
        self.assertEqual(_select_counts(second), (1, 2, 0, 0))
        self.assertEqual(len(list_relation_proposals(self.product())), 1)

    def test_t9_with_the_judge_cache_the_second_analysis_sends_no_request(self) -> None:
        """同上，判断缓存开着（默认）：第二次分析的判断和取舍都命中，对话接口一次都没被调。"""
        self.write_notes(self.TWO_LINKS)
        env = {"KS_RELATION_JUDGE_CACHE": "on"}
        first = self.analyze("job-1", env=env)
        sent = len(self.chat.requests)
        self.assertEqual(len(self.chat.select_requests), 1)
        second = self.analyze("job-2", env=env)
        self.assertEqual(len(self.chat.requests), sent)
        self.assertEqual(second.usage.chat.calls, 0)
        self.assertEqual(second.chat_cache_hits, first.usage.chat.calls)
        self.assertEqual(_select_counts(second), (1, 2, 0, 0))
        self.assertIsNone(second.proposal_id)

    def test_t9_a_link_the_second_pass_keeps_was_asked_in_the_first_pass(self) -> None:
        """旧/二 变了、取舍进行中用户又跳过了上次旧/一 的那条：第一遍（不看库）两条都问过，第二遍两条都留下、都有结论。"""
        self.write_notes(self.TWO_LINKS)
        first = self.analyze("job-1")
        first_items = self.by_old(self.proposal(first.proposal_id))
        self.write_note("旧/二.md", _note("甲二", "甲", "甲互链@0.8", extra="\n\n后来补了一句。"))
        one_item_id = first_items["旧/一.md"].item_id

        def library_changes_during_the_call() -> None:
            connection = connect_sqlite(self.product_db)
            try:
                with connection:
                    update_item(connection, one_item_id, status=ItemStatus.SKIPPED)
            finally:
                connection.close()

        self.chat.on_select = library_changes_during_the_call
        requests_before = len(self.chat.select_requests)
        second = self.analyze("job-2")
        self.assertEqual(len(self.chat.select_requests) - requests_before, 1)
        user = self.chat.select_requests[-1]["messages"][1]["content"]
        self.assertEqual(user.count("## 候选 "), 2)  # 旧/一 is asked although it was already proposed
        self.assertIn("- 所在笔记：旧/一.md", user)
        self.assertIn("- 所在笔记：旧/二.md", user)
        self.assertEqual(second.items_deduped, 0)
        self.assertEqual(_select_counts(second), (1, 2, 0, 0))
        second_items = self.by_old(self.proposal(second.proposal_id))
        self.assertEqual(set(second_items), {"旧/一.md", "旧/二.md"})
        for item in second_items.values():
            self.assertTrue(item.reason.startswith(PREFIX_FROM_NEW))

    def test_t9_a_link_without_a_verdict_gets_no_item_and_is_counted(self) -> None:
        """万一第二遍留下的互链没有结论（第一遍没问到）：照规则不建条目、记进 links_not_selected。"""
        self.write_notes(self.TWO_LINKS)
        no_verdicts = analyze._LinkSelectOutcome(failed=False, verdicts={})
        with mock.patch.object(analyze._Run, "_select_links", return_value=no_verdicts):
            result = self.analyze()
        self.assertIsNone(result.proposal_id)
        self.assertEqual(_select_counts(result), (1, 0, 2, 0))

    def test_t9_the_first_pass_reads_no_database(self) -> None:
        """第一遍只看这次的判断：`_select_links` 不拿连接，取舍发出去时产品库还没打开。"""
        self.write_notes(self.TWO_LINKS)
        opened: list[str] = []
        real_connect = analyze.connect_sqlite

        def connect(path, *args, **kwargs):  # noqa: ANN001
            opened.append("connect")
            return real_connect(path, *args, **kwargs)

        self.chat.on_select = lambda: opened.append("select")
        with mock.patch.object(analyze, "connect_sqlite", side_effect=connect):
            self.analyze()
        self.assertEqual(opened, ["select", "connect"])


# ---------------------------------------------------------------- E3a：检查脚本的 --thinking


class LinkSelectCheckThinkingTests(unittest.TestCase):
    CASES = {
        "version": 1, "split": "dev",
        "notes": [{"new_note_path": "收件箱/新.md", "sections": [{"heading_path": "甲", "text": "新章节正文", "candidates": [
            {"id": "c1", "kind": "same_topic", "expect": "drop", "old_note_path": "旧/一.md",
             "heading_path": "小节", "text": "旧章节正文"},
        ]}]}],
    }

    def run_check(self, *extra: str) -> tuple[int, str, list[dict]]:
        import importlib.util
        import io
        import os
        from contextlib import redirect_stdout
        import sys

        name = "link_select_check_under_test"
        module = sys.modules.get(name)
        if module is None:
            path = Path(__file__).resolve().parents[2] / "eval" / "writeback" / "link_select_check.py"
            spec = importlib.util.spec_from_file_location(name, path)
            module = importlib.util.module_from_spec(spec)
            sys.modules[name] = module  # dataclasses look their module up there
            spec.loader.exec_module(module)
        with tempfile.TemporaryDirectory() as tmp:
            cases = Path(tmp) / "cases.json"
            cases.write_text(json.dumps(self.CASES, ensure_ascii=False), encoding="utf-8")
            chat = ScriptedChat([(_decisions({"candidate": 1, "keep": False}), "stop")])
            env = {"KS_RELATION_BASE_URL": "https://chat.invalid/v1", "KS_RELATION_MODEL": CHAT_MODEL}
            stdout = io.StringIO()
            with mock.patch.dict(os.environ, env), redirect_stdout(stdout), \
                    mock.patch("app.relations.llm.urllib_request.urlopen", side_effect=chat):
                code = module.main(["--cases", str(cases), "--out", str(Path(tmp) / "out"), *extra])
        return code, stdout.getvalue(), chat.requests

    @staticmethod
    def prompt_line(version: str) -> str:
        path = PROMPT_PATHS[version]
        relative = path.relative_to(Path(__file__).resolve().parents[2]).as_posix()
        return f"提示词: {version}（{relative}，sha256 {hashlib.sha256(path.read_bytes()).hexdigest()}）"

    def test_thinking_off_reaches_the_selection_request_and_default_does_not(self) -> None:
        """默认：请求没有 thinking、系统消息是 v1，打印 v1 的文件和 sha256；--thinking off：多 thinking 那一项、
        系统消息换成 v2（E3c），打印的提示词版本、文件和 sha256 跟着换成 v2。"""
        code, stdout, requests = self.run_check()
        self.assertEqual((code, len(requests)), (0, 1))
        self.assertNotIn("thinking", requests[0])
        self.assertNotIn("思考", stdout)
        self.assertEqual(requests[0]["messages"][0], {"role": "system", "content": LINK_SELECT_PROMPT})
        self.assertIn(self.prompt_line("link_select_v1") + "\n", stdout)
        code, stdout, off_requests = self.run_check("--thinking", "off")
        self.assertEqual((code, len(off_requests)), (0, 1))
        v2_system = {"role": "system", "content": LINK_SELECT_PROMPT_NO_THINKING}
        self.assertEqual(
            off_requests[0],
            {**requests[0], "messages": [v2_system, requests[0]["messages"][1]], "thinking": {"type": "disabled"}},
        )
        self.assertIn("思考：关掉（thinking disabled）", stdout)
        self.assertIn(self.prompt_line("link_select_v2") + "\n", stdout)
        self.assertNotIn("link_select_v1", stdout)


if __name__ == "__main__":
    unittest.main()
