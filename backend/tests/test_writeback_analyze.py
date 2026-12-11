"""W6b：线上分析一篇新笔记（`app.writeback.analyze`）。

做法和 relation 现有测试一样，不联网：一个临时库（笔记全是编造的），向量换成按“甲乙丙”计数的假向量
（`mock.patch("app.relations.snapshot.embed_texts")`），对话换成按候选章节里的“关系标记”作答的假模型
（`mock.patch("app.relations.llm.urllib_request.urlopen")`）。`CachedEmbedder` 和 `llm.chat` 两个入口照常跑、
照常记账。规则编号指 W6b 卡“任务方案与取舍”第 2 节。
"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import datetime, timezone
from functools import partial
import hashlib
import http.client
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock
import urllib.error

from app.config import ROOT_DIR, Settings
from app.contracts.writeback import AnalysisJobStatus, ItemStatus, NoteRole, Relation
from app.indexing.store import connect_sqlite
from app.relations import candidates as relation_candidates, live_inputs
from app.relations.candidates import parse_new_note_stable
from app.relations.contracts import (
    CandidatePair,
    Evidence,
    Materials,
    NoteVersion,
    PairJudgment,
    RecallInfo,
    SectionRef,
    Segment,
    UsageRecord,
)
from app.relations.judges import single_call
from app.relations import agent_loop, verify
from app.relations.guide.live import active_guide_path
from app.relations.guide.schema import render_guide
from app.relations.judges.base import RunContext, enforce_single_l3, is_section_pair
from app.relations.judges.single_call import PROMPT_PATHS, BJudge, build_user_message_v2, recall_reason_format
from app.relations.ledger import Ledger, summarize
from app.retrieval.embeddings import EmbeddingBatchResult
from app.writeback import analyze, link_select
from app.writeback.analyze import (
    AnalysisResult,
    AnalyzeDeps,
    AnalyzeFailed,
    AnalyzeRejected,
    analyze_note,
    check_note_path,
    first_add_time_of,
    item_evidence_from,
    item_evidence_from_verifier,
    live_exclude_dirs,
    section_input_from,
)
from app.writeback.fingerprint import fingerprint_file
from app.writeback.jobs import AnalysisJobRunner, counts_from_result, load_phase_started
from app.writeback.store import (
    get_relation_proposal_thread_id,
    list_relation_proposals,
    load_relation_proposal,
    update_item,
)

# ---------------------------------------------------------------- 编造的库

NEW = "收件箱/新笔记.md"
OLD_MERGE = "旧/甲一.md"
OLD_LINK = "旧/甲二.md"
OLD_SUPERSEDE = "旧/乙一.md"
OLD_NONE = "旧/乙二.md"
OLD_OTHER = "旧/丙.md"
HIDDEN = ".obsidian/甲隐藏.md"
ARCHIVED = "归档/甲归档.md"

FILLER = {
    "甲": "甲方案讲的是春天播种的安排，先翻地再下种，",
    "乙": "乙方案说明秋季收割的流程，先晾晒再入仓，",
    "丙": "丙记录冬日储藏的经验，注意通风和防潮，",
}
# 判断器的输出和日志里绝不能出现的原文片段（规则 6）。
CONTENT_PROBES = ("春天播种", "秋季收割", "冬日储藏", "关系标记", "甲方案讲", "很短的一节")


def _body(topic: str, n: int = 320) -> str:
    """>= 300 字，解析器不会把它和相邻的同级章节并在一起；正文远超 150 字，是合格章节。"""
    return (FILLER[topic] * 40)[:n]


def _section(heading: str, topic: str, marker: str | None = None) -> str:
    extra = f"\n\n关系标记：{marker}" if marker else ""
    return f"## {heading}\n\n{_body(topic)}{extra}\n"


NEW_TEXT = (
    "---\ntags: [测试]\n---\n"
    + _section("甲方案", "甲")
    + "\n"
    + _section("乙方案", "乙")
    + "\n## 短节\n\n很短的一节。\n"
)
NOTES = {
    NEW: NEW_TEXT,
    OLD_MERGE: _section("甲方案", "甲", "甲合并"),
    OLD_LINK: _section("甲细节", "甲", "甲互链"),
    OLD_SUPERSEDE: _section("乙方案", "乙", "乙取代"),
    OLD_NONE: _section("乙其他", "乙"),
    OLD_OTHER: _section("丙经验", "丙"),
    HIDDEN: _section("甲方案", "甲", "甲合并"),
    ARCHIVED: _section("甲方案", "甲", "甲合并"),
}

CHAT_MODEL = "fake-chat-model"
EMBED_MODEL = "fake-embed-model"
ENV = {
    "KS_RELATION_PROVIDER": "fake-chat",
    "KS_RELATION_BASE_URL": "https://chat.invalid/v1",
    "KS_RELATION_API_KEY": "not-a-real-key",
    "KS_RELATION_MODEL": CHAT_MODEL,
    "KS_RELATION_EMBED_PROVIDER": "fake-embed",
    "KS_RELATION_EMBED_BASE_URL": "https://embed.invalid/v1",
    "KS_RELATION_EMBED_MODEL": EMBED_MODEL,
    "KS_RELATION_EXCLUDE_DIRS": "归档",
    # W13：这个文件的用例描述的是“没有互链取舍”时的分析（开关关着和 W13 之前完全一样），原来的断言一条不改；
    # 取舍开着的流程在 test_writeback_link_select.py 里测，用同一套夹具、去掉这一项。
    "KS_RELATION_LINK_SELECT": "off",
    # E3b2：同样，原有的用例描述的是“不查证”时的分析（开关关着时请求和不接查证时相同）；查证开着的流程在本文件
    # 末尾的 E3b2 用例里测，那里去掉这一项。
    "KS_RELATION_VERIFY": "off",
    # E4a：同样，原有的用例描述的是“没有判断缓存”时的分析（同一个线上数据目录里连跑几次，每次都真的调模型）；
    # 缓存开着的流程在本文件末尾的 E4a 用例里测，那里去掉这一项（默认开）。
    "KS_RELATION_JUDGE_CACHE": "off",
}
# 对话模型有价格，向量模型没有（没有价格的调用要单列，不按 0 算）。
PRICES = {
    "currency": "CNY",
    "models": {CHAT_MODEL: {"input_per_mtok": 2.0, "cached_input_per_mtok": 0.5, "output_per_mtok": 8.0}},
}
CHAT_USAGE = {"prompt_tokens": 1000, "completion_tokens": 100, "prompt_cache_hit_tokens": 400}
PHASE_NAMES = ["indexing", "recalling", "judging", "compiling"]


# ---------------------------------------------------------------- 假向量、假对话


def _vec(text: str) -> list[float]:
    return [text.count(marker) + 0.01 for marker in "甲乙丙"]


class FakeEmbed:
    """替换 `snapshot.embed_texts`：记下每次真实调用。`fail=True` 时服务不可用。"""

    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.calls: list[list[str]] = []

    def __call__(self, texts, *, settings, provider_targets):  # noqa: ANN001
        texts = list(texts)
        self.calls.append(texts)
        if self.fail:
            return EmbeddingBatchResult(embeddings=[], disabled=True, disabled_reason="fake_embed_down")
        return EmbeddingBatchResult(
            embeddings=[_vec(text) for text in texts],
            provider_key="relation_embed",
            provider_name="fake-embed",
            model_name=EMBED_MODEL,
            usage={"prompt_tokens": 7 * len(texts)},
        )


class _Response:
    def __init__(self, payload: bytes) -> None:
        self._payload = payload

    def __enter__(self) -> "_Response":
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def read(self) -> bytes:
        return self._payload

    def read1(self, _size: int = -1) -> bytes:
        """E2：带截止时间时 `llm.chat` 一块一块读（`read1`），第一块就是全部，之后是空的。"""
        payload, self._payload = self._payload, b""
        return payload


# “关系标记：甲互链”；可以带“@把握”（W11 用例要指定把握，比如“关系标记：甲互链@0.55”），不带时按候选编号给。
_MARK_RE = re.compile(r"关系标记：([甲乙丙])(互链|取代|合并|不动)(?:@([01]\.[0-9]+))?")
_MARK_RELATION = {"互链": "link", "取代": "supersede", "合并": "merge", "不动": "none"}


def _topic(text: str) -> str:
    return max("甲乙丙", key=text.count)


def _request_topic(user_message: str) -> str:
    head = user_message.partition("\n\n# 候选章节（")[0]
    return _topic(head.split("- 新章节正文", 1)[1])


# W13 互链取舍：旧章节里的“取舍：留新 / 留旧 / 不留”决定假模型对这个候选的结论；没有标记的按“留新”答。
_SELECT_MARK_RE = re.compile(r"取舍：(留新|留旧|不留)")
_SELECT_CANDIDATE_RE = re.compile(r"^## 候选 (\d+)\n", re.MULTILINE)
LINK_SELECT_PROMPT = link_select.PROMPT_PATH.read_text(encoding="utf-8")
# E3c：取舍那一次调用关掉思考时的系统消息（link_select_v2）；假模型两版都认成取舍请求。
LINK_SELECT_PROMPT_NO_THINKING = link_select.PROMPT_PATHS[link_select.PROMPT_VERSION_NO_THINKING].read_text(
    encoding="utf-8"
)
LINK_SELECT_PROMPTS = (LINK_SELECT_PROMPT, LINK_SELECT_PROMPT_NO_THINKING)


def select_gain(heading: str) -> str:
    """假模型给一个候选的那句话：带上候选的章节位置，测试用它核对结论对应到了哪一对。"""
    return f"缺一处做法的细节，点过去能看到「{heading}」里\n写的   步骤"


class FakeChat:
    """替换 `urllib.request.urlopen`：按新章节的话题和候选章节里的“关系标记”作答。

    一个候选章节里可以有几个标记（不同话题），用和新章节话题相同的那个；标记带“@把握”时用它，否则
    把握是 0.9 − 候选编号 × 0.1。

    `behaviour` 按新章节的话题（甲 / 乙）改作答方式：`bad_json`（回一段不是 JSON 的话）、`http_500`（服务出错）、
    `missing`（不给任何候选的结论）、`all_merge`（每个候选都答合并）、`blank_evidence`（证据里夹空引文和认不出的来源）、
    `disconnect`（读回复时连接断开：抛 `IncompleteRead`，已收到的只有两个换行）。
    `disconnect_first = N`：不管话题，前 N 个请求都按 `disconnect` 断开，之后照常作答（W9 第 1 项）。

    W13：system 消息是取舍提示词（E3c 起 v1、v2 两版都算）的请求是互链取舍，按候选里的“取舍：…”作答（`select_gain`）。`select_behaviour`
    改作答方式：`http_500`、`disconnect`、`bad_json`（每次都回不是 JSON 的话）、`bad_json_once`（第一次不是 JSON，
    之后照常）、`wrong_shape`（JSON 但不是 `{"decisions": [...]}`）。`on_select` 在收到取舍请求的那一刻被调用。
    `requests` 记下全部请求（判断和取舍），`select_requests` 只是取舍的。
    """

    def __init__(self, behaviour: dict[str, str] | None = None) -> None:
        self.behaviour = behaviour or {}
        self.requests: list[dict] = []
        self.disconnect_first = 0
        self.select_behaviour: str | None = None
        self.on_select: Callable[[], None] | None = None

    @property
    def user_messages(self) -> list[str]:
        return [request["messages"][1]["content"] for request in self.requests]

    @property
    def select_requests(self) -> list[dict]:
        return [request for request in self.requests if request["messages"][0]["content"] in LINK_SELECT_PROMPTS]

    def __call__(self, request, timeout=None):  # noqa: ANN001
        payload = json.loads(request.data.decode("utf-8"))
        self.requests.append(payload)
        user = payload["messages"][1]["content"]
        if payload["messages"][0]["content"] in LINK_SELECT_PROMPTS:
            return self._select(request, user)
        topic = _request_topic(user)
        mode = self.behaviour.get(topic)
        if mode == "http_500":
            raise urllib.error.HTTPError(request.full_url, 500, "fake server error", None, None)
        if mode == "disconnect" or len(self.requests) <= self.disconnect_first:
            raise http.client.IncompleteRead(b"\n\n")
        content = "这不是 JSON" if mode == "bad_json" else self._answer(user, topic, mode)
        body = {
            "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
            "usage": dict(CHAT_USAGE),
        }
        return _Response(json.dumps(body, ensure_ascii=False).encode("utf-8"))

    @staticmethod
    def _answer(user: str, topic: str, mode: str | None) -> str:
        rest = user.partition("\n\n# 候选章节（")[2]
        judgments = []
        if mode != "missing":
            for block in rest.split("\n\n## 候选章节 ")[1:]:
                number = int(block.split("\n", 1)[0])
                marks = list(_MARK_RE.finditer(block))
                mark = next((m for m in marks if m.group(1) == topic), marks[0] if marks else None)
                matched = mark is not None and mark.group(1) == topic
                relation = _MARK_RELATION[mark.group(2)] if matched else "none"
                confidence = float(mark.group(3)) if matched and mark.group(3) else 0.9 - number * 0.1
                if mode == "all_merge":
                    relation = "merge"
                evidence = [{"source": "new", "quote": FILLER[topic][:6]}]
                if mark:
                    evidence.append({"source": "candidate", "quote": mark.group(0)})
                if mode == "blank_evidence":
                    evidence += [{"source": "candidate", "quote": "   "}, {"source": "其他", "quote": FILLER[topic][:6]}]
                judgments.append(
                    {
                        "candidate": number,
                        "relation": relation,
                        "confidence": confidence,
                        "reason": f"第 {number} 个候选的判断依据",
                        "evidence": evidence,
                    }
                )
        return json.dumps({"judgments": judgments}, ensure_ascii=False)

    def _select(self, request, user: str) -> _Response:  # noqa: ANN001
        if self.on_select is not None:
            self.on_select()
        mode = self.select_behaviour
        if mode == "http_500":
            raise urllib.error.HTTPError(request.full_url, 500, "fake server error", None, None)
        if mode == "disconnect":
            raise http.client.IncompleteRead(b"\n\n")
        if mode == "bad_json" or (mode == "bad_json_once" and len(self.select_requests) == 1):
            content = "这不是 JSON"
        elif mode == "wrong_shape":
            content = json.dumps({"judgments": []})
        else:
            content = json.dumps({"decisions": self._decisions(user)}, ensure_ascii=False)
        body = {"choices": [{"message": {"content": content}, "finish_reason": "stop"}], "usage": dict(CHAT_USAGE)}
        return _Response(json.dumps(body, ensure_ascii=False).encode("utf-8"))

    @staticmethod
    def _decisions(user: str) -> list[dict]:
        parts = _SELECT_CANDIDATE_RE.split(user)
        decisions = []
        for number, block in zip(parts[1::2], parts[2::2]):
            block = block.split("\n\n# 新章节 ", 1)[0]
            heading = re.search(r"^- 章节位置：(.*)$", block, re.MULTILINE).group(1)
            mark = _SELECT_MARK_RE.search(block)
            choice = mark.group(1) if mark else "留新"
            if choice == "不留":
                decisions.append({"candidate": int(number), "keep": False})
            else:
                side = "new" if choice == "留新" else "old"
                decisions.append({"candidate": int(number), "keep": True, "from": side, "gain": select_gain(heading)})
        return decisions


# ---------------------------------------------------------------- 公共夹具


class _Base(unittest.TestCase):
    chat_behaviour: dict[str, str] | None = None
    embed_fail = False
    notes: dict[str, str] = NOTES  # 开始时库里的笔记（W11 的用例换成自己的小库）

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.vault = self.tmp / "vault"
        self.vault.mkdir()
        for rel, content in self.notes.items():
            self.write_note(rel, content)
        self.live = self.tmp / "live"
        self.product_db = self.tmp / "product.sqlite3"
        self.settings = Settings(vault_dir=self.vault, index_db_path=self.product_db, relation_live_dir=self.live)
        self.chat = FakeChat(self.chat_behaviour)
        self.embed = FakeEmbed(fail=self.embed_fail)
        # 万一有东西绕开了分析里的重定向，解析新笔记的临时文件也只会落进这个目录（测试会检查它没出现）。
        self.replay_guard = self.tmp / "replay-guard"
        for patcher in (
            mock.patch.dict(os.environ, {"KS_REPLAY_DIR": str(self.replay_guard)}, clear=False),
            mock.patch("app.relations.llm.urllib_request.urlopen", side_effect=self.chat),
            mock.patch("app.relations.snapshot.embed_texts", side_effect=self.embed),
            mock.patch("app.relations.llm._RETRY_BASE_DELAY_SECONDS", 0.0),
            mock.patch("app.relations.snapshot._EMBED_RETRY_BASE_DELAY_SECONDS", 0.0),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def write_note(self, rel: str, content: str) -> None:
        path = self.vault / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    def analyze(
        self,
        job_id: str = "job-1",
        *,
        note: str = NEW,
        env: dict[str, str] | None = None,
        prices: dict | None = None,
        phases: list[str] | None = None,
    ) -> AnalysisResult:
        return analyze_note(
            note_path=note,
            settings=self.settings,
            job_id=job_id,
            deps=AnalyzeDeps(env={**ENV, **(env or {})}, prices=PRICES if prices is None else prices),
            on_phase=phases.append if phases is not None else None,
        )

    def product(self) -> sqlite3.Connection:
        connection = connect_sqlite(self.product_db)
        self.addCleanup(connection.close)
        return connection

    def proposal(self, proposal_id: str | None):
        self.assertIsNotNone(proposal_id)
        loaded = load_relation_proposal(self.product(), proposal_id)
        self.assertIsNotNone(loaded)
        return loaded

    def items_by_pair(self, proposal) -> dict[tuple[str, str], object]:  # noqa: ANN001
        """{(新章节标题末级, 旧笔记路径): 条目}"""
        return {
            ((item.new_section.heading_path or "").split(" > ")[-1], item.old_section.note_path): item
            for item in proposal.items
        }

    def ledger_rows(self, job_id: str = "job-1") -> list[UsageRecord]:
        return Ledger(self.live / "runs" / job_id / "ledger.jsonl").records()

    @staticmethod
    def count_rows(db: Path, table: str) -> int:
        connection = sqlite3.connect(db)
        try:
            return connection.execute(f"SELECT COUNT(*) FROM {table};").fetchone()[0]
        finally:
            connection.close()

    @staticmethod
    def indexed_paths(db: Path) -> set[str]:
        connection = sqlite3.connect(db)
        try:
            return {row[0] for row in connection.execute("SELECT path FROM note;")}
        finally:
            connection.close()


class _JudgedPairsSpy:
    """包住 `BJudge.judge_note`，记下每次送进判断器的那一组章节对（判断逻辑照常跑）。"""

    def __init__(self, test: unittest.TestCase) -> None:
        self.groups: list[list[CandidatePair]] = []
        real = BJudge.judge_note

        def spy(judge_self, pairs, ctx):  # noqa: ANN001
            self.groups.append(list(pairs))
            return real(judge_self, pairs, ctx)

        patcher = mock.patch.object(BJudge, "judge_note", spy)
        patcher.start()
        test.addCleanup(patcher.stop)


# ---------------------------------------------------------------- 流程第 2、3 步：索引、召回、造输入


class IndexAndRecallTests(_Base):
    def test_index_lives_in_live_dir_and_product_db_gets_no_section_rows(self) -> None:
        result = self.analyze()
        index_db = self.live / "index.sqlite3"
        self.assertTrue(index_db.is_file())
        self.assertTrue((self.live / "embed_cache.sqlite3").is_file())
        self.assertGreater(self.count_rows(index_db, "section_v2"), 0)
        # 产品库只多了提案（规则 5）：章节、段落、笔记表都是空的。
        for table in ("note", "section_v2", "chunk_v2"):
            self.assertEqual(self.count_rows(self.product_db, table), 0, table)
        self.assertEqual(self.count_rows(self.product_db, "proposal"), 1)
        self.assertEqual(result.index_stats["scanned_notes"], 6)

    def test_excluded_and_dot_dirs_are_not_indexed_and_never_candidates(self) -> None:
        spy = _JudgedPairsSpy(self)
        self.analyze()
        indexed = self.indexed_paths(self.live / "index.sqlite3")
        self.assertNotIn(HIDDEN, indexed)
        self.assertNotIn(ARCHIVED, indexed)
        self.assertIn(OLD_MERGE, indexed)
        candidates = {pair.candidate.path for group in spy.groups for pair in group}
        self.assertTrue(candidates)
        self.assertFalse(candidates & {HIDDEN, ARCHIVED})

    def test_new_note_is_never_its_own_candidate(self) -> None:
        spy = _JudgedPairsSpy(self)
        self.analyze()
        # 新笔记自己也进了索引（它在库里），但召回按路径把它排除在候选之外。
        self.assertIn(NEW, self.indexed_paths(self.live / "index.sqlite3"))
        for group in spy.groups:
            for pair in group:
                self.assertNotEqual(pair.candidate.path, NEW)

    def test_live_pairs_use_live_fields_and_the_replay_recall_parameters(self) -> None:
        spy = _JudgedPairsSpy(self)
        with mock.patch.object(analyze, "recall_sections", wraps=analyze.recall_sections) as recall_spy:
            result = self.analyze()
        self.assertEqual(recall_spy.call_count, 2)
        for call in recall_spy.call_args_list:
            self.assertEqual(call.kwargs["k"], 10)
            self.assertEqual(call.kwargs["max_per_note"], 2)
            self.assertEqual(call.kwargs["min_candidate_body_chars"], 10)
            self.assertEqual(call.kwargs["embed_model"], EMBED_MODEL)
            lineage = call.kwargs["lineage_index"]
            self.assertTrue(all(key == value for key, value in lineage.items()))  # 路径就是标识
        pairs = [pair for group in spy.groups for pair in group]
        self.assertEqual(len(pairs), result.candidate_pairs)
        for group in spy.groups:
            self.assertLessEqual(len(group), 3)
        for pair in pairs:
            self.assertEqual(pair.dataset_version, "live-v2")
            self.assertEqual(pair.source, "live")
            self.assertEqual(pair.split, "live")
            self.assertEqual(pair.snapshot_commit, "")
            self.assertTrue(is_section_pair(pair))
            self.assertEqual(pair.new_note.note_key, NEW)
            self.assertEqual(pair.new_note.commit, "")
            self.assertEqual(pair.candidate.note_key, pair.candidate.path)
            self.assertEqual(pair.new_note.tags, ["测试"])
            self.assertNotIn("tags:", pair.new_note.content)  # 去掉属性区的正文
            self.assertEqual(len(pair.materials.candidate_segments), 1)

    def test_recall_context_is_built_once_per_note_and_shared_by_every_section(self) -> None:
        # E1 / E1b：线上一篇笔记只建一次召回的上下文（笔记表、候选章节表、全库向量矩阵）。
        # 章节表和矩阵数的是 candidates 模块里的名字，`recall_sections` 自己现算（没拿到上下文时）也会被数到。
        contexts: list[object] = []
        real_build_context = relation_candidates.build_section_recall_context

        def counting_build_context(*args, **kwargs):  # noqa: ANN002, ANN003
            contexts.append(real_build_context(*args, **kwargs))
            return contexts[-1]

        with (
            mock.patch.object(analyze, "build_section_recall_context", side_effect=counting_build_context),
            mock.patch.object(
                relation_candidates,
                "_load_candidate_sections",
                wraps=relation_candidates._load_candidate_sections,
            ) as load_sections_spy,
            mock.patch.object(
                relation_candidates,
                "build_section_vector_index",
                wraps=relation_candidates.build_section_vector_index,
            ) as build_matrix_spy,
            mock.patch.object(analyze, "recall_sections", wraps=analyze.recall_sections) as recall_spy,
        ):
            result = self.analyze()
        self.assertEqual(result.sections_recalled, 2)
        self.assertEqual(recall_spy.call_count, 2)
        self.assertEqual(len(contexts), 1)
        self.assertEqual(load_sections_spy.call_count, 1)
        self.assertEqual(build_matrix_spy.call_count, 1)
        self.assertEqual(contexts[0].new_note_path, NEW)
        self.assertEqual(contexts[0].min_candidate_body_chars, 10)
        for call in recall_spy.call_args_list:
            self.assertIs(call.kwargs["context"], contexts[0])
            self.assertNotIn("vector_index", call.kwargs)

    def test_candidate_note_version_is_built_from_disk(self) -> None:
        spy = _JudgedPairsSpy(self)
        self.analyze()
        candidate = next(pair.candidate for group in spy.groups for pair in group if pair.candidate.path == OLD_MERGE)
        self.assertEqual(candidate.title, "甲一")
        self.assertEqual(candidate.folder, "旧")
        self.assertIn("关系标记：甲合并", candidate.content)

    def test_non_canonical_candidate_paths_are_dropped_and_counted(self) -> None:
        # 索引里的路径被改成反斜杠写法：在磁盘上照样读得到（会被当成同一个文件），但不是规范路径，
        # 存进产品库会被旧的路径迁移钩子改写（规则 8 的原因），所以必须丢掉。
        tampered = OLD_NONE.replace("/", "\\")
        real_sync = analyze.sync_index

        def sync_then_tamper(db, worktree, **kwargs):  # noqa: ANN001
            stats = real_sync(db, worktree, **kwargs)
            connection = sqlite3.connect(db)
            with connection:
                connection.execute("UPDATE note SET path = ? WHERE path = ?;", (tampered, OLD_NONE))
            connection.close()
            return stats

        spy = _JudgedPairsSpy(self)
        with mock.patch.object(analyze, "sync_index", side_effect=sync_then_tamper):
            result = self.analyze()
        self.assertGreaterEqual(result.candidates_dropped, 1)
        paths = {pair.candidate.path for group in spy.groups for pair in group}
        self.assertFalse(paths & {tampered, OLD_NONE})
        proposal = self.proposal(result.proposal_id)
        self.assertFalse({item.old_section.note_path for item in proposal.items} & {tampered, OLD_NONE})
        self.assertFalse(analyze.is_canonical_vault_path(tampered, vault_dir=self.vault))
        self.assertFalse(analyze.is_canonical_vault_path("旧/./乙二.md", vault_dir=self.vault))
        self.assertTrue(analyze.is_canonical_vault_path(OLD_NONE, vault_dir=self.vault))

    def test_unreadable_candidate_is_dropped_and_counted(self) -> None:
        real_sync = analyze.sync_index

        def sync_then_delete(db, worktree, **kwargs):  # noqa: ANN001
            stats = real_sync(db, worktree, **kwargs)
            (self.vault / OLD_NONE).unlink()  # 索引落后于磁盘
            return stats

        with mock.patch.object(analyze, "sync_index", side_effect=sync_then_delete):
            result = self.analyze()
        self.assertGreaterEqual(result.candidates_dropped, 1)
        proposal = self.proposal(result.proposal_id)
        self.assertNotIn(OLD_NONE, {item.old_section.note_path for item in proposal.items})


# ---------------------------------------------------------------- “入库时间”取创建时间（卡 2.5 第 1 条）


class FirstAddTimeTests(_Base):
    BIRTH = 1_700_000_000.0
    MTIME = 1_800_000_000.0  # 比创建时间晚：笔记后来被改过

    def test_birthtime_is_used_even_when_mtime_is_later(self) -> None:
        got = first_add_time_of(SimpleNamespace(st_birthtime=self.BIRTH, st_mtime=self.MTIME))
        self.assertEqual(got, datetime.fromtimestamp(self.BIRTH, tz=timezone.utc))
        self.assertEqual(got.tzinfo, timezone.utc)

    def test_falls_back_to_mtime_without_birthtime(self) -> None:
        expected = datetime.fromtimestamp(self.MTIME, tz=timezone.utc)
        self.assertEqual(first_add_time_of(SimpleNamespace(st_mtime=self.MTIME)), expected)
        self.assertEqual(first_add_time_of(SimpleNamespace(st_birthtime=None, st_mtime=self.MTIME)), expected)
        # 本机的真实 stat 结果：有 st_birthtime 就用它，没有（Linux）就是修改时间。
        real = os.stat(self.vault / NEW)
        timestamp = getattr(real, "st_birthtime", None)
        timestamp = real.st_mtime if timestamp is None else timestamp
        self.assertEqual(first_add_time_of(real), datetime.fromtimestamp(timestamp, tz=timezone.utc))

    def test_new_and_candidate_notes_both_go_through_it(self) -> None:
        # 所有笔记的修改时间都改得很晚；假的 stat 结果带一个更早的创建时间。
        for rel in NOTES:
            os.utime(self.vault / rel, (self.MTIME, self.MTIME))
        real = first_add_time_of
        seen: list[object] = []

        def with_birthtime(stat_result):  # noqa: ANN001
            seen.append(stat_result)
            return real(SimpleNamespace(st_birthtime=self.BIRTH, st_mtime=stat_result.st_mtime))

        spy = _JudgedPairsSpy(self)
        with mock.patch.object(analyze, "first_add_time_of", side_effect=with_birthtime):
            self.analyze()
        expected = datetime.fromtimestamp(self.BIRTH, tz=timezone.utc)
        pairs = [pair for group in spy.groups for pair in group]
        self.assertTrue(pairs)
        for pair in pairs:
            self.assertEqual(pair.new_note.first_add_time, expected)
            self.assertEqual(pair.candidate.first_add_time, expected)
        # 新笔记一次 + 每篇候选笔记一次，都走这个函数。
        self.assertEqual(len(seen), 1 + len({pair.candidate.path for pair in pairs}))
        # 方案 B 看到的“入库时间”也都是创建时间，不是修改时间。
        for user in self.chat.user_messages:
            self.assertGreater(user.count("- 入库时间："), 1)
            self.assertEqual(user.count(f"- 入库时间：{expected.isoformat()}"), user.count("- 入库时间："))


# ---------------------------------------------------------------- 规则 1：同一份代码、提示词、参数


class SameCodeAsReplayTests(_Base):
    def test_input_builders_and_constants_are_the_ones_the_replay_uses(self) -> None:
        spec = importlib.util.spec_from_file_location(
            "w6b_build_pairs_cli", ROOT_DIR / "eval" / "relations" / "build_pairs.py"
        )
        build_pairs = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(build_pairs)
        self.assertIs(build_pairs._note_version_from_raw, live_inputs.note_version_from_raw)
        self.assertIs(build_pairs._candidate_section_ref, live_inputs.candidate_section_ref)
        self.assertIs(build_pairs.eligible_sections, live_inputs.eligible_sections)
        self.assertIs(build_pairs.new_section_body_chars, live_inputs.new_section_body_chars)
        self.assertIs(build_pairs.parse_frontmatter_tags_and_properties, live_inputs.parse_frontmatter_tags_and_properties)
        self.assertIs(analyze.note_version_from_raw, live_inputs.note_version_from_raw)
        self.assertIs(analyze.candidate_section_ref, live_inputs.candidate_section_ref)
        self.assertIs(analyze.eligible_sections, live_inputs.eligible_sections)
        for name in (
            "DEFAULT_K_RECALL",
            "DEFAULT_K_EVAL_V2",
            "MAX_CANDIDATES_PER_OLD_NOTE",
            "MIN_NEW_SECTION_BODY_CHARS",
            "MIN_CANDIDATE_BODY_CHARS",
        ):
            self.assertEqual(getattr(build_pairs, name), getattr(live_inputs, name), name)
            if hasattr(analyze, name):
                self.assertEqual(getattr(analyze, name), getattr(live_inputs, name), name)
        self.assertEqual(
            (live_inputs.DEFAULT_K_RECALL, live_inputs.DEFAULT_K_EVAL_V2, live_inputs.MAX_CANDIDATES_PER_OLD_NOTE),
            (10, 3, 2),
        )
        self.assertEqual((live_inputs.MIN_NEW_SECTION_BODY_CHARS, live_inputs.MIN_CANDIDATE_BODY_CHARS), (150, 10))

    def test_judge_gets_the_b_v3_prompt_and_the_replay_user_message(self) -> None:
        # E3b2：没有生效的规范时初判用 b_v3（系统消息就是 b_v2 的提示词，召回原因只写通道名）。
        spy = _JudgedPairsSpy(self)
        self.analyze()
        prompt = PROMPT_PATHS["b_v2"].read_text(encoding="utf-8")
        self.assertEqual(PROMPT_PATHS["b_v3"], PROMPT_PATHS["b_v2"])
        self.assertEqual(len(self.chat.requests), len(spy.groups))
        for request, group in zip(self.chat.requests, spy.groups):
            self.assertEqual(request["messages"][0], {"role": "system", "content": prompt})
            self.assertEqual(
                request["messages"][1]["content"], build_user_message_v2(group, recall_reason_format("b_v3"))
            )
            self.assertEqual(request["model"], CHAT_MODEL)
        rows = [row for row in self.ledger_rows() if row.kind == "chat"]
        self.assertTrue(rows)
        self.assertTrue(all(row.prompt_version == "b_v3" and row.system == "B" for row in rows))

    def test_e3b2_judging_requests_are_byte_for_byte_the_e3a_new_format_without_thinking(self) -> None:
        """【测】没有生效的规范时，初判的请求体和 E3a 评测里的那一步逐字节相同：同一组章节对交给
        `BJudge(prompt_version="b_v3")`、调用配置关掉思考，发出去的请求体一样。"""
        spy = _JudgedPairsSpy(self)
        bodies: list[bytes] = []
        real = self.chat

        def recording(request, timeout=None):  # noqa: ANN001
            bodies.append(request.data)
            return real(request, timeout)

        with mock.patch("app.relations.llm.urllib_request.urlopen", side_effect=recording):
            self.analyze(env={"KS_RELATION_JUDGE_CONCURRENCY": "1"})
            live = list(bodies)
            bodies.clear()
            config = replace(
                analyze.load_chat_config(ENV), call_deadline_s=analyze.DEFAULT_CALL_DEADLINE_S, thinking="disabled"
            )
            ctx = RunContext(run_id="eval", ledger=Ledger(self.tmp / "eval-ledger.jsonl"), chat_config=config,
                             out_dir=self.tmp / "eval-run")
            eval_judge = BJudge(prompt_version="b_v3")
            for group in list(spy.groups):
                eval_judge.judge_note(group, ctx)
        self.assertEqual(len(live), 2)
        self.assertEqual(live, bodies)
        for body in live:
            self.assertEqual(json.loads(body)["thinking"], {"type": "disabled"})

    def test_e3b2_judging_requests_turn_thinking_off_whatever_the_link_select_switch(self) -> None:
        """E3b2：初判的请求都关掉思考（`thinking: disabled`）；取舍的思考开关不碰判断的请求。"""
        self.analyze("job-default")
        judged = len(self.chat.requests)
        self.assertGreater(judged, 0)
        self.analyze("job-off", env={"KS_RELATION_LINK_SELECT_THINKING": "off"})
        self.assertEqual(len(self.chat.requests), 2 * judged)  # selection is off in this file: judging only
        for request in self.chat.requests:
            self.assertEqual(request["thinking"], {"type": "disabled"})


# ---------------------------------------------------------------- 流程第 3、4 步：挑章节、每节一次判断


class SectionSelectionTests(_Base):
    def test_each_eligible_section_is_judged_exactly_once_and_short_ones_never(self) -> None:
        result = self.analyze()
        self.assertEqual(result.sections_total, 3)
        self.assertEqual(result.sections_eligible, 2)  # “短节”正文不到 150 字
        self.assertEqual(result.sections_over_limit, 0)
        self.assertEqual(result.sections_judged, 2)
        self.assertEqual(len(self.chat.requests), 2)
        self.assertEqual(sorted(_request_topic(user) for user in self.chat.user_messages), ["乙", "甲"])
        for user in self.chat.user_messages:
            self.assertNotIn("很短的一节", user)

    def test_sections_over_the_per_note_limit_are_counted_and_not_judged(self) -> None:
        result = self.analyze(env={"KS_RELATION_MAX_SECTIONS_PER_NOTE": "1"})
        self.assertEqual(result.sections_eligible, 2)
        self.assertEqual(result.sections_over_limit, 1)
        self.assertEqual(result.sections_recalled, 1)
        self.assertEqual(result.sections_judged, 1)
        # 按文档顺序取前 N 个：甲方案在前。
        self.assertEqual([_request_topic(user) for user in self.chat.user_messages], ["甲"])

    def test_eligibility_threshold_is_150_body_chars(self) -> None:
        # 字间加空格：章节全文超过 300 字（解析器不会把两节并起来），正文（去空白）分别是 150 和 149 字。
        content = "## 刚好\n\n" + "字 " * 150 + "\n\n## 差一个\n\n" + "字 " * 149 + "\n"
        sections = parse_new_note_stable(
            NoteVersion(
                note_key="k", path="t.md", title="t", commit="", first_add_time="2026-12-01T00:00:00+00:00",
                folder="", content=content, char_count=len(content),
            )
        ).sections_v2
        self.assertEqual([s.heading_path for s in sections], ["刚好", "差一个"])
        self.assertEqual([live_inputs.new_section_body_chars(s.text) for s in sections], [150, 149])
        self.assertEqual([s.heading_path for s in live_inputs.eligible_sections(sections)], ["刚好"])

    def test_invalid_section_limit_is_rejected(self) -> None:
        for value in ("0", "-1", "abc"):
            with self.subTest(value=value):
                with self.assertRaises(AnalyzeRejected) as raised:
                    self.analyze(env={"KS_RELATION_MAX_SECTIONS_PER_NOTE": value})
                self.assertEqual(raised.exception.reason, "invalid_max_sections")
        self.assertEqual(self.chat.requests, [])

    def test_on_phase_reports_the_four_phases_in_order(self) -> None:
        phases: list[str] = []
        result = self.analyze(phases=phases)
        self.assertEqual(phases, PHASE_NAMES)
        self.assertEqual(list(result.phase_seconds), PHASE_NAMES)
        self.assertTrue(all(seconds >= 0 for seconds in result.phase_seconds.values()))


# ---------------------------------------------------------------- 流程第 5 步：按关系出条目


class RelationItemsTests(_Base):
    def test_link_supersede_merge_are_pending_and_none_is_recorded(self) -> None:
        result = self.analyze()
        proposal = self.proposal(result.proposal_id)
        items = self.items_by_pair(proposal)
        self.assertEqual(items[("甲方案", OLD_MERGE)].relation, Relation.MERGE)
        self.assertEqual(items[("甲方案", OLD_LINK)].relation, Relation.LINK)
        self.assertEqual(items[("乙方案", OLD_SUPERSEDE)].relation, Relation.SUPERSEDE)
        for key in (("甲方案", OLD_MERGE), ("甲方案", OLD_LINK), ("乙方案", OLD_SUPERSEDE)):
            self.assertEqual(items[key].status, ItemStatus.PENDING, key)
            self.assertTrue(items[key].ops, key)
        self.assertEqual(items[("乙方案", OLD_NONE)].relation, Relation.NONE)
        nones = [item for item in proposal.items if item.relation == Relation.NONE]
        self.assertTrue(nones)
        self.assertTrue(all(item.status == ItemStatus.RECORDED and not item.ops for item in nones))
        self.assertEqual(result.items_pending, 3)
        self.assertEqual(result.items_recorded, len(nones))
        self.assertEqual(result.items_failed, 0)
        self.assertEqual(len(proposal.items), result.candidate_pairs)
        self.assertEqual(proposal.new_note_path, NEW)
        # W11 的规则在这个库里一条都不命中（门槛默认 0.6）。
        self.assertEqual(_link_rule_counts(result), (0, 0, 0, 0, 60))

    def test_failed_judgment_produces_no_item_and_is_counted(self) -> None:
        self.chat.behaviour["乙"] = "bad_json"
        result = self.analyze()
        # 坏 JSON 重试一次：乙方案两次调用；整次分析不失败（规则 3 后半）。
        self.assertEqual([_request_topic(user) for user in self.chat.user_messages].count("乙"), 2)
        self.assertEqual(result.judge_failed_sections, 1)
        self.assertGreater(result.judge_failed_pairs, 0)
        proposal = self.proposal(result.proposal_id)
        headings = {(item.new_section.heading_path or "") for item in proposal.items}
        # 判断失败的一条都不出，也不当成“不动”存下来（规则 4）。
        self.assertEqual(headings, {"甲方案"})
        self.assertEqual(len(proposal.items), result.candidate_pairs - result.judge_failed_pairs)

    def test_candidates_the_model_did_not_answer_are_not_recorded_as_none(self) -> None:
        self.chat.behaviour["乙"] = "missing"
        result = self.analyze()
        self.assertGreater(result.judge_unjudged_pairs, 0)
        self.assertEqual(result.judge_failed_pairs, 0)
        proposal = self.proposal(result.proposal_id)
        self.assertEqual({(item.new_section.heading_path or "") for item in proposal.items}, {"甲方案"})

    def test_single_l3_rule_runs_after_all_sections_are_judged(self) -> None:
        self.chat.behaviour["甲"] = "all_merge"
        result = self.analyze()
        proposal = self.proposal(result.proposal_id)
        jia = [item for item in proposal.items if item.new_section.heading_path == "甲方案"]
        self.assertGreater(len(jia), 1)
        self.assertEqual(sum(1 for item in jia if item.relation == Relation.MERGE), 1)
        self.assertTrue(all(item.relation in (Relation.MERGE, Relation.LINK) for item in jia))

    def test_evidence_with_empty_quote_or_unknown_side_is_dropped(self) -> None:
        self.chat.behaviour["甲"] = "blank_evidence"
        result = self.analyze()
        proposal = self.proposal(result.proposal_id)
        for item in proposal.items:
            for evidence in item.evidence:
                self.assertTrue(evidence.quote.strip() or (evidence.note or "").strip())
                self.assertIn(evidence.side, (NoteRole.NEW, NoteRole.OLD))
        merge = self.items_by_pair(proposal)[("甲方案", OLD_MERGE)]
        self.assertEqual([(e.side, e.verified) for e in merge.evidence], [(NoteRole.NEW, True), (NoteRole.OLD, True)])

    def test_item_evidence_mapping(self) -> None:
        evidence = [
            Evidence(source="new", quote="新的一句", location="new:章节正文", verified=True),
            Evidence(source="candidate", quote="旧的一句", location="", verified=False),
            Evidence(source="candidate", quote="  \n ", location="", verified=False),
            Evidence(source="new", quote="", location="", verified=False),
            Evidence(source="别处", quote="认不出", location="", verified=True),
        ]
        mapped = item_evidence_from(evidence)
        self.assertEqual(
            [(e.side, e.quote, e.verified, e.note) for e in mapped],
            [(NoteRole.NEW, "新的一句", True, None), (NoteRole.OLD, "旧的一句", False, None)],
        )

    def test_section_start_line_comes_from_the_parser(self) -> None:
        # 新笔记有属性区：解析器的行号按去掉属性区的正文算，和文件里的物理行号差三行（规则 10）。
        result = self.analyze()
        proposal = self.proposal(result.proposal_id)
        merge = self.items_by_pair(proposal)[("甲方案", OLD_MERGE)]
        self.assertEqual(merge.status, ItemStatus.PENDING)
        content = NEW_TEXT.split("---\n", 2)[2].strip()
        parsed = parse_new_note_stable(
            NoteVersion(note_key=NEW, path=NEW, title="t", commit="", first_add_time="2026-12-01T00:00:00+00:00",
                        folder="", content=content, char_count=len(content))
        )
        jia = next(s for s in parsed.sections_v2 if s.heading_path == "甲方案")
        self.assertEqual(merge.new_section.start_line, jia.start_line)
        self.assertEqual(NEW_TEXT.splitlines().index("## 甲方案") + 1, jia.start_line + 3)
        self.assertEqual(
            section_input_from(
                SectionRef(section_id="s", heading_path="", start_line=0, end_line=0, text="x", char_count=1),
                note_path="a.md",
            ).heading_path,
            None,
        )


# ---------------------------------------------------------------- 去重、规则 7


class DedupTests(_Base):
    def test_reanalysing_an_unchanged_note_proposes_nothing_new_and_leaves_the_pending_one(self) -> None:
        first = self.analyze("job-1")
        before = self.proposal(first.proposal_id)
        second = self.analyze("job-2")
        self.assertIsNone(second.proposal_id)
        self.assertEqual(second.items_deduped, second.candidate_pairs)
        self.assertEqual((second.items_pending, second.items_recorded, second.items_failed), (0, 0, 0))
        self.assertEqual(len(list_relation_proposals(self.product())), 1)
        self.assertEqual(self.proposal(first.proposal_id), before)  # 没决定完的提案不动（规则 7）
        # 第二次索引是增量的：没有建索引的向量调用。
        self.assertEqual(second.usage.embed_index.calls, 0)

    def test_rejected_item_is_not_proposed_again_but_a_skipped_one_is(self) -> None:
        first = self.analyze("job-1")
        items = self.items_by_pair(self.proposal(first.proposal_id))
        connection = self.product()
        with connection:
            update_item(connection, items[("甲方案", OLD_MERGE)].item_id, status=ItemStatus.REJECTED)
            update_item(connection, items[("甲方案", OLD_LINK)].item_id, status=ItemStatus.SKIPPED)
        second = self.analyze("job-2")
        again = self.proposal(second.proposal_id)
        self.assertEqual(
            [(item.relation, item.old_section.note_path, item.status) for item in again.items],
            [(Relation.LINK, OLD_LINK, ItemStatus.PENDING)],
        )
        self.assertEqual(second.items_deduped, second.candidate_pairs - 1)

    def test_changed_old_section_is_proposed_again(self) -> None:
        first = self.analyze("job-1")
        self.write_note(OLD_MERGE, NOTES[OLD_MERGE].rstrip("\n") + "\n后来又补了一句甲的说明。\n")
        second = self.analyze("job-2")
        self.assertNotEqual(second.proposal_id, first.proposal_id)
        again = self.items_by_pair(self.proposal(second.proposal_id))
        self.assertEqual(again[("甲方案", OLD_MERGE)].relation, Relation.MERGE)
        self.assertEqual(again[("甲方案", OLD_MERGE)].status, ItemStatus.PENDING)
        # 没变的章节对照样被去重拦下。
        self.assertNotIn(("甲方案", OLD_LINK), again)
        self.assertNotIn(("乙方案", OLD_SUPERSEDE), again)
        self.assertGreater(second.items_deduped, 0)


# ---------------------------------------------------------------- W11：互链的四条规则（去重之后、编译之前）

LINK_RULE_KEYS = (
    "links_already_linked", "links_low_confidence", "links_diary", "links_same_old_note", "links_min_confidence_pct",
)


def _link_rule_counts(result: AnalysisResult) -> tuple[int, ...]:
    """（已有链接，把握低于门槛，流水账之间，同一篇旧笔记，门槛 ×100）"""
    return tuple(getattr(result, key) for key in LINK_RULE_KEYS)


def _note(heading: str, topic: str, *marks: str, extra: str = "") -> str:
    """一节笔记：`topic` 的正文（> 300 字），`extra` 接在正文后面，每个 `marks` 一行“关系标记：…”。"""
    lines = "".join(f"\n\n关系标记：{mark}" for mark in marks)
    return f"## {heading}\n\n{_body(topic)}{extra}{lines}\n"


W11_NEW = "收件箱/新.md"


class LinkRuleTests(_Base):
    """每个用例自己造一个小库：旧笔记不超过 3 篇时，每个新章节的候选就是全部旧笔记（召回取前 3 个），
    不受召回排序的影响。把握用标记里的“@把握”指定。"""

    notes: dict[str, str] = {}

    def run_note(self, note: str = W11_NEW, *, env: dict[str, str] | None = None) -> AnalysisResult:
        return self.analyze(note=note, env=env)

    def link_items(self, result: AnalysisResult) -> dict[str, object]:
        """{旧笔记路径: 互链条目}（没有提案时为空）"""
        if result.proposal_id is None:
            return {}
        items = [item for item in self.proposal(result.proposal_id).items if item.relation == Relation.LINK]
        by_old = {item.old_section.note_path: item for item in items}
        self.assertEqual(len(by_old), len(items))
        return by_old

    # -- P1

    def test_p1_new_note_already_links_to_the_old_note(self) -> None:
        self.write_note(W11_NEW, _note("甲方案", "甲", extra="\n\n另见 [[旧笔记甲]]。"))
        self.write_note("旧/旧笔记甲.md", _note("甲细节", "甲", "甲互链@0.8"))
        self.write_note("旧/对照.md", _note("甲对照", "甲", "甲互链@0.8"))
        result = self.run_note()
        self.assertEqual(set(self.link_items(result)), {"旧/对照.md"})
        self.assertEqual(_link_rule_counts(result), (1, 0, 0, 0, 60))
        self.assertEqual(result.items_pending, 1)

    def test_p1_old_note_already_links_back_with_a_markdown_link(self) -> None:
        self.write_note(W11_NEW, _note("甲方案", "甲"))
        self.write_note("旧/回链.md", _note("甲细节", "甲", "甲互链@0.8", extra="\n\n见[新笔记](../收件箱/新.md)。"))
        self.write_note("旧/对照.md", _note("甲对照", "甲", "甲互链@0.8"))
        result = self.run_note()
        self.assertEqual(set(self.link_items(result)), {"旧/对照.md"})
        self.assertEqual(_link_rule_counts(result), (1, 0, 0, 0, 60))

    # -- P2

    def test_p2_below_the_threshold_is_dropped_and_equal_to_it_is_kept(self) -> None:
        self.write_note(W11_NEW, _note("甲方案", "甲"))
        self.write_note("旧/低.md", _note("甲细节", "甲", "甲互链@0.55"))
        self.write_note("旧/门槛.md", _note("甲对照", "甲", "甲互链@0.60"))
        result = self.run_note()
        items = self.link_items(result)
        self.assertEqual(set(items), {"旧/门槛.md"})
        self.assertEqual(items["旧/门槛.md"].confidence, 0.6)
        self.assertEqual(_link_rule_counts(result), (0, 1, 0, 0, 60))

    # -- P3

    def test_p3_both_date_named_is_dropped(self) -> None:
        new = "日记/2026-11-26.md"
        self.write_note(new, _note("甲方案", "甲"))
        self.write_note("日记/2026-11-20 周五.md", _note("甲细节", "甲", "甲互链@0.8"))
        self.write_note("读书/普通.md", _note("甲对照", "甲", "甲互链@0.8"))
        result = self.run_note(new)
        self.assertEqual(set(self.link_items(result)), {"读书/普通.md"})
        self.assertEqual(_link_rule_counts(result), (0, 0, 1, 0, 60))

    def test_p3_only_one_side_date_named_is_kept(self) -> None:
        self.write_note(W11_NEW, _note("甲方案", "甲"))
        self.write_note("日记/2026-11-20.md", _note("甲细节", "甲", "甲互链@0.8"))
        result = self.run_note()
        self.assertEqual(set(self.link_items(result)), {"日记/2026-11-20.md"})
        self.assertEqual(_link_rule_counts(result), (0, 0, 0, 0, 60))

    # -- P4

    def test_p4_two_sections_linking_one_old_note_keep_the_more_confident_one(self) -> None:
        self.write_note(W11_NEW, _note("甲方案", "甲") + "\n" + _note("乙方案", "乙"))
        mixed = "## 甲乙\n\n" + _body("甲", 200) + _body("乙", 200) + "\n\n关系标记：甲互链@0.7\n\n关系标记：乙互链@0.8\n"
        self.write_note("旧/乙.md", mixed)
        result = self.run_note()
        self.assertEqual(result.sections_judged, 2)
        items = self.link_items(result)
        self.assertEqual(set(items), {"旧/乙.md"})
        self.assertEqual((items["旧/乙.md"].new_section.heading_path, items["旧/乙.md"].confidence), ("乙方案", 0.8))
        self.assertEqual(_link_rule_counts(result), (0, 0, 0, 1, 60))

    # -- P4 也看以前提过的互链（去重拦下的）

    OLD_TWO = "旧/乙.md"

    def write_new_two_sections(self) -> None:
        self.write_note(W11_NEW, _note("甲方案", "甲") + "\n" + _note("乙方案", "乙"))

    def write_old_two_sections(self, *, b_mark: str | None = None, a_extra: str = "") -> None:
        """旧笔记乙：第一节“乙A”是甲的内容、带“甲互链@0.8”（只和新笔记的甲方案判互链）；第二节“乙B”是乙的内容，
        给了 `b_mark` 时带这个标记。"""
        first = _note("乙A", "甲", "甲互链@0.8", extra=a_extra)
        second = _note("乙B", "乙", *([b_mark] if b_mark else []))
        self.write_note(self.OLD_TWO, first + "\n" + second)

    def first_link_to_old_two(self) -> object:
        self.write_new_two_sections()
        self.write_old_two_sections()
        first = self.analyze("job-1", note=W11_NEW)
        items = self.link_items(first)
        self.assertEqual(set(items), {self.OLD_TWO})
        self.assertEqual(items[self.OLD_TWO].new_section.heading_path, "甲方案")
        self.assertEqual(items[self.OLD_TWO].status, ItemStatus.PENDING)
        self.assertEqual(_link_rule_counts(first), (0, 0, 0, 0, 60))
        return items[self.OLD_TWO]

    def test_p4_does_not_propose_another_link_to_an_old_note_already_proposed(self) -> None:
        self.first_link_to_old_two()  # 留在待审
        self.write_old_two_sections(b_mark="乙互链@0.9")  # 乙B 变了，乙A 没变
        second = self.analyze("job-2", note=W11_NEW)
        self.assertGreaterEqual(second.items_deduped, 1)  # 甲方案 ↔ 乙A 的互链被去重拦下
        self.assertEqual(self.link_items(second), {})  # 乙方案 ↔ 乙B 的互链也不提
        self.assertEqual(_link_rule_counts(second), (0, 0, 0, 1, 60))

    def test_a_rejected_link_also_occupies_the_old_note(self) -> None:
        first_item = self.first_link_to_old_two()
        connection = self.product()
        with connection:
            update_item(connection, first_item.item_id, status=ItemStatus.REJECTED)
        self.write_old_two_sections(b_mark="乙互链@0.9")
        second = self.analyze("job-2", note=W11_NEW)
        self.assertEqual(self.link_items(second), {})
        self.assertEqual(_link_rule_counts(second), (0, 0, 0, 1, 60))

    def test_second_link_is_proposed_when_the_first_pair_is_not_judged_link_this_time(self) -> None:
        self.first_link_to_old_two()
        self.write_old_two_sections(b_mark="乙互链@0.9")
        self.chat.behaviour["甲"] = "missing"  # 这次甲方案没有判断结果：甲方案 ↔ 乙A 不是互链
        second = self.analyze("job-2", note=W11_NEW)
        items = self.link_items(second)
        self.assertEqual(set(items), {self.OLD_TWO})
        self.assertEqual((items[self.OLD_TWO].new_section.heading_path, items[self.OLD_TWO].confidence), ("乙方案", 0.9))
        self.assertEqual(_link_rule_counts(second), (0, 0, 0, 0, 60))

    def test_second_link_is_proposed_when_the_first_old_section_changed(self) -> None:
        self.first_link_to_old_two()
        # 乙A 也变了：去重拦不住，甲方案 ↔ 乙A（0.8）和乙方案 ↔ 乙B（0.9）照常按 P4 比，留 0.9 的那条。
        self.write_old_two_sections(b_mark="乙互链@0.9", a_extra="\n\n后来补了一句。")
        second = self.analyze("job-2", note=W11_NEW)
        items = self.link_items(second)
        self.assertEqual(set(items), {self.OLD_TWO})
        self.assertEqual((items[self.OLD_TWO].new_section.heading_path, items[self.OLD_TWO].confidence), ("乙方案", 0.9))
        self.assertEqual(_link_rule_counts(second), (0, 0, 0, 1, 60))

    # -- 顺序

    def test_a_pair_is_counted_only_on_the_first_rule_it_hits(self) -> None:
        new = "日记/2026-11-26.md"
        self.write_note(new, _note("甲方案", "甲", extra="\n\n昨天写的 [[2026-11-01]]。"))
        self.write_note("日记/2026-11-01.md", _note("甲一", "甲", "甲互链@0.5"))  # P1 P2 P3 都命中 → 记 P1
        self.write_note("日记/2026-11-02.md", _note("甲二", "甲", "甲互链@0.5"))  # P2 P3 → 记 P2
        self.write_note("日记/2026-11-03.md", _note("甲三", "甲", "甲互链@0.9"))  # 只有 P3
        result = self.run_note(new)
        self.assertEqual(_link_rule_counts(result), (1, 1, 1, 0, 60))
        self.assertEqual(self.link_items(result), {})

    def test_a_pair_dropped_by_an_earlier_rule_does_not_take_part_in_p4(self) -> None:
        self.write_note(W11_NEW, _note("甲方案", "甲") + "\n" + _note("乙方案", "乙"))
        mixed = "## 甲乙\n\n" + _body("甲", 200) + _body("乙", 200) + "\n\n关系标记：甲互链@0.5\n\n关系标记：乙互链@0.8\n"
        self.write_note("旧/乙.md", mixed)
        result = self.run_note()
        items = self.link_items(result)
        self.assertEqual((items["旧/乙.md"].new_section.heading_path, items["旧/乙.md"].confidence), ("乙方案", 0.8))
        self.assertEqual(_link_rule_counts(result), (0, 1, 0, 0, 60))

    # -- 没有上限、顺序不变

    def test_six_old_notes_all_kept_in_top_to_bottom_order(self) -> None:
        self.write_note(W11_NEW, _note("甲方案", "甲") + "\n" + _note("乙方案", "乙"))
        expected = []
        for topic in "甲乙":
            for index in range(3):
                path = f"旧/{topic}{index}.md"
                self.write_note(path, _note(f"{topic}节{index}", topic, f"{topic}互链@0.8"))
                expected.append(path)
        result = self.run_note()
        proposal = self.proposal(result.proposal_id)
        self.assertEqual(sorted(self.link_items(result)), sorted(expected))
        self.assertEqual(result.items_pending, 6)
        self.assertEqual(_link_rule_counts(result), (0, 0, 0, 0, 60))
        # 条目序号按新笔记从上到下：甲方案的三条在前，乙方案的三条在后。
        ordered = sorted(proposal.items, key=lambda item: item.ordinal)
        self.assertEqual([item.ordinal for item in ordered], list(range(len(ordered))))
        self.assertEqual([item.new_section.heading_path for item in ordered], ["甲方案"] * 3 + ["乙方案"] * 3)

    # -- 合并、取代、不动不受影响

    def test_merge_supersede_and_none_are_untouched(self) -> None:
        new = "日记/2026-11-26.md"
        self.write_note(new, _note("甲方案", "甲", extra="\n\n见 [[2026-11-01]]。") + "\n" + _note("乙方案", "乙"))
        self.write_note("日记/2026-11-01.md", _note("甲一", "甲", "甲合并@0.3"))
        self.write_note("日记/2026-11-02.md", _note("乙二", "乙", "乙取代@0.2"))
        self.write_note("日记/2026-11-03.md", _note("甲三", "甲", "甲不动@0.1"))
        result = self.run_note(new)
        items = {
            (item.new_section.heading_path, item.old_section.note_path): item
            for item in self.proposal(result.proposal_id).items
        }
        merge = items[("甲方案", "日记/2026-11-01.md")]
        supersede = items[("乙方案", "日记/2026-11-02.md")]
        none = items[("甲方案", "日记/2026-11-03.md")]
        self.assertEqual((merge.relation, merge.confidence), (Relation.MERGE, 0.3))
        self.assertEqual((supersede.relation, supersede.confidence), (Relation.SUPERSEDE, 0.2))
        self.assertEqual((none.relation, none.confidence, none.status), (Relation.NONE, 0.1, ItemStatus.RECORDED))
        self.assertEqual(len(items), result.candidate_pairs)  # 一对都没少
        self.assertEqual(_link_rule_counts(result), (0, 0, 0, 0, 60))

    # -- 门槛

    def test_threshold_from_env(self) -> None:
        self.write_note(W11_NEW, _note("甲方案", "甲"))
        self.write_note("旧/中.md", _note("甲细节", "甲", "甲互链@0.7"))
        self.write_note("旧/高.md", _note("甲对照", "甲", "甲互链@0.85"))
        result = self.run_note(env={"KS_RELATION_LINK_MIN_CONFIDENCE": "0.8"})
        self.assertEqual(set(self.link_items(result)), {"旧/高.md"})
        self.assertEqual(_link_rule_counts(result), (0, 1, 0, 0, 80))

    def test_threshold_zero_does_not_filter_by_confidence(self) -> None:
        self.write_note(W11_NEW, _note("甲方案", "甲"))
        self.write_note("旧/很低.md", _note("甲细节", "甲", "甲互链@0.3"))
        result = self.run_note(env={"KS_RELATION_LINK_MIN_CONFIDENCE": "0"})
        self.assertEqual(set(self.link_items(result)), {"旧/很低.md"})
        self.assertEqual(_link_rule_counts(result), (0, 0, 0, 0, 0))

    def test_empty_threshold_means_the_default(self) -> None:
        self.write_note(W11_NEW, _note("甲方案", "甲"))
        self.write_note("旧/低.md", _note("甲细节", "甲", "甲互链@0.55"))
        result = self.run_note(env={"KS_RELATION_LINK_MIN_CONFIDENCE": " "})
        self.assertEqual(_link_rule_counts(result), (0, 1, 0, 0, 60))

    def test_invalid_threshold_is_rejected_before_any_call(self) -> None:
        self.write_note(W11_NEW, _note("甲方案", "甲"))
        for value in ("abc", "-0.1", "1.5", "nan", "inf"):
            with self.subTest(value=value):
                with self.assertRaises(AnalyzeRejected) as raised:
                    self.run_note(env={"KS_RELATION_LINK_MIN_CONFIDENCE": value})
                self.assertEqual(raised.exception.reason, "invalid_link_min_confidence")
        self.assertEqual((self.chat.requests, self.embed.calls), ([], []))
        self.assertFalse(self.live.exists())

    # -- 全被去掉、没有判断结果

    def test_all_links_dropped_and_nothing_else_means_no_proposal_like_dedup(self) -> None:
        # 和“去重之后一条不剩”同一条路：不建提案、提案号为空、条目计数全 0。
        self.write_note(W11_NEW, _note("甲方案", "甲"))
        self.write_note("旧/低一.md", _note("甲细节", "甲", "甲互链@0.5"))
        self.write_note("旧/低二.md", _note("甲对照", "甲", "甲互链@0.4"))
        result = self.run_note()
        self.assertIsNone(result.proposal_id)
        self.assertEqual(result.candidate_pairs, 2)
        self.assertEqual((result.items_pending, result.items_recorded, result.items_failed, result.items_deduped),
                         (0, 0, 0, 0))
        self.assertEqual(_link_rule_counts(result), (0, 2, 0, 0, 60))
        self.assertEqual(list_relation_proposals(self.product()), [])

    def test_counts_are_present_when_every_judgment_failed(self) -> None:
        self.chat.behaviour["甲"] = "bad_json"
        self.write_note(W11_NEW, _note("甲方案", "甲"))
        self.write_note("旧/低.md", _note("甲细节", "甲", "甲互链@0.5"))
        result = self.run_note()
        self.assertEqual(result.judge_failed_sections, 1)
        self.assertIsNone(result.proposal_id)
        self.assertEqual(_link_rule_counts(result), (0, 0, 0, 0, 60))
        counts = counts_from_result(result)
        self.assertEqual({key: counts[key] for key in LINK_RULE_KEYS}, dict(zip(LINK_RULE_KEYS, (0, 0, 0, 0, 60))))


# ---------------------------------------------------------------- 规则 2：账本


class LedgerTests(_Base):
    def test_every_chat_and_every_real_embedding_call_has_one_ledger_row(self) -> None:
        self.analyze()
        rows = self.ledger_rows()
        self.assertEqual(sum(1 for row in rows if row.kind == "chat"), len(self.chat.requests))
        self.assertEqual(sum(1 for row in rows if row.kind == "embedding"), len(self.embed.calls))
        self.assertTrue(all(row.run_id == "job-1" for row in rows))

    def test_result_tokens_and_cost_equal_the_ledger_summary(self) -> None:
        result = self.analyze()
        rows = self.ledger_rows()
        chat_rows = [row for row in rows if row.kind == "chat"]
        embed_rows = [row for row in rows if row.kind == "embedding"]
        usage = result.usage
        self.assertEqual(usage.chat.calls, len(chat_rows))
        self.assertEqual(usage.chat.input_tokens, sum(row.input_tokens for row in chat_rows))
        self.assertEqual(usage.chat.cached_input_tokens, sum(row.cached_input_tokens for row in chat_rows))
        self.assertEqual(usage.chat.output_tokens, sum(row.output_tokens for row in chat_rows))
        self.assertEqual(usage.chat.input_tokens, CHAT_USAGE["prompt_tokens"] * len(chat_rows))
        summary = summarize(rows, PRICES, kinds=("chat",))
        self.assertAlmostEqual(usage.chat.cost, summary["total_cost"], places=6)
        expected = len(chat_rows) * (600 * 2.0 + 400 * 0.5 + 100 * 8.0) / 1_000_000
        self.assertAlmostEqual(usage.chat.cost, expected, places=6)
        self.assertEqual(usage.chat.priced_calls, len(chat_rows))
        # 向量模型没有价格：单列，不按 0 算进“有价格的调用”。
        embed_summary = summarize(rows, PRICES, kinds=("embedding",))
        self.assertEqual(usage.embed_index.unpriced_calls + usage.embed_note.unpriced_calls, len(embed_rows))
        self.assertEqual(embed_summary["unpriced_call_count"], len(embed_rows))
        self.assertEqual(usage.embed_index.priced_calls + usage.embed_note.priced_calls, 0)
        self.assertEqual(usage.total.unpriced_calls, len(embed_rows))
        self.assertEqual(
            usage.embed_index.input_tokens + usage.embed_note.input_tokens, sum(row.input_tokens for row in embed_rows)
        )
        self.assertEqual((result.chat_model, result.embed_model, result.prompt_version), (CHAT_MODEL, EMBED_MODEL, "b_v3"))

    def test_index_and_new_note_embedding_calls_are_listed_separately(self) -> None:
        result = self.analyze()
        rows = [row for row in self.ledger_rows() if row.kind == "embedding"]
        self.assertGreater(result.usage.embed_index.calls, 0)
        self.assertEqual(result.usage.embed_index.calls, sum(1 for row in rows if row.new_note_key is None))
        self.assertEqual(result.usage.embed_note.calls, sum(1 for row in rows if row.new_note_key == NEW))
        self.assertEqual(result.usage.embed_index.calls + result.usage.embed_note.calls, len(rows))

    def test_new_note_embedding_calls_are_billed_to_the_note(self) -> None:
        # 新章节的段落向量还不在缓存里时（这里把建索引时算好的清掉），召回给它算向量，记在这篇笔记名下。
        self.analyze("job-1")
        connection = sqlite3.connect(self.live / "embed_cache.sqlite3")
        with connection:
            connection.execute("DELETE FROM embedding_cache;")
        connection.close()
        result = self.analyze("job-2")
        self.assertGreater(result.usage.embed_note.calls, 0)
        note_rows = [row for row in self.ledger_rows("job-2") if row.kind == "embedding" and row.new_note_key == NEW]
        self.assertEqual(len(note_rows), result.usage.embed_note.calls)

    def test_unpriced_chat_calls_are_counted_separately_not_as_zero(self) -> None:
        result = self.analyze(prices={"currency": "CNY", "models": {}})
        chat = result.usage.chat
        self.assertGreater(chat.calls, 0)
        self.assertEqual((chat.unpriced_calls, chat.priced_calls, chat.cost), (chat.calls, 0, 0.0))
        self.assertEqual(result.usage.total.priced_calls, 0)

    def test_default_price_table_is_the_eval_one(self) -> None:
        result = analyze_note(
            note_path=NEW,
            settings=self.settings,
            job_id="job-default-prices",
            deps=AnalyzeDeps(env={**ENV, "KS_RELATION_MODEL": "deepseek-flash"}),
        )
        self.assertEqual(result.usage.currency, "CNY")
        rows = [row for row in self.ledger_rows("job-default-prices") if row.kind == "chat"]
        self.assertEqual(result.usage.chat.priced_calls, len(rows))


# ---------------------------------------------------------------- 规则 3：服务不可用


class EmbeddingDownTests(_Base):
    embed_fail = True

    def test_embedding_service_down_fails_the_whole_analysis_without_proposal(self) -> None:
        with self.assertRaises(AnalyzeFailed) as raised:
            self.analyze()
        self.assertEqual((raised.exception.phase, raised.exception.reason), ("indexing", "embedding_unavailable"))
        self.assertEqual(self.chat.requests, [])
        self.assertFalse(self.product_db.exists())
        rows = self.ledger_rows()
        self.assertEqual(len(rows), len(self.embed.calls))
        self.assertTrue(rows and all(row.status == "failed" for row in rows))


class ChatDownTests(_Base):
    chat_behaviour = {"乙": "http_500"}

    def test_one_section_whose_requests_fail_is_counted_and_the_other_is_still_proposed(self) -> None:
        # E2：原来“一节的请求失败就整次失败、不出半份提案”；现在这一节记进 judge_failed_sections、不出条目，
        # 甲方案照常出提案。全部节都请求失败才整次失败（ChatDisconnectTests、ConcurrentJudgingTests）。
        result = self.analyze()
        self.assertEqual((result.sections_judged, result.judge_failed_sections), (2, 1))
        items = self.items_by_pair(self.proposal(result.proposal_id))
        self.assertEqual({heading for heading, _old in items}, {"甲方案"})
        self.assertEqual(items[("甲方案", OLD_MERGE)].relation, Relation.MERGE)
        chat_rows = [row for row in self.ledger_rows() if row.kind == "chat"]
        self.assertEqual(len(chat_rows), len(self.chat.requests))
        # 乙方案的每一次尝试都在账本里：判断器问两次 × chat() 每次 3 次尝试，全部失败。
        failed = [row for row in chat_rows if row.status == "failed"]
        self.assertEqual(len(failed), 6)
        self.assertTrue(all(row.error == "HTTP Error 500: fake server error" for row in failed))
        self.assertEqual(result.usage.chat.failed_calls, 6)


class ChatDisconnectTests(_Base):
    """W9 第 1 项：读判断的回复时连接断开（`http.client.IncompleteRead`）。"""

    def test_reply_always_cut_off_fails_as_chat_unavailable_with_every_attempt_in_the_ledger(self) -> None:
        self.chat.behaviour.update({"甲": "disconnect", "乙": "disconnect"})
        with self.assertRaises(AnalyzeFailed) as raised:
            self.analyze()
        self.assertEqual((raised.exception.phase, raised.exception.reason), ("judging", "chat_unavailable"))
        # E2：两个章节都试满才整次失败（原来第一个章节试满就停）：每节 chat() 3 次尝试 × 判断器 2 次。
        chat_rows = [row for row in self.ledger_rows() if row.kind == "chat"]
        self.assertEqual(len(chat_rows), 12)
        self.assertEqual(len(self.chat.requests), 12)
        self.assertTrue(all(row.status == "failed" for row in chat_rows))
        self.assertTrue(all(row.error == "IncompleteRead(2 bytes read, 0 non-blank)" for row in chat_rows))
        # 失败的任务从账本算用量（W6c）时，对话调用是 12 次，不再是 0 次。
        usage = analyze.usage_from_ledger(self.ledger_rows(), prices=PRICES)
        self.assertEqual((usage.chat.calls, usage.chat.failed_calls), (12, 12))
        self.assertFalse(self.product_db.exists())

    def test_reply_cut_off_once_is_retried_and_the_proposal_is_built_as_usual(self) -> None:
        self.chat.disconnect_first = 1
        # E2：下面按账本行的先后断言，一节一节判（并发 1）时先后才是确定的。
        result = self.analyze(env={"KS_RELATION_JUDGE_CONCURRENCY": "1"})
        self.assertEqual(result.usage.chat.failed_calls, 1)
        self.assertEqual(result.usage.chat.calls, 3)  # 两个章节各一次，加上被重试的那一次
        self.assertEqual(result.judge_failed_sections, 0)
        self.assertEqual(result.items_pending, 3)
        items = self.items_by_pair(self.proposal(result.proposal_id))
        self.assertEqual(items[("甲方案", OLD_MERGE)].relation, Relation.MERGE)
        self.assertEqual(items[("甲方案", OLD_LINK)].relation, Relation.LINK)
        self.assertEqual(items[("乙方案", OLD_SUPERSEDE)].relation, Relation.SUPERSEDE)
        chat_rows = [row for row in self.ledger_rows() if row.kind == "chat"]
        self.assertEqual([row.status for row in chat_rows], ["failed", "ok", "ok"])


# ---------------------------------------------------------------- E2：章节并发判断、调用截止、每篇预算

NEW5 = "收件箱/五节.md"
FIVE_HEADINGS = ("甲一节", "乙一节", "丙一节", "甲二节", "乙二节")
# 五个合格章节，话题取标题的第一个字；正文长度各不相同（两节同话题也不是同一段话）。
NEW5_TEXT = "---\ntags: [测试]\n---\n" + "\n".join(
    f"## {heading}\n\n{_body(heading[0], 320 + 10 * index)}\n" for index, heading in enumerate(FIVE_HEADINGS)
)
FIVE_NOTES = {NEW5: NEW5_TEXT, **{rel: NOTES[rel] for rel in (OLD_MERGE, OLD_LINK, OLD_SUPERSEDE, OLD_NONE, OLD_OTHER)}}
_HEADING_LINE_RE = re.compile(r"^- 章节位置：(.*)$", re.MULTILINE)


def _new_heading(payload: dict) -> str:
    """判断请求里新章节的标题（末级）：user 段里第一处“章节位置”就是新章节的。"""
    return _HEADING_LINE_RE.search(payload["messages"][1]["content"]).group(1).split(" > ")[-1]


class TimedChat(FakeChat):
    """E2：`FakeChat` 加上每个请求的耗时、同时在途的请求数和按新章节让请求一直失败。

    `delay[标题]`：这一节的请求先睡多少秒再作答；`fail`：这些新章节的请求每次都回 500。`bodies` 是每个请求的原始
    请求体（字节），`finished` 是请求完成的先后（新章节标题），`max_in_flight` 是同时在途的最大请求数。"""

    def __init__(self) -> None:
        super().__init__()
        self.delay: dict[str, float] = {}
        self.fail: set[str] = set()
        self.lock = threading.Lock()
        self.in_flight = 0
        self.max_in_flight = 0
        self.bodies: list[bytes] = []
        self.finished: list[str] = []

    def __call__(self, request, timeout=None):  # noqa: ANN001
        payload = json.loads(request.data.decode("utf-8"))
        heading = _new_heading(payload)
        with self.lock:
            self.bodies.append(request.data)
            self.in_flight += 1
            self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            time.sleep(self.delay.get(heading, 0.0))
            if heading in self.fail:
                self.requests.append(payload)
                raise urllib.error.HTTPError(request.full_url, 500, "fake server error", None, None)
            return super().__call__(request, timeout)
        finally:
            with self.lock:
                self.in_flight -= 1
                self.finished.append(heading)


class ConcurrentJudgingTests(_Base):
    notes = FIVE_NOTES

    def setUp(self) -> None:
        super().setUp()
        self.chat = TimedChat()
        patcher = mock.patch("app.relations.llm.urllib_request.urlopen", side_effect=self.chat)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run5(self, concurrency: int | None, **env: str) -> AnalysisResult:
        if concurrency is not None:
            env["KS_RELATION_JUDGE_CONCURRENCY"] = str(concurrency)
        return self.analyze(note=NEW5, env=env)

    def fresh_dirs(self, tag: str) -> None:
        """换一套线上数据目录和产品库（同一个库、同一个任务号），两次分析互不去重。"""
        self.live = self.tmp / f"live-{tag}"
        self.product_db = self.tmp / f"product-{tag}.sqlite3"
        self.settings = Settings(vault_dir=self.vault, index_db_path=self.product_db, relation_live_dir=self.live)

    def item_headings(self, result: AnalysisResult) -> set[str]:
        return {heading for heading, _old in self.items_by_pair(self.proposal(result.proposal_id))}

    def test_sections_are_judged_at_the_same_time(self) -> None:
        self.chat.delay = dict.fromkeys(FIVE_HEADINGS, 0.3)
        result = self.run5(5)
        self.assertEqual((result.sections_judged, result.judge_failed_sections), (5, 0))
        self.assertEqual(self.chat.max_in_flight, 5)
        self.assertLess(result.phase_seconds["judging"], 1.0)  # 一节一节判至少 5 × 0.3 秒
        self.assertEqual(self.item_headings(result), set(FIVE_HEADINGS))

    def test_concurrency_one_keeps_one_request_in_flight(self) -> None:
        self.chat.delay = dict.fromkeys(FIVE_HEADINGS, 0.1)
        result = self.run5(1)
        self.assertEqual(self.chat.max_in_flight, 1)
        self.assertGreaterEqual(result.phase_seconds["judging"], 0.5)
        self.assertEqual(self.chat.finished, list(FIVE_HEADINGS))

    def test_default_concurrency_sends_every_section_at_once(self) -> None:
        self.assertEqual(analyze.DEFAULT_JUDGE_CONCURRENCY, analyze.DEFAULT_MAX_SECTIONS_PER_NOTE)
        self.chat.delay = dict.fromkeys(FIVE_HEADINGS, 0.3)
        self.run5(None)
        self.assertEqual(self.chat.max_in_flight, 5)

    def test_results_requests_and_items_match_concurrency_one_when_requests_finish_in_reverse(self) -> None:
        runs = {}
        for concurrency in (1, 5):
            self.fresh_dirs(str(concurrency))
            self.chat = TimedChat()
            # 后面的章节先完成：0.75、0.6、0.45、0.3、0.15 秒（间隔放宽，慢机器上线程起得晚也不乱序）。
            self.chat.delay = {heading: 0.15 * (5 - index) for index, heading in enumerate(FIVE_HEADINGS)}
            with (
                mock.patch("app.relations.llm.urllib_request.urlopen", side_effect=self.chat),
                mock.patch.object(analyze, "enforce_single_l3", wraps=enforce_single_l3) as spy,
            ):
                result = self.run5(concurrency)
            judgments, pairs = spy.call_args.args
            # 章节对号里带索引给的章节号（每套线上目录各自建索引），换成两边都一样的（新章节、旧笔记、旧章节）。
            pair_names = {
                pair.pair_id: (pair.new_section.heading_path, pair.candidate.path, pair.candidate_section.heading_path)
                for pair in pairs
            }
            items = self.proposal(result.proposal_id).items
            runs[concurrency] = {
                "judgments": [
                    (pair_names[judgment.pair_id], judgment.model_dump(mode="json", exclude={"call_ids", "pair_id"}))
                    for judgment in judgments
                ],
                "items": [
                    (item.relation, item.status, item.new_section.heading_path, item.old_section.note_path, item.reason)
                    for item in items
                ],
                "bodies": sorted(self.chat.bodies),
                "finished": list(self.chat.finished),
            }
        self.assertEqual(runs[1]["finished"], list(FIVE_HEADINGS))
        self.assertEqual(runs[5]["finished"], list(reversed(FIVE_HEADINGS)))  # 并发时确实是倒着完成的
        self.assertEqual(len(runs[5]["judgments"]), len(runs[1]["judgments"]))
        self.assertEqual(runs[5]["judgments"], runs[1]["judgments"])
        self.assertEqual(runs[5]["items"], runs[1]["items"])
        self.assertEqual(len(runs[5]["bodies"]), 5)
        self.assertEqual(runs[5]["bodies"], runs[1]["bodies"])  # 每个请求体逐字节相同（按内容比）

    def test_one_section_whose_requests_keep_failing_does_not_take_the_others_down(self) -> None:
        self.chat.fail = {"丙一节"}
        result = self.run5(5)
        self.assertEqual((result.sections_judged, result.judge_failed_sections), (5, 1))
        self.assertEqual(result.judge_request_failed_sections, 1)
        self.assertEqual(self.item_headings(result), set(FIVE_HEADINGS) - {"丙一节"})
        chat_rows = [row for row in self.ledger_rows() if row.kind == "chat"]
        self.assertEqual(len(chat_rows), len(self.chat.requests))
        failed = [row for row in chat_rows if row.status == "failed"]
        # 失败的每一次尝试都在账本里：判断器问两次 × chat() 每次 3 次尝试。
        self.assertEqual(len(failed), 6)
        self.assertEqual(sum(1 for payload in self.chat.requests if _new_heading(payload) == "丙一节"), 6)
        self.assertTrue(all(row.error == "HTTP Error 500: fake server error" for row in failed))

    def test_every_section_failing_its_requests_fails_the_whole_analysis(self) -> None:
        self.chat.fail = set(FIVE_HEADINGS)
        with self.assertRaises(AnalyzeFailed) as raised:
            self.run5(5)
        self.assertEqual((raised.exception.phase, raised.exception.reason), ("judging", "chat_unavailable"))
        self.assertFalse(self.product_db.exists())
        chat_rows = [row for row in self.ledger_rows() if row.kind == "chat"]
        self.assertEqual((len(chat_rows), {row.status for row in chat_rows}), (30, {"failed"}))

    def test_budget_running_out_counts_the_unfinished_sections_and_keeps_the_finished_ones(self) -> None:
        # 一节一节判、预算 0.5 秒：前三节立刻判完；甲二节的回复 1 秒后才到（到点作废，不再重试、不再问第二次）；
        # 乙二节开始时预算已经用完，不发请求，记一行 budget_exhausted。
        self.chat.delay = {"甲二节": 1.0}
        result = self.run5(1, KS_RELATION_NOTE_BUDGET_S="0.5")
        self.assertEqual((result.sections_judged, result.judge_failed_sections), (5, 2))
        self.assertEqual(result.judge_request_failed_sections, 2)
        self.assertEqual(self.item_headings(result), {"甲一节", "乙一节", "丙一节"})
        chat_rows = [row for row in self.ledger_rows() if row.kind == "chat"]
        self.assertEqual([row.status for row in chat_rows], ["ok", "ok", "ok", "failed", "failed"])
        self.assertRegex(chat_rows[3].error or "", r"^deadline_exceeded\(\d+\.\ds\)$")
        self.assertEqual((chat_rows[4].error, chat_rows[4].latency_ms), ("budget_exhausted", 0))
        self.assertEqual(len(self.chat.requests), 4)  # 乙二节一个请求都没发

    def test_limits_reach_the_judge_and_the_link_selection(self) -> None:
        seen: list[tuple] = []
        real_judge, real_select = BJudge.judge_note, analyze.select_links

        def judge_spy(judge_self, pairs, ctx):  # noqa: ANN001
            seen.append(("judge", ctx.chat_config.call_deadline_s, ctx.give_up_at))
            return real_judge(judge_self, pairs, ctx)

        def select_spy(links, **kwargs):  # noqa: ANN001
            seen.append(("select", kwargs["chat_config"].call_deadline_s, None))
            return real_select(links, **kwargs)

        with (
            mock.patch.object(BJudge, "judge_note", judge_spy),
            mock.patch.object(analyze, "select_links", side_effect=select_spy),
        ):
            before = time.monotonic()
            self.run5(1, KS_RELATION_LINK_SELECT="on")
            after = time.monotonic()
            judge_rows = [row for row in seen if row[0] == "judge"]
            self.assertEqual({row[1] for row in seen}, {110.0})  # 判断和互链取舍都带 110 秒的调用截止（E3b2）
            self.assertEqual(len({row[2] for row in judge_rows}), 1)  # 同一篇的各节共用一个到点时刻
            self.assertTrue(before + 220 <= judge_rows[0][2] <= after + 220)  # 每篇预算 220 秒（E3b2）
            self.assertIn("select", {row[0] for row in seen})
            seen.clear()
            self.fresh_dirs("off")
            self.run5(1, KS_RELATION_CALL_DEADLINE_S="off", KS_RELATION_NOTE_BUDGET_S="OFF")
            self.assertEqual({(row[1], row[2]) for row in seen if row[0] == "judge"}, {(None, None)})

    def test_invalid_limits_are_rejected_before_any_call(self) -> None:
        cases = {
            "KS_RELATION_JUDGE_CONCURRENCY": ("invalid_judge_concurrency", ("0", "-1", "1.5", "abc", "off")),
            "KS_RELATION_CALL_DEADLINE_S": ("invalid_call_deadline", ("0", "-3", "abc", "nan", "inf")),
            "KS_RELATION_NOTE_BUDGET_S": ("invalid_note_budget", ("0", "-3", "abc", "nan", "inf")),
        }
        for name, (reason, values) in cases.items():
            for value in values:
                with self.subTest(name=name, value=value):
                    with self.assertRaises(AnalyzeRejected) as raised:
                        self.analyze(note=NEW5, env={name: value})
                    self.assertEqual(raised.exception.reason, reason)
        self.assertEqual((self.chat.requests, self.embed.calls), ([], []))
        self.assertFalse(self.live.exists())


# ---------------------------------------------------------------- 流程第 1 步、规则 8：入口检查


class PathCheckTests(_Base):
    def setUp(self) -> None:
        super().setUp()
        outside = self.tmp / "outside"
        outside.mkdir()
        (outside / "外面.md").write_text(_section("甲方案", "甲"), encoding="utf-8")
        (self.vault / "链接").symlink_to(outside, target_is_directory=True)
        self.write_note("收件箱/笔记.txt", _section("甲方案", "甲"))

    def assert_rejected(self, note: str, reason: str) -> None:
        with self.assertRaises(AnalyzeRejected) as raised:
            self.analyze(note=note)
        self.assertEqual(raised.exception.reason, reason, note)
        self.assertEqual(self.chat.requests, [], note)
        self.assertEqual(self.embed.calls, [], note)
        self.assertFalse(self.live.exists(), note)
        self.assertFalse(self.product_db.exists(), note)

    def test_bad_paths_are_rejected_before_any_call(self) -> None:
        cases = [
            ("../vault/收件箱/新笔记.md", "invalid_path"),
            ("收件箱/../收件箱/新笔记.md", "invalid_path"),
            ("收件箱/./新笔记.md", "invalid_path"),
            ("收件箱//新笔记.md", "invalid_path"),
            ("", "invalid_path"),
            (str(self.vault / NEW), "absolute_path"),
            ("/收件箱/新笔记.md", "absolute_path"),
            ("C:\\vault\\新笔记.md", "absolute_path"),
            ("收件箱\\新笔记.md", "not_canonical"),
            ("收件箱/笔记.txt", "not_markdown"),
            ("链接/外面.md", "outside_vault"),
            ("收件箱/不存在.md", "not_found"),
            (ARCHIVED, "excluded_dir"),
            (HIDDEN, "excluded_dir"),
        ]
        for note, reason in cases:
            with self.subTest(note=note):
                self.assert_rejected(note, reason)

    def test_missing_model_config_is_rejected_before_any_call(self) -> None:
        for missing, reason in (
            (("KS_RELATION_BASE_URL",), "chat_not_configured"),
            (("KS_RELATION_MODEL",), "chat_not_configured"),
            (("KS_RELATION_EMBED_BASE_URL",), "embedding_not_configured"),
            (("KS_RELATION_EMBED_MODEL",), "embedding_not_configured"),
        ):
            with self.subTest(missing=missing):
                env = {key: value for key, value in ENV.items() if key not in missing}
                with self.assertRaises(AnalyzeRejected) as raised:
                    analyze_note(note_path=NEW, settings=self.settings, job_id="job-1", deps=AnalyzeDeps(env=env))
                self.assertEqual(raised.exception.reason, reason)
        self.assertEqual((self.chat.requests, self.embed.calls), ([], []))
        self.assertFalse(self.live.exists())

    def test_bad_job_id_and_reused_job_dir_are_rejected(self) -> None:
        for job_id in ("", "../x", "a/b", "带中文", "x" * 65):
            with self.subTest(job_id=job_id):
                with self.assertRaises(AnalyzeRejected) as raised:
                    self.analyze(job_id)
                self.assertEqual(raised.exception.reason, "invalid_job_id")
        self.analyze("job-1")
        requests = len(self.chat.requests)
        with self.assertRaises(AnalyzeRejected) as raised:
            self.analyze("job-1")
        self.assertEqual(raised.exception.reason, "job_dir_not_empty")
        self.assertEqual(len(self.chat.requests), requests)

    def test_missing_vault_is_rejected(self) -> None:
        settings = Settings(vault_dir=self.tmp / "nope", index_db_path=self.product_db, relation_live_dir=self.live)
        with self.assertRaises(AnalyzeRejected) as raised:
            analyze_note(note_path=NEW, settings=settings, job_id="job-1", deps=AnalyzeDeps(env=ENV, prices=PRICES))
        self.assertEqual(raised.exception.reason, "vault_missing")

    def test_check_note_path_and_exclude_dirs_helpers(self) -> None:
        vault = self.vault.resolve()
        excluded = live_exclude_dirs(vault, ENV)
        self.assertEqual(excluded, sorted({"归档", ".obsidian"}))
        self.assertEqual(check_note_path(NEW, vault_dir=vault, exclude_dirs=excluded), NEW)


# ---------------------------------------------------------------- 存库


class ProposalStorageTests(_Base):
    def test_saved_proposal_reads_back_with_job_id_and_disk_fingerprints(self) -> None:
        result = self.analyze("job-77")
        self.assertRegex(result.proposal_id or "", r"^prop_[0-9a-f]{12}$")
        proposal = self.proposal(result.proposal_id)
        self.assertEqual(proposal.analysis_run_id, "job-77")
        self.assertEqual(get_relation_proposal_thread_id(self.product(), result.proposal_id), "job-77")
        self.assertEqual(proposal.notes[0].note_path, NEW)
        self.assertEqual(
            {note.note_path for note in proposal.notes},
            {NEW, *{item.old_section.note_path for item in proposal.items if item.status == ItemStatus.PENDING}},
        )
        for note in proposal.notes:
            self.assertEqual(note.base_fingerprint, fingerprint_file(self.vault / note.note_path), note.note_path)

    def test_no_items_means_no_proposal_and_no_product_db_write(self) -> None:
        self.write_note(NEW, "## 只有短节\n\n短。\n")
        result = self.analyze()
        self.assertIsNone(result.proposal_id)
        self.assertEqual((result.sections_eligible, result.candidate_pairs), (0, 0))
        self.assertEqual(self.chat.requests, [])
        self.assertFalse(self.product_db.exists())
        # 没有判断结果时互链规则的五个计数也在（W11）。
        self.assertEqual(_link_rule_counts(result), (0, 0, 0, 0, 60))


# ---------------------------------------------------------------- 规则 6：原文只落在线上数据目录


class PrivacyTests(_Base):
    def test_note_text_only_lands_in_the_live_dir(self) -> None:
        self.analyze()
        traces = self.live / "runs" / "job-1" / "traces.jsonl"
        self.assertIn("春天播种", traces.read_text(encoding="utf-8"))  # 含原文的 traces 在这里
        outside = {
            path.relative_to(self.tmp).as_posix()
            for path in self.tmp.rglob("*")
            if path.is_file() and self.live not in path.parents
        }
        vault_files = {f"vault/{rel}" for rel in NOTES}
        self.assertEqual(outside - vault_files, {"product.sqlite3"})
        self.assertFalse(self.replay_guard.exists())
        self.assertEqual(os.environ.get("KS_REPLAY_DIR"), str(self.replay_guard))  # 分析结束后还原
        leftovers = [path for path in (self.live / "shared").rglob("*") if path.is_file()]
        self.assertEqual(leftovers, [])  # 解析新笔记的临时文件用完就删

    def test_result_has_no_note_text(self) -> None:
        result = self.analyze()
        dumped = json.dumps(result.to_dict(), ensure_ascii=False)
        for probe in CONTENT_PROBES:
            self.assertNotIn(probe, dumped)


# ---------------------------------------------------------------- 命令行


def _load_cli():
    spec = importlib.util.spec_from_file_location("w6b_analyze_note_cli", ROOT_DIR / "eval" / "writeback" / "analyze_note.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class CliTests(_Base):
    def run_cli(self, *argv: str, deps: AnalyzeDeps | None = None) -> tuple[int, str, str]:
        cli = _load_cli()
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = cli.main(list(argv), settings=self.settings, deps=deps)
        return code, stdout.getvalue(), stderr.getvalue()

    def test_cli_prints_counts_usage_and_proposal_id_only(self) -> None:
        code, out, err = self.run_cli("--note", NEW, "--job-id", "cli-1", deps=AnalyzeDeps(env=ENV, prices=PRICES))
        self.assertEqual(code, 0, err)
        proposal_id = list_relation_proposals(self.product())[0].proposal_id
        self.assertIn(f"提案号: {proposal_id}", out)
        self.assertIn("条目: 待审 3", out)
        self.assertIn("对话: 调用 2 次", out)
        for phase in PHASE_NAMES:
            self.assertIn(f"阶段: {phase}", err)
        for probe in CONTENT_PROBES:
            self.assertNotIn(probe, out + err)

    def test_cli_json_output_has_no_note_text(self) -> None:
        code, out, _err = self.run_cli("--note", NEW, "--job-id", "cli-2", "--json", deps=AnalyzeDeps(env=ENV, prices=PRICES))
        self.assertEqual(code, 0)
        data = json.loads(out)
        self.assertEqual(data["job_id"], "cli-2")
        self.assertIn("total", data["usage"])
        for key in LINK_RULE_KEYS:  # W11：--json 带上互链规则的五个计数
            self.assertIsInstance(data[key], int, key)
        self.assertEqual(data["links_min_confidence_pct"], 60)
        for probe in CONTENT_PROBES:
            self.assertNotIn(probe, out)

    def test_cli_reports_rejection_and_failure_without_traceback(self) -> None:
        code, out, err = self.run_cli("--note", "../x.md", deps=AnalyzeDeps(env=ENV, prices=PRICES))
        self.assertEqual((code, out), (2, ""))
        self.assertIn("拒绝: invalid_path", err)
        # E2：一节请求失败不再让整次失败，两节都失败才是“对话服务不可用”。
        self.chat.behaviour.update({"甲": "http_500", "乙": "http_500"})
        code, out, err = self.run_cli("--note", NEW, "--job-id", "cli-3", deps=AnalyzeDeps(env=ENV, prices=PRICES))
        self.assertEqual(code, 1)
        self.assertIn("失败: 阶段 judging，原因 chat_unavailable", err)
        self.assertNotIn("Traceback", err)

    def test_cli_help_and_missing_config_in_a_fresh_process(self) -> None:
        script = ROOT_DIR / "eval" / "writeback" / "analyze_note.py"
        env = {
            "PATH": os.environ.get("PATH", ""),
            "KS_VAULT_DIR": str(self.vault),
            "KS_INDEX_DB_PATH": str(self.product_db),
            "KS_RELATION_LIVE_DIR": str(self.live),
            "KS_REPLAY_DIR": str(self.replay_guard),
        }
        helped = subprocess.run(
            [sys.executable, str(script), "--help"], capture_output=True, text=True, env=env, cwd=ROOT_DIR, timeout=60
        )
        self.assertEqual(helped.returncode, 0, helped.stderr)
        self.assertIn("--note", helped.stdout)
        ran = subprocess.run(
            [sys.executable, str(script), "--note", NEW], capture_output=True, text=True, env=env, cwd=ROOT_DIR, timeout=60
        )
        self.assertEqual(ran.returncode, 2, ran.stderr)
        self.assertIn("chat_not_configured", ran.stderr)
        self.assertIn("没有配置", ran.stderr)
        self.assertNotIn("Traceback", ran.stderr)
        self.assertFalse(self.live.exists())


# ---------------------------------------------------------------- relation 契约的放宽（W2 评审稿第 8 节）


class _PairFactory:
    @staticmethod
    def note(key: str) -> NoteVersion:
        return NoteVersion(
            note_key=key, path=f"{key}.md", title=key, commit="c", first_add_time="2026-12-01T00:00:00+00:00",
            folder="", content="正文", char_count=2,
        )

    @staticmethod
    def section(section_id: str) -> SectionRef:
        return SectionRef(section_id=section_id, heading_path="标题", start_line=1, end_line=3, text="## 标题\n正文", char_count=8)

    @classmethod
    def pair(cls, *, dataset_version: str, with_sections: bool, **extra) -> CandidatePair:
        fields = dict(
            pair_id="p_1",
            dataset_version=dataset_version,
            split="dev",
            snapshot_commit="c" * 40,
            new_note=cls.note("n"),
            candidate=cls.note("c"),
            recall=RecallInfo(fused_rank=1, fused_score=0.1),
            materials=Materials(
                new_note_text="正文", new_note_truncated=False, candidate_summary="c", new_outline="n",
                candidate_segments=[Segment(source="candidate", start_line=1, end_line=3, text="正文")],
            ),
        )
        if with_sections:
            fields.update(new_section=cls.section("s_new"), candidate_section=cls.section("s_old"))
        fields.update(extra)
        return CandidatePair(**fields)


class ContractRelaxationTests(unittest.TestCase):
    def test_live_values_are_accepted_and_replay_pairs_serialize_unchanged(self) -> None:
        live = _PairFactory.pair(dataset_version="live-v2", with_sections=True, source="live", split="live", snapshot_commit="")
        self.assertEqual((live.source, live.split, live.snapshot_commit), ("live", "live", ""))
        self.assertEqual(CandidatePair.model_validate_json(live.model_dump_json()), live)
        replay = _PairFactory.pair(dataset_version="replay-v2", with_sections=True)
        dumped = json.loads(replay.model_dump_json())
        self.assertEqual(dumped["source"], "replay")
        self.assertEqual(list(dumped), [
            "pair_id", "dataset_version", "source", "split", "snapshot_commit", "new_note", "candidate",
            "new_section", "candidate_section", "recall", "materials",
        ])

    def test_section_pair_predicate(self) -> None:
        self.assertTrue(is_section_pair(_PairFactory.pair(dataset_version="replay-v2", with_sections=True)))
        self.assertTrue(is_section_pair(_PairFactory.pair(dataset_version="replay-v2", with_sections=False)))
        self.assertFalse(is_section_pair(_PairFactory.pair(dataset_version="replay-v1", with_sections=False)))
        self.assertTrue(is_section_pair(_PairFactory.pair(dataset_version="live-v2", with_sections=True)))
        self.assertTrue(is_section_pair(_PairFactory.pair(dataset_version="other", with_sections=True)))
        for version, with_sections in (("replay-v2", True), ("replay-v1", False), ("live-v2", True), ("other", True)):
            pair = _PairFactory.pair(dataset_version=version, with_sections=with_sections)
            self.assertEqual(single_call.is_v2_pair(pair), is_section_pair(pair))

    def test_section_dataset_without_sections_still_raises(self) -> None:
        for version in ("replay-v2", "live-v2"):
            with self.subTest(version=version):
                pair = _PairFactory.pair(dataset_version=version, with_sections=False)
                with self.assertRaises(ValueError):
                    build_user_message_v2([pair])
                judgments = [
                    PairJudgment(run_id="r", system="B", pair_id="p_1", new_note_key="n", relation="merge", status="ok"),
                    PairJudgment(run_id="r", system="B", pair_id="p_1", new_note_key="n", relation="merge", status="ok"),
                ]
                with self.assertRaises(ValueError):
                    enforce_single_l3(judgments, [pair])


# ---------------------------------------------------------------- E3b2：规范和查证接进分析任务

VERIFY_PROMPT = verify.PROMPT_PATHS["C"].read_text(encoding="utf-8").rstrip("\n")
THIRD = "旧/杂记.md"
THIRD_LINE = "旧做法已废弃"
# 第三篇笔记的正文不到 10 个字，当不了候选章节（不改召回和判断）；查证按字面搜得到它。
VERIFY_NOTES = {**NOTES, THIRD: f"## 杂记\n\n{THIRD_LINE}。\n"}
VERIFY_ENV = {key: value for key, value in ENV.items() if key != "KS_RELATION_VERIFY"}  # 默认开
VERIFY_PHASES = ["indexing", "recalling", "judging", "verifying", "compiling"]
VERIFY_COUNT_KEYS = (
    "pairs_escalated", "verify_delivered", "verify_changed", "verify_incomplete", "verify_retreat_blocked",
)
EMPTY_GUIDE = {"vault": {"until_commit": "", "commits_scanned": 0, "notes": 0}, "kinds": [], "rules": []}
GUIDE = {
    "vault": {"until_commit": "c0ffee", "commits_scanned": 12, "notes": 7},
    "kinds": [{"scope": "旧", "role": "以前写的笔记"}],
    "rules": [{
        "id": "R1", "about": "duplicate", "new_scope": "收件箱", "old_scope": "旧", "habit": "merge",
        "statement": "收件箱里和旧笔记重复的内容会并到旧笔记", "evidence": {"events": 3, "consistent": 3, "examples": []},
    }],
}
_TASK_OLD_RE = re.compile(r"候选笔记的路径是 (.+?)。你最多可以走")
_TASK_INITIAL_RE = re.compile(r"^- 关系：(\w+)$", re.MULTILINE)
_INITIAL_REASON_RE = r"^第 \d 个候选的判断依据$"


def agent_step(action: str, **args: object) -> dict:
    return {"thought": f"下一步：{action}", "action": action, "args": args}


def finish(relation: str, *evidence: tuple[str, str], reason: str = "查证的理由") -> dict:
    return agent_step(
        "finish", relation=relation, confidence=0.75, changed=None,
        evidence=[{"source": source, "quote": quote} for source, quote in evidence], reason=reason,
    )


def _verify_counts(result: AnalysisResult) -> tuple:
    """（送去查证，交了结果，改了关系，没交结果，被防线拦下）"""
    return tuple(getattr(result, key) for key in VERIFY_COUNT_KEYS)


class VerifyChat(FakeChat):
    """`FakeChat` 加上查证：system 消息以 verify_v1 开头的请求是查证的一步。`script[旧笔记路径]` 是那一对每一步的
    回复（按已经走的步数取，超出的取最后一个）；回复是 "http_500" 时这一步的请求失败。没写的对：维持初判、证据为空。
    `verify_requests` 只记查证的请求，`judge_requests` 是其余的（这个文件里取舍关着，就是判断的）。"""

    def __init__(self) -> None:
        super().__init__()
        self.script: dict[str, list] = {}
        self.verify_requests: list[dict] = []

    @property
    def judge_requests(self) -> list[dict]:
        return [request for request in self.requests if request not in self.verify_requests]

    def __call__(self, request, timeout=None):  # noqa: ANN001
        payload = json.loads(request.data.decode("utf-8"))
        if not payload["messages"][0]["content"].startswith(VERIFY_PROMPT):
            return super().__call__(request, timeout)
        self.requests.append(payload)
        self.verify_requests.append(payload)
        task = payload["messages"][1]["content"]
        old = _TASK_OLD_RE.search(task).group(1)
        steps_done = sum(1 for message in payload["messages"] if message["role"] == "assistant")
        replies = self.script.get(old) or [finish(_TASK_INITIAL_RE.search(task).group(1), reason="查证维持初判")]
        reply = replies[min(steps_done, len(replies) - 1)]
        if reply == "http_500":
            raise urllib.error.HTTPError(request.full_url, 500, "fake server error", None, None)
        content = json.dumps(reply, ensure_ascii=False)
        body = {"choices": [{"message": {"content": content}, "finish_reason": "stop"}], "usage": dict(CHAT_USAGE)}
        return _Response(json.dumps(body, ensure_ascii=False).encode("utf-8"))


class _VerifyBase(_Base):
    """查证开着（`KS_RELATION_VERIFY` 不设，即默认）的分析。库里多一篇当不了候选的第三篇笔记。"""

    notes = VERIFY_NOTES

    def setUp(self) -> None:
        super().setUp()
        self.chat = VerifyChat()
        patcher = mock.patch("app.relations.llm.urllib_request.urlopen", side_effect=self.chat)
        patcher.start()
        self.addCleanup(patcher.stop)

    def analyze(
        self,
        job_id: str = "job-1",
        *,
        note: str = NEW,
        env: dict[str, str] | None = None,
        prices: dict | None = None,
        phases: list[str] | None = None,
    ) -> AnalysisResult:
        return analyze_note(
            note_path=note,
            settings=self.settings,
            job_id=job_id,
            deps=AnalyzeDeps(env={**VERIFY_ENV, **(env or {})}, prices=PRICES if prices is None else prices),
            on_phase=phases.append if phases is not None else None,
        )

    def fresh_dirs(self, tag: str) -> None:
        """换一套线上数据目录和产品库（同一个库），两次分析互不影响。"""
        self.live = self.tmp / f"live-{tag}"
        self.product_db = self.tmp / f"product-{tag}.sqlite3"
        self.settings = Settings(vault_dir=self.vault, index_db_path=self.product_db, relation_live_dir=self.live)

    def trajectories(self, job_id: str = "job-1") -> dict[str, dict]:
        """{旧笔记路径: 那一对的轨迹}"""
        path = self.live / "runs" / job_id / "trajectories.jsonl"
        lines = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        by_old = {line["candidate_path"]: line for line in lines}
        self.assertEqual(len(by_old), len(lines))
        return by_old

    def write_guide(self, content: str) -> None:
        path = active_guide_path(self.live)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    @staticmethod
    def evidence_of(item) -> list[tuple]:  # noqa: ANN001
        return [(entry.side, entry.quote, entry.verified) for entry in item.evidence]

    def run_job(self) -> object:
        """经过任务执行器跑一次（`analysis_job` 表在临时产品库里），等它结束，返回任务。"""
        runner = AnalysisJobRunner(
            settings=self.settings,
            analyze=partial(analyze_note, deps=AnalyzeDeps(env=VERIFY_ENV, prices=PRICES)),
            prices=PRICES,
            code_version=lambda: "test",
        )
        self.addCleanup(runner.stop, 30)
        job_id = runner.submit(NEW).job_id
        deadline = time.monotonic() + 60
        while True:
            job = runner.get(job_id)
            if job is not None and job.status in (AnalysisJobStatus.DONE, AnalysisJobStatus.FAILED):
                return job
            if time.monotonic() > deadline:
                self.fail(f"job {job_id} did not finish")
            time.sleep(0.05)


# 初判给甲方案 ↔ 甲一（合并）的证据：新章节正文里的一句和候选章节里的标记（`FakeChat._answer`）。
INITIAL_MERGE_EVIDENCE = [(NoteRole.NEW, FILLER["甲"][:6], True), (NoteRole.OLD, "关系标记：甲合并", True)]


class VerifyStepTests(_VerifyBase):
    def test_merge_retreated_with_grounds_becomes_a_link_with_evidence_sided_by_location(self) -> None:
        """【测】初判合并的一对进了查证、有 verifying 阶段；查证改成互链且有凭据 → 提案里是互链；证据出处在候选章节
        正文 → 旧笔记一侧，在动作结果 → 不出现在条目里。轨迹、账本、计数都记下。"""
        self.chat.script[OLD_MERGE] = [
            agent_step("search", text=THIRD_LINE),
            finish("link", ("search", THIRD_LINE), (OLD_MERGE, "关系标记：甲合并"), (NEW, FILLER["甲"][:6]),
                   reason="搜到旧做法已经废弃，两节只是相关"),
        ]
        phases: list[str] = []
        result = self.analyze(phases=phases)
        self.assertEqual(phases, VERIFY_PHASES)
        self.assertEqual(list(result.phase_seconds), VERIFY_PHASES)
        # 甲方案 ↔ 甲一（合并）和乙方案 ↔ 乙一（取代）送去查证；别的对把握都不低于 0.6。
        self.assertEqual(_verify_counts(result), (2, 2, 1, 0, 0))
        proposal = self.proposal(result.proposal_id)
        items = self.items_by_pair(proposal)
        merge = items[("甲方案", OLD_MERGE)]
        self.assertEqual((merge.relation, merge.status), (Relation.LINK, ItemStatus.PENDING))
        self.assertEqual(merge.reason, "搜到旧做法已经废弃，两节只是相关")
        self.assertEqual(
            self.evidence_of(merge), [(NoteRole.OLD, "关系标记：甲合并", True), (NoteRole.NEW, FILLER["甲"][:6], True)]
        )
        for item in proposal.items:
            self.assertNotIn(THIRD_LINE, json.dumps([entry.quote for entry in item.evidence], ensure_ascii=False))
        # 乙方案 ↔ 乙一：查证维持取代，证据为空 → 条目带着初判的证据，理由是查证的。
        supersede = items[("乙方案", OLD_SUPERSEDE)]
        self.assertEqual((supersede.relation, supersede.reason), (Relation.SUPERSEDE, "查证维持初判"))
        self.assertEqual(
            self.evidence_of(supersede), [(NoteRole.NEW, FILLER["乙"][:6], True), (NoteRole.OLD, "关系标记：乙取代", True)]
        )

        # 轨迹：一行一对，带最终的关系和标记。
        trajectories = self.trajectories()
        self.assertEqual(set(trajectories), {OLD_MERGE, OLD_SUPERSEDE})
        merged = trajectories[OLD_MERGE]
        self.assertEqual((merged["stop_reason"], merged["initial"]["relation"]), ("finished", "merge"))
        self.assertEqual((merged["final"]["relation"], merged["final"]["changed"]), ("link", True))
        self.assertEqual([step["action"] for step in merged["steps"]], ["search", "finish"])
        self.assertNotIn("guard", merged)
        self.assertEqual((trajectories[OLD_SUPERSEDE]["final"]["relation"], trajectories[OLD_SUPERSEDE]["final"]["changed"]),
                         ("supersede", False))
        # 账本：查证的每一次调用都在这次分析的账本里，算进用量。
        rows = [row for row in self.ledger_rows() if row.kind == "chat"]
        verify_rows = [row for row in rows if row.system == "C"]
        self.assertEqual(len(verify_rows), len(self.chat.verify_requests))
        self.assertEqual(len(verify_rows), 3)  # 合并的一对两步，取代的一对一步
        self.assertTrue(all((row.prompt_version, row.run_id, row.new_note_key, row.status) == ("verify_v1", "job-1", NEW, "ok")
                            for row in verify_rows))
        self.assertEqual(result.usage.chat.calls, len(self.chat.requests))
        # 计数进任务的 counts；原文只在线上数据目录。
        counts = counts_from_result(result)
        self.assertEqual({key: counts[key] for key in VERIFY_COUNT_KEYS}, dict(zip(VERIFY_COUNT_KEYS, (2, 2, 1, 0, 0))))
        dumped = json.dumps(result.to_dict(), ensure_ascii=False)
        for probe in (*CONTENT_PROBES, THIRD_LINE):
            self.assertNotIn(probe, dumped)
        outside = {
            path.relative_to(self.tmp).as_posix()
            for path in self.tmp.rglob("*")
            if path.is_file() and self.live not in path.parents
        }
        self.assertEqual(outside - {f"vault/{rel}" for rel in VERIFY_NOTES}, {"product.sqlite3"})

    def test_retreat_without_grounds_keeps_the_merge_and_its_evidence(self) -> None:
        """【测】没有凭据的撤回（只引了初判看过的材料）→ 提案里仍是合并，理由和证据是初判的，`verify_retreat_blocked` 为 1。"""
        self.chat.script[OLD_MERGE] = [finish("link", (OLD_MERGE, "关系标记：甲合并"), reason="查证想撤回合并")]
        result = self.analyze()
        self.assertEqual(_verify_counts(result), (2, 2, 0, 0, 1))
        merge = self.items_by_pair(self.proposal(result.proposal_id))[("甲方案", OLD_MERGE)]
        self.assertEqual(merge.relation, Relation.MERGE)
        self.assertRegex(merge.reason, _INITIAL_REASON_RE)
        self.assertEqual(self.evidence_of(merge), INITIAL_MERGE_EVIDENCE)
        trajectory = self.trajectories()[OLD_MERGE]
        self.assertEqual(trajectory["guard"], "retreat_unsupported")
        self.assertEqual(trajectory["result"]["relation"], "link")  # 模型交的结果照样留在轨迹里
        self.assertEqual(trajectory["final"]["relation"], "merge")
        self.assertIn("retreat_unsupported", trajectory["final"]["flags"])

    def test_merge_kept_with_no_evidence_carries_the_initial_evidence(self) -> None:
        """【测】查证维持合并、证据为空 → 条目带着初判的证据（理由是查证给的那一句）。"""
        self.chat.script[OLD_MERGE] = [finish("merge", reason="查证维持合并")]
        result = self.analyze()
        self.assertEqual(_verify_counts(result), (2, 2, 0, 0, 0))
        merge = self.items_by_pair(self.proposal(result.proposal_id))[("甲方案", OLD_MERGE)]
        self.assertEqual((merge.relation, merge.reason), (Relation.MERGE, "查证维持合并"))
        self.assertEqual(self.evidence_of(merge), INITIAL_MERGE_EVIDENCE)

    def test_every_verify_call_failing_still_finishes_the_analysis(self) -> None:
        """【测】查证的调用全部失败 → 分析照常完成，合并和取代退成互链（带标记），`verify_incomplete` 计数对。"""
        self.chat.script = {OLD_MERGE: ["http_500"], OLD_SUPERSEDE: ["http_500"]}
        phases: list[str] = []
        result = self.analyze(phases=phases)
        self.assertEqual(phases, VERIFY_PHASES)
        self.assertEqual(_verify_counts(result), (2, 0, 0, 2, 0))
        items = self.items_by_pair(self.proposal(result.proposal_id))
        for key in (("甲方案", OLD_MERGE), ("乙方案", OLD_SUPERSEDE)):
            self.assertEqual((items[key].relation, items[key].status), (Relation.LINK, ItemStatus.PENDING), key)
            self.assertRegex(items[key].reason, _INITIAL_REASON_RE)
        self.assertEqual(self.evidence_of(items[("甲方案", OLD_MERGE)]), INITIAL_MERGE_EVIDENCE)
        # 每一对第一步的 chat() 试 3 次，全部失败、都在账本里；查证不再往下走。
        verify_rows = [row for row in self.ledger_rows() if row.system == "C"]
        self.assertEqual(len(verify_rows), 6)
        self.assertTrue(all(row.status == "failed" and row.error == "HTTP Error 500: fake server error"
                            for row in verify_rows))
        self.assertEqual(result.usage.chat.failed_calls, 6)
        for trajectory in self.trajectories().values():
            self.assertEqual(trajectory["stop_reason"], "error")
            self.assertEqual((trajectory["final"]["relation"], trajectory["final"]["changed"]), ("link", False))
            self.assertIn("verify_incomplete", trajectory["final"]["flags"])

    def test_an_unexpected_exception_while_verifying_one_pair_is_handled_as_no_result(self) -> None:
        real_check = verify.Verifier.check

        def flaky(verifier, pair, initial, ctx):  # noqa: ANN001
            if pair.candidate.path == OLD_MERGE:
                raise RuntimeError("查证里出了意外 春天播种")
            return real_check(verifier, pair, initial, ctx)

        with mock.patch.object(verify.Verifier, "check", flaky):
            result = self.analyze()
        self.assertEqual(_verify_counts(result), (2, 1, 0, 1, 0))
        items = self.items_by_pair(self.proposal(result.proposal_id))
        self.assertEqual(items[("甲方案", OLD_MERGE)].relation, Relation.LINK)
        self.assertEqual(items[("乙方案", OLD_SUPERSEDE)].relation, Relation.SUPERSEDE)
        trajectory = self.trajectories()[OLD_MERGE]
        self.assertEqual((trajectory["stop_reason"], trajectory["error"]), ("exception", "RuntimeError"))
        self.assertIn("verify_incomplete", trajectory["final"]["flags"])

    def test_verify_requests_keep_thinking_while_judging_turns_it_off(self) -> None:
        """【测】查证的请求里思考没有被关掉（初判关了）；每次调用的截止照旧。"""
        self.chat.script[OLD_MERGE] = [agent_step("read_section", path=OLD_MERGE), finish("merge")]
        seen: list[tuple] = []
        real_chat = agent_loop.chat

        def chat_spy(messages, *, config, **kwargs):  # noqa: ANN001
            seen.append((kwargs["system"], config.thinking, config.call_deadline_s))
            return real_chat(messages, config=config, **kwargs)

        with mock.patch("app.relations.agent_loop.chat", side_effect=chat_spy):
            self.analyze()
        self.assertEqual(len(self.chat.verify_requests), 3)
        for request in self.chat.verify_requests:
            self.assertNotIn("thinking", request)
        self.assertTrue(self.chat.judge_requests)
        for request in self.chat.judge_requests:
            self.assertEqual(request["thinking"], {"type": "disabled"})
        self.assertEqual(set(seen), {("C", None, 110.0)})

    def test_verifier_is_the_measured_one_on_the_live_vault(self) -> None:
        """`Verifier("C", 空规范, vault=LiveVault(…), guarded=True, pair_deadline_s=…)`，上游格式照初判；几对同时查，
        并发上限同判断。"""
        with (
            mock.patch.object(analyze, "Verifier", wraps=verify.Verifier) as verifier_spy,
            mock.patch.object(analyze, "ThreadPoolExecutor", wraps=analyze.ThreadPoolExecutor) as pool_spy,
        ):
            self.analyze("job-default")
            args, kwargs = verifier_spy.call_args
            self.assertEqual(args, ("C", EMPTY_GUIDE))
            self.assertEqual(
                {key: kwargs[key] for key in ("guarded", "pair_deadline_s", "upstream_prompt_version")},
                {"guarded": True, "pair_deadline_s": 90.0, "upstream_prompt_version": "b_v3"},
            )
            vault = kwargs["vault"]
            self.assertIsInstance(vault, analyze.LiveVault)
            self.assertEqual(vault.vault_dir, self.vault.resolve())
            self.assertEqual(vault.hidden, frozenset({NEW}))
            self.assertEqual(vault.exclude, frozenset({"归档", ".obsidian"}))
            self.assertEqual(
                [(call.kwargs["max_workers"], call.kwargs["thread_name_prefix"]) for call in pool_spy.call_args_list],
                [(2, "relation-judge"), (2, "relation-verify")],
            )
            pool_spy.reset_mock()
            self.analyze("job-limits", env={"KS_RELATION_VERIFY_DEADLINE_S": "30", "KS_RELATION_JUDGE_CONCURRENCY": "1"})
            self.assertEqual(verifier_spy.call_args.kwargs["pair_deadline_s"], 30.0)
            self.assertEqual(pool_spy.call_args_list, [])  # 并发 1：一对一对查
            self.analyze("job-no-limit", env={"KS_RELATION_VERIFY_DEADLINE_S": " OFF "})
            self.assertIsNone(verifier_spy.call_args.kwargs["pair_deadline_s"])

    def test_switch_off_means_no_verifying_phase_and_the_same_requests(self) -> None:
        """【测】`KS_RELATION_VERIFY=off` → 没有 verifying 阶段，请求和不接查证时相同（只有判断的请求，和开着时的
        判断请求一样），计数为空（任务的 counts 里没有这几个键）。"""
        on = self.analyze("job-on")
        self.assertEqual(on.pairs_escalated, 2)
        on_judging = sorted(json.dumps(request, ensure_ascii=False) for request in self.chat.judge_requests)
        self.assertTrue(self.chat.verify_requests)
        self.fresh_dirs("off")
        start = len(self.chat.requests)
        phases: list[str] = []
        off = self.analyze("job-off", env={"KS_RELATION_VERIFY": " Off "}, phases=phases)
        off_requests = self.chat.requests[start:]
        self.assertEqual(phases, PHASE_NAMES)
        self.assertTrue(off_requests)
        self.assertFalse([request for request in off_requests if request in self.chat.verify_requests])
        self.assertEqual(sorted(json.dumps(request, ensure_ascii=False) for request in off_requests), on_judging)
        self.assertEqual(_verify_counts(off), (None,) * 5)
        self.assertFalse(set(VERIFY_COUNT_KEYS) & set(counts_from_result(off)))
        self.assertFalse((self.live / "runs" / "job-off" / "trajectories.jsonl").exists())
        self.assertEqual([row for row in self.ledger_rows("job-off") if row.system == "C"], [])
        items = self.items_by_pair(self.proposal(off.proposal_id))
        self.assertEqual(items[("甲方案", OLD_MERGE)].relation, Relation.MERGE)

    def test_switch_values_and_invalid_settings_are_rejected_before_any_call(self) -> None:
        for value in ("", "  ", "on", "ON", " On "):
            with self.subTest(value=value):
                self.assertTrue(analyze._verify_on({"KS_RELATION_VERIFY": value}))
        self.assertTrue(analyze._verify_on({}))  # 没有这一项 = 开
        for value in ("off", "OFF", " Off "):
            with self.subTest(value=value):
                self.assertFalse(analyze._verify_on({"KS_RELATION_VERIFY": value}))
        cases = {
            "KS_RELATION_VERIFY": ("yes", "1", "true", "0", "false", "of f", "开"),
            "KS_RELATION_VERIFY_DEADLINE_S": ("0", "-3", "abc", "nan", "inf"),
        }
        for name, values in cases.items():
            for value in values:
                with self.subTest(name=name, value=value):
                    with self.assertRaises(AnalyzeRejected) as raised:
                        self.analyze(env={name: value})
                    self.assertEqual(raised.exception.reason, "invalid_verify")
        self.assertEqual((self.chat.requests, self.embed.calls), ([], []))
        self.assertFalse(self.live.exists())

    def test_job_table_records_the_verifying_phase_and_the_counts(self) -> None:
        """【测】任务表里有 verifying 阶段（排在 judging 和 compiling 之间），计数进任务的 counts。"""
        job = self.run_job()
        self.assertEqual((job.status, job.prompt_version), (AnalysisJobStatus.DONE, "b_v3"))
        phase_started = load_phase_started(self.product(), job.job_id)
        self.assertEqual(sorted(phase_started, key=phase_started.get), VERIFY_PHASES)
        self.assertEqual({key: job.counts[key] for key in VERIFY_COUNT_KEYS}, dict(zip(VERIFY_COUNT_KEYS, (2, 2, 0, 0, 0))))
        self.assertGreater(job.usage.chat_calls, len(self.chat.judge_requests))  # 查证的调用也算进任务的用量

    def test_item_evidence_from_verifier_sides_by_location(self) -> None:
        """【测】查证的证据按出处归边：两个“新”的材料标签 → 新笔记一侧，两个“候选”的 → 旧笔记一侧；动作结果的、
        没核对到的、引文为空的不进条目（不看模型自己写的 source）。"""
        pair = _PairFactory.pair(dataset_version="live-v2", with_sections=True)
        labels = [label for label, _text in verify.materials_shown(pair)]
        self.assertEqual(set(labels), analyze.VERIFY_NEW_LOCATIONS | analyze.VERIFY_OLD_LOCATIONS)
        self.assertEqual(set(labels[:2]), analyze.VERIFY_NEW_LOCATIONS)
        evidence = [
            Evidence(source="旧/甲一.md", quote="候选正文里的一句", location="材料:候选章节正文", verified=True),
            Evidence(source="search", quote="第三篇里的一行", location="动作:search（第 1 个动作）", verified=True),
            Evidence(source="new", quote="新章节里的一句", location="材料:新章节正文", verified=True),
            Evidence(source="candidate", quote="没核对到的一句", location="", verified=False),
            Evidence(source="收件箱/新笔记.md", quote="新目录", location="材料:新笔记目录", verified=True),
            Evidence(source="new", quote="旧目录", location="材料:候选笔记目录", verified=True),
            Evidence(source="旧/甲一.md", quote="  ", location="材料:候选章节正文", verified=True),
        ]
        self.assertEqual(
            [(entry.side, entry.quote, entry.verified) for entry in item_evidence_from_verifier(evidence)],
            [(NoteRole.OLD, "候选正文里的一句", True), (NoteRole.NEW, "新章节里的一句", True),
             (NoteRole.NEW, "新目录", True), (NoteRole.OLD, "旧目录", True)],
        )


class NothingToVerifyTests(_VerifyBase):
    notes: dict[str, str] = {}

    def test_no_pair_to_verify_means_no_verifying_phase(self) -> None:
        """【测】没有要查的对 → 没有 verifying 阶段，不调查证，计数是 0（在 counts 里）。"""
        self.write_note(W11_NEW, _note("甲方案", "甲"))
        self.write_note("旧/甲.md", _note("甲细节", "甲", "甲互链@0.8"))
        phases: list[str] = []
        result = self.analyze(note=W11_NEW, phases=phases)
        self.assertEqual(phases, PHASE_NAMES)
        self.assertEqual(_verify_counts(result), (0, 0, 0, 0, 0))
        self.assertEqual(self.chat.verify_requests, [])
        self.assertFalse((self.live / "runs" / "job-1" / "trajectories.jsonl").exists())
        self.assertEqual(self.items_by_pair(self.proposal(result.proposal_id))[("甲方案", "旧/甲.md")].relation,
                         Relation.LINK)

    def test_a_link_judged_with_less_than_half_confidence_is_verified_too(self) -> None:
        self.write_note(W11_NEW, _note("甲方案", "甲"))
        self.write_note("旧/甲.md", _note("甲细节", "甲", "甲互链@0.4"))
        result = self.analyze(note=W11_NEW)
        self.assertEqual(_verify_counts(result), (1, 1, 0, 0, 0))
        self.assertEqual(len(self.chat.verify_requests), 1)
        self.assertIn("- 送来核实的原因：初判的把握低于 0.5", self.chat.verify_requests[0]["messages"][1]["content"])


class GuideTests(_VerifyBase):
    def test_active_guide_goes_into_the_judge_and_the_verifier(self) -> None:
        """【测】有生效的规范：初判用 B+（bplus_v2），系统消息以规范的渲染文本结尾，账本里是带规范的版本号；查证带着
        同一份规范，上游格式是 bplus_v2。"""
        self.write_guide(json.dumps(GUIDE, ensure_ascii=False))
        with mock.patch.object(analyze, "Verifier", wraps=verify.Verifier) as verifier_spy:
            result = self.analyze()
        rendered = render_guide(GUIDE)
        expected_system = PROMPT_PATHS["bplus_v2"].read_text(encoding="utf-8").rstrip("\n") + "\n\n" + rendered
        judging = self.chat.judge_requests
        self.assertEqual(len(judging), 2)
        for request in judging:
            self.assertTrue(request["messages"][0]["content"].endswith(rendered))
            self.assertEqual(request["messages"][0]["content"], expected_system)
            self.assertEqual(request["thinking"], {"type": "disabled"})
        judge_rows = [row for row in self.ledger_rows() if row.kind == "chat" and row.system != "C"]
        self.assertEqual(len(judge_rows), 2)
        self.assertTrue(all((row.system, row.prompt_version) == ("Bplus", "bplus_v2") for row in judge_rows))
        self.assertEqual(result.prompt_version, "bplus_v2")
        self.assertEqual(verifier_spy.call_args.args, ("C", GUIDE))
        self.assertEqual(verifier_spy.call_args.kwargs["upstream_prompt_version"], "bplus_v2")
        self.assertTrue(self.chat.verify_requests)
        for request in self.chat.verify_requests:
            self.assertTrue(request["messages"][0]["content"].endswith(rendered))

    def test_unreadable_guide_rejects_the_analysis_before_any_call(self) -> None:
        """【测】规范文件坏了 → 这次分析被拒绝（`invalid_guide`），一次模型都不调；不悄悄退回不带规范的判断。"""
        for content in ("{坏了", json.dumps({"vault": {}, "kinds": [], "rules": []}), json.dumps([1, 2])):
            with self.subTest(content=content):
                self.write_guide(content)
                with self.assertRaises(AnalyzeRejected) as raised:
                    self.analyze()
                self.assertEqual(raised.exception.reason, "invalid_guide")
        self.assertEqual((self.chat.requests, self.embed.calls), ([], []))
        self.assertFalse((self.live / "runs").exists())

    def test_job_fails_with_invalid_guide(self) -> None:
        self.write_guide("{坏了")
        job = self.run_job()
        self.assertEqual((job.status, job.error_code), (AnalysisJobStatus.FAILED, "invalid_guide"))
        self.assertEqual((self.chat.requests, self.embed.calls), ([], []))


# ---------------------------------------------------------------- E4a：判断缓存接进分析

# 判断缓存（默认开）、查证（默认开）、互链取舍（默认开）全开着的分析：三个调用处都走缓存。
CACHE_ENV = {
    key: value for key, value in VERIFY_ENV.items() if key not in ("KS_RELATION_JUDGE_CACHE", "KS_RELATION_LINK_SELECT")
}
# sha256 of the request bodies (joined with "\n", in the order sent) the pre-E4a code (cb87c6c) sent in
# `test_switch_off_requests_are_byte_for_byte_the_pre_e4a_ones`'s run, per kind: (count, sha256). Computed by
# running that same scenario on an extracted copy of cb87c6c.
PRE_E4A_REQUESTS = {
    "judge": (2, "90d269c74d7eef1208b6f062702d2cd4157f16155aea231b4b070dbf129004ab"),
    "verify": (3, "d326322f4fb573ea878a92da9c6aef31f60d6052f527e91bca1e69b58873bbe6"),
    "select": (1, "a3fe5115ba5600596b79aa538e1c66402a32cb77b9f63d3f167ca384f3248516"),
}
FIXED_MTIME = 1_750_000_000.0


def _request_kind(request: dict) -> str:
    system = request["messages"][0]["content"]
    if system in LINK_SELECT_PROMPTS:
        return "select"
    return "verify" if system.startswith(VERIFY_PROMPT) else "judge"


class _CacheBase(_VerifyBase):
    """判断缓存开着（`KS_RELATION_JUDGE_CACHE` 不设）、查证和互链取舍也开着的分析；同一个产品库、同一个线上数据目录。"""

    def setUp(self) -> None:
        super().setUp()
        self.bodies: list[bytes] = []
        real = self.chat

        def recording(request, timeout=None):  # noqa: ANN001
            self.bodies.append(request.data)
            return real(request, timeout)

        patcher = mock.patch("app.relations.llm.urllib_request.urlopen", side_effect=recording)
        patcher.start()
        self.addCleanup(patcher.stop)

    def analyze(  # type: ignore[override]
        self,
        job_id: str = "job-1",
        *,
        env: dict[str, str] | None = None,
        cache_not_before: datetime | None = None,
        phases: list[str] | None = None,
        resume: bool = False,
        on_phase: Callable[[str], None] | None = None,
    ) -> AnalysisResult:
        if phases is not None:
            on_phase = phases.append
        return analyze_note(
            note_path=NEW,
            settings=self.settings,
            job_id=job_id,
            deps=AnalyzeDeps(env={**CACHE_ENV, **(env or {})}, prices=PRICES),
            on_phase=on_phase,
            cache_not_before=cache_not_before,
            resume=resume,
        )

    def sent_since(self, start: int) -> dict[str, list[dict]]:
        """第 `start` 个请求之后发出去的请求，按种类分开（judge / verify / select）。"""
        kinds: dict[str, list[dict]] = {"judge": [], "verify": [], "select": []}
        for request in self.chat.requests[start:]:
            kinds[_request_kind(request)].append(request)
        return kinds

    def chat_rows(self, job_id: str) -> list[UsageRecord]:
        return [row for row in self.ledger_rows(job_id) if row.kind == "chat"]

    @staticmethod
    def a_moment_after_now() -> datetime:
        """一个严格晚于此前一切写入的时刻。"""
        before = datetime.now(timezone.utc)
        while datetime.now(timezone.utc) <= before:
            pass
        return datetime.now(timezone.utc)

    @property
    def cache_path(self) -> Path:
        return self.live / "judge_cache.sqlite3"


class JudgeCacheSwitchTests(_CacheBase):
    def test_switch_values_and_an_invalid_value_is_rejected_before_any_call(self) -> None:
        for value in ("", "  ", "on", "ON", " On "):
            with self.subTest(value=value):
                self.assertTrue(analyze._judge_cache_on({"KS_RELATION_JUDGE_CACHE": value}))
        self.assertTrue(analyze._judge_cache_on({}))  # 没有这一项 = 开
        for value in ("off", "OFF", " Off "):
            with self.subTest(value=value):
                self.assertFalse(analyze._judge_cache_on({"KS_RELATION_JUDGE_CACHE": value}))
        for value in ("yes", "1", "true", "0", "false", "of f", "开"):
            with self.subTest(value=value):
                with self.assertRaises(AnalyzeRejected) as raised:
                    self.analyze(env={"KS_RELATION_JUDGE_CACHE": value})
                self.assertEqual(raised.exception.reason, "invalid_judge_cache")
        self.assertEqual((self.chat.requests, self.embed.calls), ([], []))
        self.assertFalse(self.live.exists())

    def test_switch_off_requests_are_byte_for_byte_the_pre_e4a_ones(self) -> None:
        """【测】开关关着时，判断和查证的请求与改之前逐字节相同（库里没有提案时取舍的也相同）；不建缓存文件、
        没有命中计数（任务的 counts 里没有这个键）。"""
        for rel in self.notes:
            os.utime(self.vault / rel, (FIXED_MTIME, FIXED_MTIME))
        self.chat.script[OLD_MERGE] = [agent_step("search", text=THIRD_LINE), finish("merge", reason="查证维持合并")]
        result = self.analyze(env={"KS_RELATION_JUDGE_CACHE": "off", "KS_RELATION_JUDGE_CONCURRENCY": "1"})
        by_kind: dict[str, list[bytes]] = {"judge": [], "verify": [], "select": []}
        for body in self.bodies:
            by_kind[_request_kind(json.loads(body))].append(body)
        self.assertEqual(
            {kind: (len(bodies), hashlib.sha256(b"\n".join(bodies)).hexdigest()) for kind, bodies in by_kind.items()},
            PRE_E4A_REQUESTS,
        )
        self.assertFalse(self.cache_path.exists())
        self.assertIsNone(result.chat_cache_hits)
        self.assertNotIn("chat_cache_hits", counts_from_result(result))
        self.assertFalse(any("cache_hit" in row.flags for row in self.ledger_rows()))

    def test_a_broken_cache_file_does_not_fail_the_analysis(self) -> None:
        """【测】缓存文件是坏的：分析照常做完，模型照常被调；文件原样不动，日志里只有异常类名。"""
        self.live.mkdir(parents=True)
        garbage = b"not a sqlite database " * 64
        self.cache_path.write_bytes(garbage)
        with self.assertLogs("app.relations.judge_cache", level="WARNING") as logs:
            first = self.analyze("job-1")
            second = self.analyze("job-2")
        for result in (first, second):
            self.assertEqual(result.chat_cache_hits, 0)
            self.assertGreater(result.usage.chat.calls, 0)
            self.assertEqual(result.usage.chat.failed_calls, 0)
        self.assertIsNotNone(first.proposal_id)
        self.assertEqual(len(self.sent_since(0)["judge"]), 4)  # both runs really judged both sections
        self.assertEqual(self.cache_path.read_bytes(), garbage)
        for line in logs.output:
            self.assertTrue(line.endswith("DatabaseError"), line)
            for probe in CONTENT_PROBES:
                self.assertNotIn(probe, line)


class JudgeCacheAnalysisTests(_CacheBase):
    def test_an_unchanged_note_analysed_again_sends_nothing_and_proposes_nothing_new(self) -> None:
        """【测】同一篇不改连跑两次（同一个产品库、同一个线上数据目录，第二次用新的任务号）：第二次对话接口 0 次请求、
        `usage.chat.calls == 0`、`chat_cache_hits` 等于第一次被采用的对话调用数，不产生新的条目。"""
        first = self.analyze("job-1")
        sent = self.sent_since(0)
        self.assertEqual({kind: len(requests) for kind, requests in sent.items()}, {"judge": 2, "verify": 2, "select": 1})
        self.assertEqual(first.chat_cache_hits, 0)
        self.assertEqual(first.usage.chat.calls, 5)
        self.assertIsNotNone(first.proposal_id)
        self.assertTrue(self.cache_path.is_file())
        before = len(self.chat.requests)

        second = self.analyze("job-2")
        self.assertEqual(len(self.chat.requests), before)  # the fake urlopen saw no chat request at all
        self.assertEqual(second.usage.chat.calls, 0)
        self.assertEqual((second.usage.chat.priced_calls, second.usage.chat.unpriced_calls), (0, 0))
        self.assertEqual((second.usage.chat.input_tokens, second.usage.chat.cost), (0, 0.0))
        self.assertEqual(second.chat_cache_hits, first.usage.chat.calls)
        self.assertEqual(counts_from_result(second)["chat_cache_hits"], 5)
        self.assertIsNone(second.proposal_id)
        self.assertEqual(second.items_deduped, first.candidate_pairs)
        self.assertEqual(len(list_relation_proposals(self.product())), 1)
        # Same judgments and verification as the first time: same escalations, same verdicts.
        self.assertEqual(_verify_counts(second), _verify_counts(first))
        self.assertEqual((second.links_select_input, second.links_select_failed), (first.links_select_input, 0))
        # Every chat row of the second run is a hit pointing at a row of the first.
        first_ids = {row.call_id for row in self.chat_rows("job-1")}
        rows = self.chat_rows("job-2")
        self.assertEqual(len(rows), 5)
        for row in rows:
            self.assertIn("cache_hit", row.flags)
            self.assertIn(row.cached_from, first_ids)
            self.assertEqual((row.status, row.input_tokens, row.output_tokens), ("ok", 0, 0))
        self.assertEqual(sorted(row.system for row in rows), sorted(row.system for row in self.chat_rows("job-1")))
        # Traces and trajectories are still written.
        self.assertTrue((self.live / "runs" / "job-2" / "traces.jsonl").exists())
        self.assertEqual(set(self.trajectories("job-2")), set(self.trajectories("job-1")))

    def test_one_changed_section_sends_only_its_own_requests(self) -> None:
        """【测】只改一节正文再跑：只有这一节的判断请求被发出去，其余章节命中；它引出的查证、互链取舍分开数。"""
        self.analyze("job-1")
        start = len(self.chat.requests)
        changed = NEW_TEXT.replace(_body("乙"), _body("乙") + "乙方案后来补了一句。")
        self.assertNotEqual(changed, NEW_TEXT)
        self.write_note(NEW, changed)
        result = self.analyze("job-2")
        sent = self.sent_since(start)
        self.assertEqual(len(sent["judge"]), 1)
        self.assertEqual(_request_topic(sent["judge"][0]["messages"][1]["content"]), "乙")
        self.assertIn("乙方案后来补了一句。", sent["judge"][0]["messages"][1]["content"])
        # The changed section's supersede pair is verified again (its request carries the new text); the
        # unchanged section's merge pair and the link selection (only the unchanged section's link) hit.
        self.assertEqual((len(sent["verify"]), len(sent["select"])), (1, 0))
        self.assertIn("乙方案后来补了一句。", sent["verify"][0]["messages"][1]["content"])
        self.assertEqual(result.usage.chat.calls, 2)
        self.assertEqual(result.chat_cache_hits, 3)
        judge_rows = [row for row in self.chat_rows("job-2") if row.system == "B"]
        self.assertEqual(sorted("cache_hit" in row.flags for row in judge_rows), [False, True, True])  # incl. select
        self.assertIsNotNone(result.proposal_id)  # the changed section's pairs are new

    def test_cache_not_before_sends_every_request_again_and_then_they_hit(self) -> None:
        """【测】给了一个晚于已有条目的时刻：每个请求都真的发出去，之后同样的参数再跑一遍就全部命中。"""
        first = self.analyze("job-1")
        first_bodies = sorted(self.bodies)
        cutoff = self.a_moment_after_now()
        self.bodies.clear()
        fresh = self.analyze("job-2", cache_not_before=cutoff)
        self.assertEqual(sorted(self.bodies), first_bodies)  # the very same requests, really sent
        self.assertEqual((fresh.usage.chat.calls, fresh.chat_cache_hits), (first.usage.chat.calls, 0))
        self.bodies.clear()
        again = self.analyze("job-3", cache_not_before=cutoff)  # what job-2 wrote counts
        self.assertEqual(self.bodies, [])
        self.assertEqual((again.usage.chat.calls, again.chat_cache_hits), (0, first.usage.chat.calls))
        cached_from = {row.cached_from for row in self.chat_rows("job-3")}
        self.assertEqual(cached_from, {row.call_id for row in self.chat_rows("job-2")})

    def test_a_changed_modification_time_does_not_change_the_requests(self) -> None:
        """【测】文件的修改时间变了（平台没有创建时间）：这篇笔记各章节的请求不变（新笔记、候选笔记都是第一次见到时
        记下的入库时间）。开关关着时照旧跟着修改时间走。"""
        no_birthtime = partial(_without_birthtime, analyze.first_add_time_of)
        with mock.patch.object(analyze, "first_add_time_of", side_effect=no_birthtime):
            for rel in self.notes:
                os.utime(self.vault / rel, (FIXED_MTIME, FIXED_MTIME))
            self.analyze("job-1")
            first = sorted(self.bodies)
            for rel in self.notes:
                os.utime(self.vault / rel, (FIXED_MTIME + 86_400, FIXED_MTIME + 86_400))
            self.bodies.clear()
            self.analyze("job-2", cache_not_before=self.a_moment_after_now())  # force the requests out to compare
            self.assertEqual(sorted(self.bodies), first)
            judge_users = [
                request["messages"][1]["content"]
                for request in map(json.loads, first)
                if _request_kind(request) == "judge"
            ]
            stamp = datetime.fromtimestamp(FIXED_MTIME, tz=timezone.utc).isoformat()
            self.assertEqual(len(judge_users), 2)
            for user in judge_users:
                self.assertEqual(user.count(f"- 入库时间：{stamp}"), user.count("- 入库时间："))
            # The same notes without the cache: the request follows the new modification time.
            self.fresh_dirs("off")
            self.bodies.clear()
            self.analyze("job-off", env={"KS_RELATION_JUDGE_CACHE": "off"})
            self.assertNotEqual(sorted(self.bodies), first)
            later = datetime.fromtimestamp(FIXED_MTIME + 86_400, tz=timezone.utc).isoformat()
            self.assertTrue(any(f"- 入库时间：{later}".encode("utf-8") in body for body in self.bodies))
        with sqlite3.connect(self.tmp / "live" / "judge_cache.sqlite3") as connection:
            seen = dict(connection.execute("SELECT path, first_add_time FROM first_seen"))
        self.assertIn(NEW, seen)
        self.assertIn(OLD_MERGE, seen)
        self.assertEqual(set(seen.values()), {stamp})


class _Killed(BaseException):
    """Stands in for the backend process being killed: not an `Exception`, so nothing in the analysis turns it into
    `AnalyzeFailed`; whatever was already written to the ledger and the judgment cache stays."""


class ResumeAnalysisTests(_CacheBase):
    """E4b1 第 1 节：接着做的任务（`analyze_note(resume=True)`）往原来的运行目录里追加，判过的靠缓存命中。"""

    def killed_entering(self, phase: str, job_id: str = "job-1", **kwargs) -> list[UsageRecord]:
        """Analyse until `phase` starts, then die there. Returns the chat rows that job had written by then."""

        def on_phase(name: str) -> None:
            if name == phase:
                raise _Killed(name)

        with self.assertRaises(_Killed):
            self.analyze(job_id, on_phase=on_phase, **kwargs)
        return self.chat_rows(job_id)

    def test_resumed_job_appends_to_its_run_dir_and_cached_calls_are_not_sent_again(self) -> None:
        """【测】接着做的任务往已有的运行目录追加，账本里打断之前的行还在；打断之前已经写进缓存的调用（初判、查证），
        接着做时不再发请求（假的 urlopen 数次数），只有打断时还没做的那次互链取舍真的发出去。
        【测】没带 `resume` 的任务遇到非空的运行目录仍然被拒绝。"""
        before = self.killed_entering(analyze.PHASE_COMPILING)
        sent = self.sent_since(0)
        self.assertEqual({kind: len(requests) for kind, requests in sent.items()}, {"judge": 2, "verify": 2, "select": 0})
        self.assertEqual(len(before), 4)
        self.assertFalse(self.product_db.exists())  # died before compiling: nothing stored yet
        start = len(self.chat.requests)

        with self.assertRaises(AnalyzeRejected) as raised:
            self.analyze("job-1")
        self.assertEqual(raised.exception.reason, "job_dir_not_empty")
        self.assertEqual(len(self.chat.requests), start)

        result = self.analyze("job-1", resume=True)
        resent = self.sent_since(start)
        self.assertEqual({kind: len(requests) for kind, requests in resent.items()}, {"judge": 0, "verify": 0, "select": 1})
        rows = self.chat_rows("job-1")
        self.assertEqual([row.call_id for row in rows[: len(before)]], [row.call_id for row in before])
        after = rows[len(before):]
        hits = [row for row in after if "cache_hit" in row.flags]
        self.assertEqual(len(hits), 4)
        self.assertEqual({row.cached_from for row in hits}, {row.call_id for row in before})
        # The job's usage is before + after; the hits cost nothing.
        self.assertEqual((result.usage.chat.calls, result.chat_cache_hits), (5, 4))
        self.assertIsNotNone(result.proposal_id)
        self.assertEqual(len(list_relation_proposals(self.product())), 1)

    def test_with_the_cache_off_a_resumed_job_judges_everything_again(self) -> None:
        """缓存关着（`KS_RELATION_JUDGE_CACHE=off`）时也接着做，只是全部重判；账本照样接着追加。"""
        off = {"KS_RELATION_JUDGE_CACHE": "off"}
        before = self.killed_entering(analyze.PHASE_COMPILING, env=off)
        start = len(self.chat.requests)
        result = self.analyze("job-1", env=off, resume=True)
        resent = self.sent_since(start)
        self.assertEqual({kind: len(requests) for kind, requests in resent.items()}, {"judge": 2, "verify": 2, "select": 1})
        rows = self.chat_rows("job-1")
        self.assertEqual([row.call_id for row in rows[: len(before)]], [row.call_id for row in before])
        self.assertEqual(len(rows), len(before) + 5)
        self.assertEqual((result.usage.chat.calls, result.chat_cache_hits), (9, None))
        self.assertIsNotNone(result.proposal_id)

    def test_a_resumed_fresh_job_neither_judges_again_nor_gets_older_answers(self) -> None:
        """“重新分析”的任务（`cache_not_before` = 它的提交时刻）被打断后接着做：它自己重新判过的命中，不再发；
        更早那次分析写的旧结果不算数（互链取舍上次没做到，它的旧条目不用，真的发出去）。"""
        self.analyze("job-1")
        old_ids = {row.call_id for row in self.chat_rows("job-1")}
        cutoff = self.a_moment_after_now()
        start = len(self.chat.requests)
        before = self.killed_entering(analyze.PHASE_COMPILING, "job-2", cache_not_before=cutoff)
        self.assertEqual(
            {kind: len(requests) for kind, requests in self.sent_since(start).items()},
            {"judge": 2, "verify": 2, "select": 0},
        )
        start = len(self.chat.requests)
        result = self.analyze("job-2", cache_not_before=cutoff, resume=True)
        self.assertEqual(
            {kind: len(requests) for kind, requests in self.sent_since(start).items()},
            {"judge": 0, "verify": 0, "select": 1},
        )
        hits = [row for row in self.chat_rows("job-2") if "cache_hit" in row.flags]
        self.assertEqual({row.cached_from for row in hits}, {row.call_id for row in before})
        self.assertFalse({row.cached_from for row in hits} & old_ids)
        self.assertEqual((result.usage.chat.calls, result.chat_cache_hits), (5, 4))


def _without_birthtime(real: Callable, stat_result) -> datetime:  # noqa: ANN001
    """`first_add_time_of` as on a platform without a creation time: the modification time."""
    return real(SimpleNamespace(st_mtime=stat_result.st_mtime))


if __name__ == "__main__":
    unittest.main()
