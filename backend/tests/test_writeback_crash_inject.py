"""E4b2：假的模型服务（`eval/writeback/fake_model_server.py`）和崩溃注入脚本（`eval/writeback/crash_inject.py`）的
小库、核对函数。

不联网：假服务起在 127.0.0.1 的空闲端口，后端的客户端代码（`llm.chat`、`BJudge`、`Verifier`、`select_links`、
`embed_texts`）照常发真的 HTTP 请求给它，回复由后端自己的解析代码检查。笔记全是脚本编造的。

不靠墙上时间：假服务把“已回复”那一行写在回复发出去之后，客户端拿到回复时它可能还没写；要读完整的请求记录先
`wait_idle()`。只有 `DelayTests` 量时间，断言的是下限（服务那边 `time.sleep` 不会提前返回）。
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
import hashlib
import importlib.util
import json
import math
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from urllib import error as urllib_error
from urllib import request as urllib_request

from app.config import get_settings
from app.indexing.parser import parse_markdown_note
from app.relations.contracts import (
    CandidatePair,
    Materials,
    NoteVersion,
    PairJudgment,
    RecallChannelHit,
    RecallInfo,
    SectionRef,
    Segment,
)
from app.relations.judge_cache import JudgeCache
from app.relations.judges.base import RunContext
from app.relations.judges.single_call import PROMPT_PATHS, BJudge, build_user_message_v2, recall_reason_format
from app.relations.ledger import Ledger
from app.relations.live_inputs import eligible_sections
from app.relations.llm import THINKING_DISABLED, ChatModelConfig
from app.relations.verify import Verifier
from app.relations.verify_tools import LiveVault
from app.retrieval.embeddings import EmbeddingProviderTarget, embed_texts
from app.writeback.link_select import LinkToSelect, select_links

ROOT_DIR = Path(__file__).resolve().parents[2]


def _load_crash_inject():
    path = ROOT_DIR / "eval" / "writeback" / "crash_inject.py"
    spec = importlib.util.spec_from_file_location("e4b2_crash_inject_under_test", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


ci = _load_crash_inject()
fake = ci.fake  # 脚本加载的那一份假服务模块，测试和脚本用的是同一份

NEW = ci.NEW_NOTE
EMPTY_GUIDE = {"vault": {"until_commit": "", "commits_scanned": 0, "notes": 0}, "kinds": [], "rules": []}
UTC = timezone.utc


def _sections(text: str) -> dict[str, str]:
    """一篇笔记的二级标题 → 这一节的全文（标题行 + 正文），按脚本生成笔记的写法拆。"""
    result = {}
    for part in text.split("## ")[1:]:
        heading = part.split("\n", 1)[0]
        result[heading] = ("## " + part).rstrip("\n")
    return result


NEW_SECTIONS = _sections(ci.new_note_text())
OLD_SECTIONS = {path: _sections(text) for path, text in ci.old_notes().items()}


def _note_version(path: str, text: str, *, at: datetime) -> NoteVersion:
    return NoteVersion(
        note_key=path, path=path, title=Path(path).stem, commit="", first_add_time=at,
        folder=str(Path(path).parent), content=text, char_count=len(text),
    )


def _pair(number: int, new_heading: str, old_path: str, old_heading: str) -> CandidatePair:
    """新笔记的一节 ↔ 一篇旧笔记的一节，材料照线上分析的形状（`live-v2` 的章节对）。"""
    new_text, old_text = NEW_SECTIONS[new_heading], OLD_SECTIONS[old_path][old_heading]
    return CandidatePair(
        pair_id=f"p_{number}",
        dataset_version="live-v2",
        source="live",
        split="live",
        snapshot_commit="",
        new_note=_note_version(NEW, ci.new_note_text(), at=datetime(2026, 6, 10, 8, tzinfo=UTC)),
        candidate=_note_version(old_path, ci.old_notes()[old_path], at=datetime(2026, 3, 1, 8, tzinfo=UTC)),
        new_section=SectionRef(
            section_id="section_new", heading_path=new_heading, start_line=1, end_line=3, text=new_text,
            char_count=len(new_text),
        ),
        candidate_section=SectionRef(
            section_id=f"section_old_{number}", heading_path=old_heading, start_line=1, end_line=3, text=old_text,
            char_count=len(old_text),
        ),
        recall=RecallInfo(
            fused_rank=number, fused_score=0.03, channels=[RecallChannelHit(channel="vector", rank=number, score=0.5)]
        ),
        materials=Materials(
            new_note_text=new_text,
            new_note_truncated=False,
            candidate_summary=f"- {old_heading}",
            new_outline="\n".join(f"- {heading}" for heading in NEW_SECTIONS),
            candidate_segments=[
                Segment(source="candidate", heading_path=old_heading, start_line=1, end_line=3, text=old_text)
            ],
        ),
    )


def _post(url: str, body: bytes) -> tuple[int, bytes]:
    request = urllib_request.Request(url, data=body, headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib_request.urlopen(request, timeout=30) as response:
            return response.status, response.read()
    except urllib_error.HTTPError as exc:
        return exc.code, exc.read()


class _ServerBase(unittest.TestCase):
    delay_ms = 0
    truncate_select_with_thinking = False

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.log = self.tmp / "server.jsonl"
        self.server = fake.FakeModelServer(
            self.log, delay_ms=self.delay_ms, truncate_select_with_thinking=self.truncate_select_with_thinking
        ).start()
        self.addCleanup(self.server.stop)
        self.config = ChatModelConfig(provider="fake", base_url=self.server.base_url, api_key="k", model="fake-chat")
        self.ledger = Ledger(self.tmp / "ledger.jsonl")

    def ctx(self, *, thinking: str | None = None) -> RunContext:
        return RunContext(
            run_id="run-t", ledger=self.ledger, chat_config=replace(self.config, thinking=thinking), out_dir=self.tmp
        )

    def events(self) -> list[dict]:
        """完整的请求记录：先等每个请求的“已回复”那一行写完（它写在回复发出去之后）。"""
        self.assertTrue(self.server.wait_idle(timeout=30))
        return fake.read_log(self.log)

    def received(self) -> list[dict]:
        return fake.received(self.events())


class ChatRepliesTests(_ServerBase):
    """三种提示词的回复都能被后端自己的代码读、而且按设计的关系作答。"""

    def test_judge_replies_cover_every_candidate_with_verified_evidence(self) -> None:
        """【测】初判：每个候选一条判断、证据逐字核对得上；大段重合判合并，半数句子相同判互链，不相干判不动。"""
        judge = BJudge(prompt_version="b_v3")
        groups = [
            [_pair(1, "堆肥配方", ci.COMPOST_NOTE, "堆肥配方"), _pair(2, "堆肥配方", "生活/咖啡烘焙.md", "烘焙曲线")],
            [_pair(3, "浇水排班", "菜园/浇水记录.md", "浇水排班"), _pair(4, "浇水排班", "菜园/浇水记录.md", "雨天处理")],
        ]
        relations = []
        for pairs in groups:
            judgments = judge.judge_note(pairs, self.ctx(thinking=THINKING_DISABLED))
            self.assertEqual(len(judgments), len(pairs))
            for judgment in judgments:
                self.assertEqual((judgment.status, judgment.flags), ("ok", []))
                self.assertEqual(len(judgment.evidence), 2)
                self.assertTrue(all(item.verified for item in judgment.evidence))
                self.assertGreaterEqual(judgment.confidence, 0.5)
            relations.extend(judgment.relation.value for judgment in judgments)
        self.assertEqual(relations, ["merge", "none", "link", "none"])
        rows = self.ledger.records()
        self.assertEqual([(row.status, row.prompt_version) for row in rows], [("ok", "b_v3")] * 2)
        received = self.received()
        self.assertEqual([event["kind"] for event in received], ["judge", "judge"])
        # 初判请求记下新章节正文的摘要：两组是两个不同的新章节。
        subjects = [event["subject"] for event in received]
        self.assertEqual([len(subject) for subject in subjects], [fake.SUBJECT_CHARS] * 2)
        self.assertNotEqual(subjects[0], subjects[1])

    def test_verify_takes_two_read_only_steps_then_finishes_with_the_initial_relation(self) -> None:
        """【测】查证：第 1 步看修改历史、第 2 步读候选章节（都在库里真的跑通），第 3 步交结果、通过结果检查。"""
        vault = self.tmp / "vault"
        ci.build_vault(vault)
        ci.write_new_note(vault)
        pair = _pair(1, "堆肥配方", ci.COMPOST_NOTE, "堆肥配方")
        initial = PairJudgment(
            run_id="run-t", system="B", pair_id=pair.pair_id, new_note_key=NEW, relation="merge", confidence=0.9,
            status="ok", reason="初判的理由",
        )
        verifier = Verifier(
            "C", EMPTY_GUIDE, vault=LiveVault(vault, hidden_paths=[NEW]), guarded=True, upstream_prompt_version="b_v3"
        )
        outcome = verifier.check(pair, initial, self.ctx())
        self.assertTrue(outcome.delivered)
        trajectory = outcome.trajectory
        self.assertEqual((trajectory["stop_reason"], trajectory["calls"]), ("finished", 3))
        steps = trajectory["steps"]
        self.assertEqual([step["action"] for step in steps], ["section_history", "read_section", "finish"])
        self.assertEqual([step["status"] for step in steps], ["ok", "ok", "finished"])
        history = json.loads(steps[0]["observation"])
        self.assertEqual(history["edits_before_snapshot"], 1)  # 第一次提交时的配方是更早的一版
        self.assertNotIn("error", json.loads(steps[1]["observation"]))
        self.assertEqual(outcome.judgment.relation.value, "merge")
        self.assertEqual(outcome.judgment.flags, [])
        self.assertTrue(all(item.verified for item in outcome.judgment.evidence))
        self.assertEqual([row.prompt_version for row in self.ledger.records()], ["verify_v1"] * 3)
        self.assertEqual([event["kind"] for event in self.received()], ["verify"] * 3)

    def test_link_select_keeps_the_close_link_and_drops_the_loose_one_in_both_prompt_versions(self) -> None:
        """【测】互链取舍：v1（带思考）和 v2（不带思考）两版的回复都合格；重合多的留、缺口在新章节，重合少的不留。"""
        links = _two_links()
        for thinking in (None, THINKING_DISABLED):
            with self.subTest(thinking=thinking):
                selection = select_links(
                    links, chat_config=self.config, ledger=self.ledger, run_id="run-t", new_note_key=NEW,
                    out_dir=self.tmp, thinking=thinking,
                )
                self.assertEqual(selection.status, "ok")
                self.assertEqual([verdict.keep for verdict in selection.verdicts], [True, False])
                self.assertEqual(selection.verdicts[0].gap_side, "new")
                self.assertTrue(selection.verdicts[0].sentence)
        self.assertEqual([row.prompt_version for row in self.ledger.records()], ["link_select_v1", "link_select_v2"])
        self.assertEqual([event["kind"] for event in self.received()], ["link_select"] * 2)

    def test_unknown_system_prompt_gets_a_400_and_is_still_logged(self) -> None:
        body = json.dumps({"model": "m", "messages": [{"role": "system", "content": "# 别的提示词"}]}).encode("utf-8")
        status, _reply = _post(self.server.base_url + "/chat/completions", body)
        self.assertEqual(status, 400)
        events = self.events()
        self.assertEqual([(event["event"], event.get("kind"), event.get("status")) for event in events],
                         [("received", "unknown", None), ("replied", None, 400)])
        self.assertNotIn("subject", events[0])


def _two_links() -> list[LinkToSelect]:
    """浇水排班（重合多、取舍留下）和工具借用（重合少、不留）两条互链。"""
    return [
        LinkToSelect(
            new_note_path=NEW, new_heading_path="浇水排班", new_text=NEW_SECTIONS["浇水排班"],
            old_note_path="菜园/浇水记录.md", old_heading_path="浇水排班",
            old_text=OLD_SECTIONS["菜园/浇水记录.md"]["浇水排班"],
        ),
        LinkToSelect(
            new_note_path=NEW, new_heading_path="工具借用", new_text=NEW_SECTIONS["工具借用"],
            old_note_path="菜园/工具清单.md", old_heading_path="借用规则",
            old_text=OLD_SECTIONS["菜园/工具清单.md"]["借用规则"],
        ),
    ]


class TruncatedSelectTests(_ServerBase):
    """开关 `truncate_select_with_thinking`：带思考的取舍写不完，线上（E3d）存下它、关掉思考换 v2 再问。"""

    truncate_select_with_thinking = True

    def select(self, cache: JudgeCache | None = None, thinking: str | None = None):
        return select_links(
            _two_links(), chat_config=self.config, ledger=self.ledger, run_id="run-t", new_note_key=NEW,
            out_dir=self.tmp, thinking=thinking, cache=cache,
        )

    def test_thinking_select_is_cut_off_then_asked_without_thinking_and_both_replies_are_cached(self) -> None:
        """【测】第一次（v1，带思考）回写不完的空回复，`llm.chat` 认出 truncated；第二次（v2）合格；两条都进了缓存，
        同样的取舍再做一次，假服务一个请求都没收到。"""
        cache = JudgeCache(self.tmp / "judge_cache.sqlite3")
        self.addCleanup(cache.close)
        selection = self.select(cache)
        self.assertEqual(selection.status, "ok")
        self.assertEqual([verdict.keep for verdict in selection.verdicts], [True, False])
        rows = self.ledger.records()
        self.assertEqual(
            [(row.prompt_version, row.status, row.flags) for row in rows],
            [("link_select_v1", "ok", ["truncated"]), ("link_select_v2", "ok", [])],
        )
        self.assertEqual((rows[0].output_tokens, rows[0].reasoning_tokens), (self.config.max_tokens,) * 2)
        self.assertEqual([event["kind"] for event in self.received()], ["link_select"] * 2)

        again = self.select(cache)
        self.assertEqual(again.verdicts, selection.verdicts)
        self.assertEqual(len(self.received()), 2)
        self.assertEqual([row.flags for row in self.ledger.records()[2:]], [["truncated", "cache_hit"], ["cache_hit"]])

    def test_select_without_thinking_is_answered_normally(self) -> None:
        selection = self.select(thinking=THINKING_DISABLED)
        self.assertEqual([verdict.keep for verdict in selection.verdicts], [True, False])
        self.assertEqual([row.prompt_version for row in self.ledger.records()], ["link_select_v2"])
        self.assertEqual(len(self.received()), 1)


class OnReceivedTests(_ServerBase):
    def test_on_received_sees_each_request_before_the_reply_and_wait_idle_settles(self) -> None:
        seen: list[dict] = []
        self.server.on_received = seen.append
        body = json.dumps({"model": "fake-embed", "input": ["一段编造的文字"]}, ensure_ascii=False).encode("utf-8")
        status, _reply = _post(self.server.base_url + "/embeddings", body)
        self.assertEqual(status, 200)
        self.assertTrue(self.server.wait_idle(timeout=30, settle=0.05))
        self.assertEqual(
            [(event["seq"], event["event"], event["endpoint"]) for event in seen], [(1, "received", "embeddings")]
        )
        self.assertEqual(self.server.last_seq, 1)
        self.assertEqual([event["event"] for event in fake.read_log(self.log)], ["received", "replied"])


class EmbeddingTests(_ServerBase):
    def test_vectors_are_unit_length_fixed_size_and_follow_shared_text(self) -> None:
        """【测】向量：每段一个固定维数的单位向量；同样的文字同样的向量；内容重合多的余弦相似度更高。"""
        texts = [
            NEW_SECTIONS["浇水排班"],
            OLD_SECTIONS["菜园/浇水记录.md"]["浇水排班"],
            OLD_SECTIONS["生活/咖啡烘焙.md"]["烘焙曲线"],
            NEW_SECTIONS["浇水排班"],
        ]
        target = EmbeddingProviderTarget(
            provider_key="relation_embed", provider_name="fake", base_url=self.server.base_url, model_name="fake-embed"
        )
        result = embed_texts(texts, settings=get_settings(), provider_targets=[target])
        self.assertFalse(result.disabled)
        vectors = result.embeddings
        self.assertEqual([len(vector) for vector in vectors], [fake.EMBED_DIM] * 4)
        for vector in vectors:
            self.assertAlmostEqual(math.sqrt(sum(value * value for value in vector)), 1.0, places=4)
        self.assertEqual(vectors[0], vectors[3])

        def cosine(a: list[float], b: list[float]) -> float:
            return sum(x * y for x, y in zip(a, b))

        self.assertGreater(cosine(vectors[0], vectors[1]), cosine(vectors[0], vectors[2]) + 0.2)
        self.assertEqual([event["kind"] for event in self.received()], ["embedding"])


class DeterminismAndLogTests(_ServerBase):
    def test_same_request_gets_the_same_reply_and_every_request_is_logged(self) -> None:
        """【测】同样的请求体两次得到逐字节相同的回复；记录里每个请求一行 received、一行 replied，哈希和键写对了。"""
        pairs = [_pair(1, "浇水排班", "菜园/浇水记录.md", "浇水排班")]
        system = PROMPT_PATHS["b_v3"].read_text(encoding="utf-8")
        chat_body = json.dumps(
            {
                "model": "fake-chat",
                "temperature": 0.0,
                "max_tokens": 8000,
                "messages": [
                    {"role": "system", "content": system},
                    {"role": "user", "content": build_user_message_v2(pairs, recall_reason_format("b_v3"))},
                ],
                "response_format": {"type": "json_object"},
                "thinking": {"type": "disabled"},
            },
            ensure_ascii=False,
        ).encode("utf-8")
        embed_body = json.dumps({"model": "fake-embed", "input": ["一段编造的文字", "另一段"]}, ensure_ascii=False).encode()
        chat_url = self.server.base_url + "/chat/completions"
        embed_url = self.server.base_url + "/embeddings"
        replies = [_post(chat_url, chat_body), _post(embed_url, embed_body), _post(chat_url, chat_body), _post(embed_url, embed_body)]
        self.assertEqual([status for status, _ in replies], [200] * 4)
        self.assertEqual(replies[0][1], replies[2][1])
        self.assertEqual(replies[1][1], replies[3][1])
        content = json.loads(json.loads(replies[0][1])["choices"][0]["message"]["content"])
        self.assertEqual([entry["relation"] for entry in content["judgments"]], ["link"])

        events = self.events()
        self.assertEqual(len(events), 8)
        received = fake.received(events)
        self.assertEqual([event["seq"] for event in received], [1, 2, 3, 4])
        self.assertEqual([event["endpoint"] for event in received], ["chat", "embeddings", "chat", "embeddings"])
        self.assertEqual([event["kind"] for event in received], ["judge", "embedding", "judge", "embedding"])
        for event, (url, body) in zip(received, [(chat_url, chat_body), (embed_url, embed_body)] * 2):
            self.assertEqual(event["sha256"], hashlib.sha256(body).hexdigest())
            self.assertEqual(event["key"], hashlib.sha256(url.encode("utf-8") + b"\n" + body).hexdigest())
            self.assertIsInstance(event["t"], float)
        for seq in (1, 2, 3, 4):
            order = [event["event"] for event in events if event["seq"] == seq]
            self.assertEqual(order, ["received", "replied"])
        self.assertEqual({event["status"] for event in events if event["event"] == "replied"}, {200})


class DelayTests(_ServerBase):
    delay_ms = 200

    def test_fixed_delay_holds_chat_requests(self) -> None:
        body = json.dumps({"model": "m", "messages": [{"role": "system", "content": "# 互链取舍"}, {"role": "user", "content": ""}]},
                          ensure_ascii=False).encode("utf-8")
        started = time.monotonic()
        status, reply = _post(self.server.base_url + "/chat/completions", body)
        self.assertGreaterEqual(time.monotonic() - started, 0.2)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(json.loads(reply)["choices"][0]["message"]["content"]), {"decisions": []})


class VaultDesignTests(unittest.TestCase):
    """编造的小库：形状、确定性，以及按假服务的规则每一节会被判成什么。"""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)

    @staticmethod
    def git(vault: Path, *args: str) -> str:
        return subprocess.run(["git", "-C", str(vault), *args], capture_output=True, text=True, check=True).stdout

    def test_vault_is_a_deterministic_git_repo_with_fixed_times(self) -> None:
        heads = []
        for name in ("a", "b"):
            vault = self.tmp / name
            ci.build_vault(vault)
            ci.write_new_note(vault)
            heads.append(self.git(vault, "rev-parse", "HEAD").strip())
            self.assertEqual(self.git(vault, "rev-list", "--count", "HEAD").strip(), "2")
            self.assertEqual(self.git(vault, "ls-files", "--", NEW).strip(), "")  # 新笔记没进 git
            notes = sorted(path.relative_to(vault).as_posix() for path in vault.rglob("*.md") if ".git" not in path.parts)
            self.assertEqual(len(notes), 14)
            for path in notes:
                expected = ci.NEW_NOTE_MTIME if path == NEW else ci.OLD_NOTE_MTIME
                self.assertEqual((vault / path).stat().st_mtime, expected)
        self.assertEqual(heads[0], heads[1])  # 身份和日期固定：两次生成的提交号相同

    def test_new_note_sections_are_designed_for_merge_links_and_unrelated(self) -> None:
        """新笔记 6 个合格章节（解析器没有把相邻的短节并在一起）；按假服务的门槛：合并 1 节，互链 3 节（取舍留 2、
        不留 1），其余 2 节和库里哪一节都不相干。"""
        vault = self.tmp / "vault"
        ci.build_vault(vault)
        ci.write_new_note(vault)
        sections = eligible_sections(parse_markdown_note(vault / NEW).sections_v2)
        self.assertEqual([section.heading_path for section in sections],
                         ["堆肥配方", "浇水排班", "番茄病害", "工具借用", "周末活动", "预算说明"])
        old_texts = [
            section.text
            for path in ci.old_notes()
            for section in parse_markdown_note(vault / path).sections_v2
        ]
        self.assertEqual(len(old_texts), 17)  # 4 篇菜园笔记各 2 节、9 篇不相干的各 1 节：没有被并掉的节
        outcome = []
        for section in sections:
            best = max(fake.similarity(section.text, text) for text in old_texts)
            relation = fake.judge_relation(best)
            outcome.append(relation if relation != "link" else ("link-keep" if best >= fake.KEEP_MIN else "link-drop"))
        self.assertEqual(outcome, ["merge", "link-keep", "link-keep", "link-drop", "none", "none"])

    def test_changed_note_differs_only_in_one_section_which_stays_a_kept_link(self) -> None:
        """`reuse` 改过的新笔记：标题都不变，只有第 `CHANGED_SECTION` 节的正文变了，它按假服务的门槛仍然判互链、
        取舍时留下（所以只引出取舍、不引出查证）。"""
        before, after = _sections(ci.new_note_text()), _sections(ci.new_note_text(changed=True))
        self.assertEqual(list(before), list(after))
        changed = [heading for heading in before if before[heading] != after[heading]]
        self.assertEqual(changed, [list(before)[ci.CHANGED_SECTION - 1]])
        old_texts = [text for sections in OLD_SECTIONS.values() for text in sections.values()]
        best = max(fake.similarity(after[changed[0]], text) for text in old_texts)
        self.assertEqual(fake.judge_relation(best), "link")
        self.assertGreaterEqual(best, fake.KEEP_MIN)


BODIES = [f"body{index}" for index in range(1, 6)]
PROPOSAL = {"items": ["同一份提案"]}


def _events(bodies: list[str], start: int = 1) -> list[dict]:
    return [
        {"seq": start + offset, "sha256": body, "key": "key-" + body, "kind": "judge"}
        for offset, body in enumerate(bodies)
    ]


def _observation(
    a_bodies: list[str],
    b_bodies: list[str],
    *,
    b_sent: int,
    point: str = ci.POINT_BEFORE_SEND,
    call: int = 3,
    status: str = "done",
    resumes: int | None = 1,
    proposal: dict | None = PROPOSAL,
    a_returncode: int = ci.KILL_EXIT_CODE,
    cached: frozenset[str] | None = None,
) -> object:
    return ci.RoundObservation(
        a_returncode=a_returncode,
        a_report={"killed": point, "call": call, "sha256": BODIES[call - 1], "run_id": "job_a"},
        b_returncode=0 if status == "done" else 1,
        b_report={"job_id": "job_a"},
        job_ids=["job_a"],
        job_id="job_a",
        job_status=status,
        job_error_code=None if status == "done" else "interrupted",
        job_resumes=resumes,
        a_chat=_events(a_bodies),
        b_chat=_events(b_bodies, start=len(a_bodies) + 1),
        b_sent_chat=b_sent,
        proposal=proposal,
        cache_keys_at_kill=cached,
    )


class RoundCheckTests(unittest.TestCase):
    """注入一轮的核对（纯函数）：期望值从基线推；两个故意弄坏的变体分别被第 3 条、第 1 条抓到。"""

    def check(self, obs: object, point: str, call: int = 3) -> dict:
        return ci.check_sequential_round(
            obs, baseline_bodies=BODIES, baseline_proposal=PROPOSAL, point=point, call=call
        )

    def test_expected_counts_follow_the_point(self) -> None:
        self.assertEqual(ci.stored_before_kill(ci.POINT_BEFORE_SEND, 3), 2)
        self.assertEqual(ci.stored_before_kill(ci.POINT_AFTER_REPLY, 3), 2)
        self.assertEqual(ci.stored_before_kill(ci.POINT_AFTER_STORE, 3), 3)
        self.assertEqual(ci.expected_round_counts(BODIES, ci.POINT_AFTER_REPLY, 3)["body3"], 2)
        self.assertEqual(ci.expected_round_counts(BODIES, ci.POINT_AFTER_STORE, 3)["body3"], 1)

    def test_correct_recovery_passes_at_each_point(self) -> None:
        rounds = {
            ci.POINT_BEFORE_SEND: _observation(BODIES[:2], BODIES[2:], b_sent=3, point=ci.POINT_BEFORE_SEND),
            ci.POINT_AFTER_REPLY: _observation(BODIES[:3], BODIES[2:], b_sent=3, point=ci.POINT_AFTER_REPLY),
            ci.POINT_AFTER_STORE: _observation(BODIES[:3], BODIES[3:], b_sent=2, point=ci.POINT_AFTER_STORE),
        }
        for point, obs in rounds.items():
            with self.subTest(point=point):
                self.assertEqual(self.check(obs, point), {})

    def test_a_cache_that_stores_nothing_is_caught_by_the_request_counts(self) -> None:
        """变体①：存下之后被杀，但缓存里其实什么都没有 → B 全部重发 → 第 3 条（还有第 4 条）报违反。"""
        obs = _observation(BODIES[:3], BODIES, b_sent=5, point=ci.POINT_AFTER_STORE)
        violations = self.check(obs, ci.POINT_AFTER_STORE)
        self.assertIn(ci.CHECK_REQUESTS, violations)
        self.assertIn(ci.CHECK_LEDGER, violations)

    def test_marking_the_job_interrupted_is_caught_by_the_job_check(self) -> None:
        """变体②：启动时标成中断 → 任务失败、没有 resumes、没有提案 → 第 1 条报违反。"""
        obs = _observation(BODIES[:2], [], b_sent=0, status="failed", resumes=None, proposal=None)
        violations = self.check(obs, ci.POINT_BEFORE_SEND)
        self.assertIn(ci.CHECK_JOB, violations)
        self.assertIn(ci.CHECK_PROPOSAL, violations)

    def test_a_round_whose_kill_point_was_not_reached_is_a_violation(self) -> None:
        obs = _observation(BODIES, [], b_sent=0, a_returncode=0)
        self.assertIn(ci.CHECK_KILL, self.check(obs, ci.POINT_BEFORE_SEND))

    def test_concurrent_round_allows_resending_only_what_was_in_flight(self) -> None:
        """【测】并发的一轮：A 发了 1–3、被杀时缓存里只有 1 → 在途的是 2、3；B 重发 2、3 可以，重发 1 不行。"""
        kwargs = {"baseline_bodies": BODIES, "baseline_proposal": PROPOSAL}
        killed = {"a_returncode": -signal.SIGKILL, "cached": frozenset({"key-body1"})}
        resent_in_flight = _observation(BODIES[:3], BODIES[1:], b_sent=4, **killed)
        violations, stats = ci.check_concurrent_round(resent_in_flight, **kwargs)
        self.assertEqual(violations, {})
        self.assertEqual((stats.in_flight, stats.resent, stats.received_twice), (2, 2, 2))
        resent_cached = _observation(BODIES[:3], BODIES, b_sent=5, **killed)
        violations, _stats = ci.check_concurrent_round(resent_cached, **kwargs)
        self.assertIn(ci.CHECK_REQUESTS, violations)


if __name__ == "__main__":
    unittest.main()
