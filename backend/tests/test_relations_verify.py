"""Tests for T23: verification after B+ (system C) and its control C0
(backend/app/relations/verify.py, eval/relations/run_verify.py,
eval/relations/replay_case.py). All fixtures are invented.

The model is faked at the HTTP layer (mocked ``urlopen`` answering from a
script), so the real ``chat()``, agent loop and ledger code run. C's actions
run on a throwaway git repository built here.
"""
from __future__ import annotations

from contextlib import redirect_stdout
from datetime import datetime, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock
from urllib import error as urllib_error

from app.relations.agent_loop import AgentResult
from app.relations.contracts import (
    CandidatePair,
    Evidence,
    PairJudgment,
    RecallChannelHit,
    RecallInfo,
    Relation,
    RunManifest,
    SectionRef,
    UsageRecord,
)
from app.relations.guide.schema import render_guide
from app.relations.jsonl import read_jsonl
from app.relations.judges.base import RunContext
from app.relations.ledger import Ledger
from app.relations.manifest import sha256_file
from app.relations.scoring import _scope_ledger
from app.relations.verify import (
    INCOMPLETE_FLAG,
    NOTE_CHARS,
    PROMPT_PATHS,
    RETREAT_UNSUPPORTED_FLAG,
    UNVERIFIED_FLAG,
    Verifier,
    c0_user_message,
    c_task_message,
    history_points_earlier,
    parse_verdict,
    retreat_has_grounds,
    should_escalate,
    system_prompt,
    verify_run,
)
from app.relations.verify_tools import LiveVault
from tests.test_relations_bplus import _guide
from tests.test_relations_judges import _chat_config, _chat_response_payload, _note, _pair_v2, _Response

EVAL_DIR = Path(__file__).resolve().parents[2] / "eval" / "relations"
PROMPT_DIR = Path(__file__).resolve().parents[1] / "app" / "relations" / "judges" / "prompts"
OLD_V1 = "# 指标\n\n## 学习率\n学习率设为 0.1。批大小是 32。训练跑了十轮。\n"
OLD_V2 = "# 指标\n\n## 学习率\n学习率设为 0.01。批大小是 64。训练跑了二十轮。\n"
NEW_SECTION_TEXT = "## 学习率\n学习率设为 0.1。批大小是 32。训练跑了十轮。"
UPSTREAM_RUN = "Bplus-20260101-000000-abc1234"


def _git(repo: Path, *args: str) -> str:
    env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com", GIT_COMMITTER_NAME="t",
               GIT_COMMITTER_EMAIL="t@example.com", GIT_AUTHOR_DATE="2026-01-01T00:00:00+00:00",
               GIT_COMMITTER_DATE="2026-01-01T00:00:00+00:00")
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True,
                          env=env).stdout.strip()


def _make_repo(root: Path) -> tuple[Path, str]:
    repo = root / "vault"
    (repo / "notes").mkdir(parents=True)
    _git(repo, "init", "-q")
    for number, text in enumerate((OLD_V1, OLD_V2), start=1):
        (repo / "notes" / "指标.md").write_text(text, encoding="utf-8")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", f"v{number}")
    return repo, _git(repo, "rev-parse", "HEAD")


def _pair(pair_id: str, snapshot: str, *, note: str = "n1", section: str = "s1", rank: int = 1,
          new_content: str = "# 新笔记\n\n" + NEW_SECTION_TEXT, cand_content: str = OLD_V2) -> CandidatePair:
    new = _note(note, title="新笔记", path=f"inbox/{note}.md", content=new_content)
    candidate = _note("c-" + pair_id, title="指标", path="notes/指标.md", content=cand_content)
    pair = _pair_v2(pair_id=pair_id, new_note=new, candidate=candidate, new_heading="新笔记 > 学习率",
                    cand_heading="指标 > 学习率", new_section_id=section, fused_rank=rank,
                    new_text="学习率设为 0.1。批大小是 32。训练跑了十轮。", cand_text="学习率设为 0.01。批大小是 64。训练跑了二十轮。")
    return pair.model_copy(update={
        "snapshot_commit": snapshot,
        "new_section": SectionRef(section_id=section, heading_path="新笔记 > 学习率", start_line=3, end_line=4,
                                  text=NEW_SECTION_TEXT, char_count=len(NEW_SECTION_TEXT)),
    })


def _bplus(pair: CandidatePair, relation: str, confidence: float | None = 0.8, **update) -> PairJudgment:
    judgment = PairJudgment(
        run_id=UPSTREAM_RUN, system="Bplus", pair_id=pair.pair_id, new_note_key=pair.new_note.note_key,
        relation=Relation(relation), confidence=confidence, call_ids=[f"call-{pair.new_note.note_key}"],
        status="ok", flags=["evidence_unverified"], reason="初判的理由", rule_refs=["R2"],
    )
    return judgment.model_copy(update=update)


def _reply(action: str, args: dict) -> str:
    return json.dumps({"thought": "想一下", "action": action, "args": args}, ensure_ascii=False)


def _verdict(relation: str = "none", **extra) -> dict:
    verdict = {"relation": relation, "confidence": 0.9, "changed": True, "evidence": [], "reason": "旧副本"}
    verdict.update(extra)
    return verdict


class _Script:
    """``urlopen`` stand-in answering each request with the next scripted reply."""

    def __init__(self, replies: list[object]) -> None:
        self.replies = list(replies)
        self.requests: list[dict] = []

    def __call__(self, request, timeout=None):  # noqa: ANN001 - urlopen's signature
        self.requests.append(json.loads(request.data.decode("utf-8")))
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return _Response(_chat_response_payload(content=reply))


def _ctx(tmp: str, run_id: str = "C-test") -> RunContext:
    return RunContext(run_id=run_id, ledger=Ledger(Path(tmp) / "ledger.jsonl"), chat_config=_chat_config(),
                      out_dir=Path(tmp))


class _RepoCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        cls.repo, cls.head = _make_repo(Path(cls.tmp.name))

    @classmethod
    def tearDownClass(cls) -> None:
        cls.tmp.cleanup()

    def run_c(self, pairs, upstream, replies, **verifier_args):
        script = _Script(replies)
        with tempfile.TemporaryDirectory() as tmp:
            ctx = _ctx(tmp)
            verifier = Verifier(verifier_args.pop("system", "C"), _guide(), repo=self.repo, **verifier_args)
            with mock.patch("app.relations.llm.urllib_request.urlopen", side_effect=script):
                result = verify_run(pairs, {j.pair_id: j for j in upstream}, verifier, ctx)
            records = ctx.ledger.records()
        return result, script, records


# ---------------------------------------------------------------------------
# 【测】which pairs are escalated
# ---------------------------------------------------------------------------


class EscalationTests(unittest.TestCase):
    def test_merge_or_supersede_or_confidence_below_the_threshold(self) -> None:
        pair = _pair("p", "x")
        cases = [
            (_bplus(pair, "merge", 0.95), True),
            (_bplus(pair, "supersede", 0.99), True),
            (_bplus(pair, "link", 0.49), True),
            (_bplus(pair, "none", 0.1), True),
            (_bplus(pair, "link", 0.5), False),
            (_bplus(pair, "none", 0.9), False),
            (_bplus(pair, "link", None), False),
        ]
        for judgment, expected in cases:
            self.assertEqual(should_escalate(judgment), expected, (judgment.relation, judgment.confidence))
        self.assertTrue(should_escalate(_bplus(pair, "link", 0.6), min_confidence=0.7))

    def test_failed_missing_and_absent_judgments_are_not_escalated(self) -> None:
        pair = _pair("p", "x")
        self.assertFalse(should_escalate(_bplus(pair, "none", None, status="failed", flags=["unparseable_response"])))
        self.assertFalse(should_escalate(_bplus(pair, "none", None, flags=["missing_in_output"])))
        self.assertFalse(should_escalate(None))


class VerdictTests(unittest.TestCase):
    def test_accepts_the_finish_format(self) -> None:
        verdict = parse_verdict({"relation": "link", "confidence": 1, "changed": False,
                                 "evidence": [{"source": "a.md", "quote": "原文"}], "reason": " 一句话 "})
        self.assertEqual(verdict["confidence"], 1.0)
        self.assertEqual(verdict["reason"], "一句话")
        self.assertIsNone(parse_verdict(_verdict(changed=None))["changed"])

    def test_rejects_what_is_not(self) -> None:
        for bad in (
            [], _verdict(relation="duplicate"), _verdict(confidence=1.5), _verdict(confidence=True),
            _verdict(changed="yes"), _verdict(evidence="原文"), _verdict(evidence=[{"quote": "x"}]),
            _verdict(reason=""), {k: v for k, v in _verdict().items() if k != "reason"},
        ):
            with self.assertRaises(ValueError):
                parse_verdict(bad)


class PromptTests(unittest.TestCase):
    def test_both_prompts_copy_b_v2s_relations_and_three_questions_verbatim(self) -> None:
        b_v2 = (PROMPT_DIR / "b_v2.md").read_text(encoding="utf-8")
        block = b_v2[b_v2.index("## 四种关系"):b_v2.index("## 几条边界规则")].strip()
        for system in ("C", "C0"):
            self.assertIn(block, PROMPT_PATHS[system].read_text(encoding="utf-8"), system)

    def test_system_prompt_carries_the_guide_rendered_as_for_bplus(self) -> None:
        for system in ("C", "C0"):
            self.assertTrue(system_prompt(system, _guide()).endswith("\n\n" + render_guide(_guide())))
        self.assertIn("section_history", system_prompt("C", _guide()))
        self.assertNotIn("section_history", system_prompt("C0", _guide()))


# ---------------------------------------------------------------------------
# 【测】C: delivered / not delivered, evidence, single L3, trajectory
# ---------------------------------------------------------------------------


class CFlowTests(_RepoCase):
    def test_a_finish_result_becomes_the_judgment(self) -> None:
        pair = _pair("p1", self.head)
        bogus = {"source": "notes/指标.md", "quote": "库里没有这句话"}
        from_material = {"source": "inbox/n1.md", "quote": "批大小是 32"}
        from_action = {"source": "section_history", "quote": "新章节的句子有多大比例原样出现在这一版里"}
        result, script, records = self.run_c([pair], [_bplus(pair, "supersede")], [
            _reply("section_history", {"path": "notes/指标.md", "heading_path": "指标 > 学习率"}),
            _reply("finish", _verdict(evidence=[from_material, from_action, bogus])),
        ])
        [judgment] = result.judgments
        self.assertEqual((judgment.system, judgment.run_id, judgment.relation, judgment.confidence),
                         ("C", "C-test", Relation.NONE, 0.9))
        self.assertTrue(judgment.escalated)
        self.assertEqual(judgment.rule_refs, ["R2"])  # B+'s
        self.assertEqual(judgment.reason, "旧副本")
        self.assertEqual(judgment.flags, [UNVERIFIED_FLAG])  # B+'s own flags are not carried into a new verdict
        self.assertEqual([e.verified for e in judgment.evidence], [True, True, False])
        self.assertEqual(judgment.evidence[0].location, "材料:新章节正文")
        self.assertTrue(judgment.evidence[1].location.startswith("动作:section_history"))
        self.assertEqual(judgment.call_ids, ["call-n1", *[r.call_id for r in records]])
        self.assertEqual({(r.system, r.prompt_version, r.new_note_key) for r in records}, {("C", "verify_v1", "n1")})
        # The action really ran on the snapshot: the old section's first version holds all of the new section.
        observation = script.requests[1]["messages"][-1]["content"]
        self.assertIn('"new_section_overlap": 1.0', observation)
        [trajectory] = result.trajectories
        seen = observation.split("\n", 1)[1]  # after "动作「section_history」的结果："
        self.assertGreater(len(seen), 200)
        self.assertEqual(trajectory["steps"][0]["observation"], " ".join(seen.split()))
        self.assertEqual(trajectory["stop_reason"], "finished")
        self.assertEqual([s["action"] for s in trajectory["steps"]], ["section_history", "finish"])
        self.assertEqual(trajectory["final"]["relation"], "none")
        self.assertTrue(trajectory["final"]["changed"])
        self.assertEqual((trajectory["calls"], trajectory["initial"]["relation"]), (2, "supersede"))
        self.assertEqual((result.counts["delivered"], result.counts["changed"], result.counts["evidence_unverified"]),
                         (1, 1, 1))

    def test_the_agent_sees_bplus_material_judgment_and_guide(self) -> None:
        pair = _pair("p1", self.head)
        _, script, _ = self.run_c([pair], [_bplus(pair, "supersede")], [_reply("finish", _verdict("supersede"))])
        system, task = (m["content"] for m in script.requests[0]["messages"])
        self.assertTrue(system.startswith((PROMPT_DIR / "verify_v1.md").read_text(encoding="utf-8").rstrip("\n")))
        self.assertIn(render_guide(_guide()), system)
        for expected in ("学习率设为 0.1。批大小是 32。训练跑了十轮。", "学习率设为 0.01。批大小是 64。", "notes/指标.md",
                         "- 关系：supersede", "- 把握：0.8", "初判的理由", "R2", "最多可以走 6 步"):
            self.assertIn(expected, task)
        self.assertNotIn(NEW_SECTION_TEXT.split("\n")[0] + "\n", task)  # the full new section is not shown, only materials

    def test_budget_used_up_turns_merge_or_supersede_into_link(self) -> None:
        l3, low = _pair("p1", self.head), _pair("p2", self.head, note="n2", section="s2")
        action = _reply("search", {"text": "学习率"})
        result, _, records = self.run_c([l3, low], [_bplus(l3, "supersede"), _bplus(low, "none", 0.3)],
                                        [action, action, action, action], max_steps=2)
        first, second = result.judgments
        self.assertEqual((first.relation, first.escalated), (Relation.LINK, True))
        self.assertEqual(first.flags, ["evidence_unverified", INCOMPLETE_FLAG])
        self.assertEqual(first.reason, "初判的理由")
        self.assertEqual((second.relation, second.confidence), (Relation.NONE, 0.3))  # not L3: B+ kept
        self.assertIn(INCOMPLETE_FLAG, second.flags)
        self.assertEqual([t["stop_reason"] for t in result.trajectories], ["budget", "budget"])
        self.assertEqual(len(first.call_ids), 3)  # B+'s + two steps
        self.assertEqual((result.counts["incomplete"], result.counts["incomplete_l3_to_link"]), (2, 1))
        self.assertEqual(result.counts["delivered"], 0)
        self.assertEqual(len(records), 4)

    def test_model_service_failure_and_a_result_rejected_twice_count_as_no_result(self) -> None:
        pair = _pair("p1", self.head)
        down = urllib_error.HTTPError("https://x", 500, "server error", hdrs=None, fp=None)
        result, _, _ = self.run_c([pair], [_bplus(pair, "merge")], [down])
        self.assertEqual(result.trajectories[0]["stop_reason"], "error")
        self.assertEqual((result.judgments[0].relation, result.counts["incomplete"]), (Relation.LINK, 1))
        self.assertEqual(result.counts["model_unavailable"], 1)  # no result because the service failed
        bad = _reply("finish", {"relation": "maybe"})
        result, _, _ = self.run_c([pair], [_bplus(pair, "merge")], [bad, bad])
        self.assertEqual(result.trajectories[0]["stop_reason"], "invalid_result")
        self.assertEqual((result.counts["incomplete"], result.counts["model_unavailable"]), (1, 0))
        self.assertIn(INCOMPLETE_FLAG, result.judgments[0].flags)

    def test_snapshot_commit_missing_from_the_repo_is_no_result_without_a_model_call(self) -> None:
        pair = _pair("p1", "f" * 40)
        result, script, records = self.run_c([pair], [_bplus(pair, "supersede")], [])
        self.assertEqual((script.requests, records), ([], []))
        self.assertEqual(result.trajectories[0]["stop_reason"], "snapshot_missing")
        self.assertEqual(result.judgments[0].relation, Relation.LINK)
        self.assertEqual((result.counts["snapshot_missing"], result.counts["incomplete"]), (1, 1))
        self.assertEqual(result.counts["model_unavailable"], 0)


class VerifyRunTests(_RepoCase):
    def test_pairs_not_escalated_keep_bplus_under_this_run(self) -> None:
        kept, failed, absent = _pair("p1", self.head), _pair("p2", self.head, rank=2), _pair("p3", self.head, rank=3)
        upstream = [_bplus(kept, "link", 0.9), _bplus(failed, "none", None, status="failed")]
        result, script, _ = self.run_c([kept, failed, absent], upstream, [])
        self.assertEqual(script.requests, [])
        self.assertEqual(len(result.judgments), 2)  # nothing to carry for a pair B+ never judged
        for judgment, original in zip(result.judgments, upstream):
            self.assertEqual((judgment.system, judgment.run_id, judgment.escalated), ("C", "C-test", False))
            self.assertEqual(judgment.model_dump(exclude={"system", "run_id", "escalated"}),
                             original.model_dump(exclude={"system", "run_id", "escalated"}))
        self.assertEqual(result.counts["upstream_missing"], 1)
        self.assertEqual((result.counts["total_pairs"], result.counts["total_new_sections"]), (3, 1))
        self.assertEqual(result.counts["escalated_pairs"], 0)

    def test_single_merge_or_supersede_per_new_section_after_verification(self) -> None:
        a, b = _pair("pa", self.head, rank=1), _pair("pb", self.head, rank=2)
        upstream = [_bplus(a, "supersede", 0.8), _bplus(b, "link", 0.3)]
        result, _, _ = self.run_c([a, b], upstream, [
            _reply("finish", _verdict("supersede", confidence=0.6, changed=False)),
            _reply("finish", _verdict("merge", confidence=0.95)),
        ])
        by_pair = {j.pair_id: j for j in result.judgments}
        self.assertEqual(by_pair["pb"].relation, Relation.MERGE)
        self.assertEqual(by_pair["pa"].relation, Relation.LINK)
        self.assertIn("downgraded_l3", by_pair["pa"].flags)
        finals = {t["pair_id"]: t["final"] for t in result.trajectories}
        self.assertEqual(finals["pa"]["relation"], "link")  # the trajectory records the final judgment
        self.assertEqual((result.counts["escalated_pairs"], result.counts["escalated_new_sections"]), (2, 1))
        self.assertEqual((result.counts["escalated_l3"], result.counts["escalated_low_confidence"]), (1, 1))


# ---------------------------------------------------------------------------
# 【测】C0
# ---------------------------------------------------------------------------


class C0FlowTests(_RepoCase):
    def test_one_call_over_both_full_texts(self) -> None:
        pair = _pair("p1", "not-needed")  # C0 never reads the repository
        quote = {"source": "notes/指标.md", "quote": "训练跑了二十轮"}
        result, script, records = self.run_c([pair], [_bplus(pair, "supersede")],
                                             [json.dumps(_verdict("link", evidence=[quote]), ensure_ascii=False)],
                                             system="C0")
        [judgment] = result.judgments
        self.assertEqual((judgment.system, judgment.relation, judgment.escalated), ("C0", Relation.LINK, True))
        self.assertEqual((judgment.flags, judgment.evidence[0].location), ([], "候选笔记全文"))
        self.assertEqual({(r.system, r.prompt_version) for r in records}, {("C0", "c0_v1")})
        system, user = (m["content"] for m in script.requests[0]["messages"])
        self.assertTrue(system.startswith((PROMPT_DIR / "c0_v1.md").read_text(encoding="utf-8").rstrip("\n")))
        self.assertTrue(system.endswith(render_guide(_guide())))
        self.assertIn(pair.new_note.content, user)
        self.assertIn(pair.candidate.content, user)
        self.assertIn("新章节的位置：新笔记 > 学习率", user)
        self.assertIn("候选章节的位置：指标 > 学习率", user)
        self.assertIn("- 关系：supersede", user)
        self.assertEqual(result.trajectories[0]["attempts"][0]["problem"], None)

    def test_an_invalid_reply_is_retried_once_then_counts_as_no_result(self) -> None:
        pair = _pair("p1", "x")
        good = json.dumps(_verdict("none"), ensure_ascii=False)
        result, _, records = self.run_c([pair], [_bplus(pair, "merge")], ["不是 JSON", good], system="C0")
        self.assertEqual((result.judgments[0].relation, len(records)), (Relation.NONE, 2))
        self.assertEqual(len(result.trajectories[0]["attempts"]), 2)
        result, _, records = self.run_c([pair], [_bplus(pair, "merge")],
                                        ["不是 JSON", json.dumps({"relation": "none"})], system="C0")
        self.assertEqual(result.judgments[0].relation, Relation.LINK)
        self.assertIn(INCOMPLETE_FLAG, result.judgments[0].flags)
        self.assertEqual((result.trajectories[0]["stop_reason"], result.counts["incomplete"]), ("invalid_result", 1))
        self.assertEqual((len(records), result.counts["model_unavailable"]), (2, 0))
        down = urllib_error.HTTPError("https://x", 402, "Payment Required", hdrs=None, fp=None)
        result, _, _ = self.run_c([pair], [_bplus(pair, "merge")], [down, down, down, down], system="C0")
        self.assertEqual((result.counts["incomplete"], result.counts["model_unavailable"]), (1, 1))

    def test_a_long_note_is_cut_and_says_so(self) -> None:
        long_text = "很长的笔记内容。" * 2000
        pair = _pair("p1", "x", new_content=long_text)
        message = c0_user_message(pair, _bplus(pair, "merge"), min_confidence=0.5)
        self.assertIn(f"已截断：全文共 {len(long_text)} 字，这里只有前 {NOTE_CHARS} 字", message)
        self.assertIn(long_text[:NOTE_CHARS], message)
        self.assertNotIn(long_text[: NOTE_CHARS + 8], message)

    def test_c_task_message_requires_section_material(self) -> None:
        pair = _pair("p1", "x")
        broken = pair.model_copy(update={"materials": pair.materials.model_copy(update={"new_outline": None})})
        with self.assertRaises(ValueError):
            c_task_message(broken, _bplus(pair, "merge"), max_steps=6, min_confidence=0.5)


# ---------------------------------------------------------------------------
# run_verify.py and replay_case.py
# ---------------------------------------------------------------------------


def _usage(call_id: str, note: str, status: str = "ok") -> UsageRecord:
    return UsageRecord(call_id=call_id, run_id=UPSTREAM_RUN, system="Bplus", kind="chat", new_note_key=note,
                       provider="deepseek", model="deepseek-flash", prompt_version="bplus_v1", input_tokens=100,
                       output_tokens=10, status=status, started_at=datetime(2026, 1, 1, tzinfo=timezone.utc))


class RunVerifyCliTests(_RepoCase):
    def setUp(self) -> None:
        self.work = tempfile.TemporaryDirectory()
        root = Path(self.work.name)
        self.p1, self.p2 = _pair("p1", self.head), _pair("p2", self.head, rank=2)
        self.p3 = _pair("p3", self.head, note="n2", section="s9")
        self.pairs_path = root / "pairs.jsonl"
        self.pairs_path.write_text("".join(p.model_dump_json() + "\n" for p in (self.p1, self.p2, self.p3)),
                                   encoding="utf-8")
        self.guide_path = root / "guide.json"
        self.guide_path.write_text(json.dumps(_guide(), ensure_ascii=False), encoding="utf-8")
        self.upstream = root / "bplus-run"
        self.upstream.mkdir()
        judgments = [
            _bplus(self.p1, "supersede", call_ids=["b-1"]),
            _bplus(self.p2, "link", 0.9, call_ids=["b-1"]),
            _bplus(self.p3, "link", 0.9, call_ids=["b-2"]),
        ]
        (self.upstream / "judgments.jsonl").write_text("".join(j.model_dump_json() + "\n" for j in judgments),
                                                        encoding="utf-8")
        rows = [_usage("b-0", "n1", status="failed"), _usage("b-1", "n1"), _usage("b-2", "n2")]
        (self.upstream / "ledger.jsonl").write_text("".join(r.model_dump_json() + "\n" for r in rows),
                                                     encoding="utf-8")
        manifest = RunManifest(
            run_id=UPSTREAM_RUN, argv=[], started_at=datetime(2026, 1, 1, tzinfo=timezone.utc), git_commit="x",
            git_dirty=False,
            inputs={str(self.pairs_path): sha256_file(self.pairs_path), str(self.guide_path): sha256_file(self.guide_path)},
            config={"system": "Bplus", "dataset_version": "replay-v2"},
        )
        (self.upstream / "manifest.json").write_text(manifest.model_dump_json(), encoding="utf-8")

    def tearDown(self) -> None:
        self.work.cleanup()

    def _main(self, argv: list[str], replies: list[object]) -> tuple[int, str, _Script]:
        sys.path.insert(0, str(EVAL_DIR))
        import run_verify

        script = _Script(replies)
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(run_verify, "load_chat_config", return_value=_chat_config()), \
                mock.patch("app.relations.llm.urllib_request.urlopen", side_effect=script), \
                mock.patch("sys.stderr", new=err), redirect_stdout(out):
            code = run_verify.main(argv)
        self.last_stderr = err.getvalue()
        return code, out.getvalue(), script

    def _argv(self, system: str, out: Path, *extra: str) -> list[str]:
        return ["--system", system, "--pairs", str(self.pairs_path), "--from-run", str(self.upstream),
                "--guide", str(self.guide_path), "--repo", str(self.repo), "--out", str(out), *extra]

    def test_c_run_writes_a_complete_ledger_judgments_trajectories_and_manifest(self) -> None:
        out = Path(self.work.name) / "c-run"
        code, stdout, _ = self._main(self._argv("C", out), [_reply("finish", _verdict("none"))])
        self.assertEqual(code, 0)
        manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
        run_id = manifest["run_id"]
        self.assertTrue(run_id.startswith("C-"))
        ledger = Ledger(out / "ledger.jsonl").records()
        copied = [r for r in ledger if r.system == "Bplus"]
        self.assertEqual([r.call_id for r in copied], ["b-0", "b-1", "b-2"])
        self.assertTrue(all(r.run_id == run_id and f"from_run:{UPSTREAM_RUN}" in r.flags for r in copied))
        own = [r for r in ledger if r.system == "C"]
        self.assertEqual(len(own), 1)
        self.assertEqual(own[0].run_id, run_id)
        judgments = [j for j in read_jsonl(out / "judgments.jsonl", PairJudgment)]
        self.assertEqual({(j.pair_id, j.relation.value, j.escalated) for j in judgments},
                         {("p1", "none", True), ("p2", "link", False), ("p3", "link", False)})
        self.assertEqual({(j.system, j.run_id) for j in judgments}, {("C", run_id)})
        # Scoring scopes ledger rows by run id: this run's score counts B+ and the checking together.
        scoped = _scope_ledger(ledger, judgments=judgments, new_note_keys={"n1", "n2"})
        self.assertEqual(len(scoped), 4)
        [trajectory] = [json.loads(line) for line in (out / "trajectories.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual(trajectory["pair_id"], "p1")
        config = manifest["config"]
        self.assertEqual(config["upstream_run_id"], UPSTREAM_RUN)
        self.assertEqual(config["upstream_judgments_sha256"], sha256_file(self.upstream / "judgments.jsonl"))
        self.assertEqual(config["upstream_ledger_sha256"], sha256_file(self.upstream / "ledger.jsonl"))
        self.assertEqual((config["min_confidence"], config["max_steps"], config["prompt_version"]), (0.5, 6, "verify_v1"))
        self.assertEqual(config["counts"]["escalated_pairs"], 1)
        self.assertEqual(config["counts"]["escalated_new_sections"], 1)
        self.assertEqual((config["counts"]["total_pairs"], config["counts"]["total_new_sections"]), (3, 2))
        self.assertEqual((config["counts"]["changed"], config["counts"]["incomplete"]), (1, 0))
        self.assertEqual(config["counts"]["model_unavailable"], 0)
        self.assertNotIn("invalid_reason", config)
        inputs = manifest["inputs"]
        for name in ("pairs.jsonl", "guide.json", "verify_v1.md", "judgments.jsonl", "ledger.jsonl"):
            self.assertTrue(any(key.endswith(name) for key in inputs), name)
        self.assertIn("送去查证：对 1", stdout)
        self.assertIn("改判 1", stdout)

        # The same --out again is refused, and nothing in it is touched.
        before = (out / "ledger.jsonl").read_bytes()
        code, _, script = self._main(self._argv("C", out), [_reply("finish", _verdict("none"))])
        self.assertEqual((code, script.requests), (1, []))
        self.assertEqual((out / "ledger.jsonl").read_bytes(), before)

        # replay_case prints the escalated pair's steps; a pair not escalated says so.
        import replay_case

        printed = io.StringIO()
        with redirect_stdout(printed):
            self.assertEqual(replay_case.main(["--run", str(out), "--pair", "p1"]), 0)
        text = printed.getvalue()
        for expected in ("对 p1", "初判（B+）：supersede", "第 1 步  finish", "最终：none", "改判"):
            self.assertIn(expected, text)
        printed = io.StringIO()
        with redirect_stdout(printed):
            self.assertEqual(replay_case.main(["--run", str(out), "--pair", "p2"]), 0)
        self.assertIn("没有送去查证", printed.getvalue())
        with mock.patch("sys.stderr", new_callable=io.StringIO):
            self.assertEqual(replay_case.main(["--run", str(out), "--pair", "nope"]), 1)

    def test_a_run_with_too_many_model_service_failures_is_void(self) -> None:
        out = Path(self.work.name) / "void-run"
        down = urllib_error.HTTPError("https://x", 402, "Payment Required", hdrs=None, fp=None)
        code, stdout, _ = self._main(self._argv("C", out), [down])
        self.assertEqual(code, 2)
        for text in (stdout, self.last_stderr):
            self.assertIn("这次运行作废", text)
            self.assertIn("402", text)
        # The outputs stay in place and the manifest says why.
        manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["config"]["counts"]["model_unavailable"], 1)
        self.assertIn("这次运行作废", manifest["config"]["invalid_reason"])
        self.assertIn("402", manifest["config"]["invalid_reason"])
        self.assertTrue((out / "judgments.jsonl").exists())
        self.assertTrue((out / "trajectories.jsonl").exists())
        # C0 counts its failed calls the same way.
        out = Path(self.work.name) / "void-c0"
        argv = [a for a in self._argv("C0", out) if a not in ("--repo", str(self.repo))]
        code, _, _ = self._main(argv, [down, down])
        self.assertEqual(code, 2)
        self.assertIn("invalid_reason", json.loads((out / "manifest.json").read_text(encoding="utf-8"))["config"])

    def test_failures_at_or_below_the_share_leave_the_run_valid_and_are_counted(self) -> None:
        sys.path.insert(0, str(EVAL_DIR))
        import run_verify

        out = Path(self.work.name) / "within-run"
        down = urllib_error.HTTPError("https://x", 402, "Payment Required", hdrs=None, fp=None)
        # One of the one escalated pair failed; with the bar at 100% that is "at" it, not above it.
        with mock.patch.object(run_verify, "MAX_MODEL_UNAVAILABLE_SHARE", 1.0):
            code, stdout, _ = self._main(self._argv("C", out), [down])
        self.assertEqual(code, 0)
        self.assertNotIn("这次运行作废", stdout + self.last_stderr)
        config = json.loads((out / "manifest.json").read_text(encoding="utf-8"))["config"]
        self.assertEqual(config["counts"]["model_unavailable"], 1)
        self.assertNotIn("invalid_reason", config)

    def test_a_result_that_is_merely_unusable_does_not_void_the_run(self) -> None:
        out = Path(self.work.name) / "bad-reply-run"
        bad = _reply("finish", {"relation": "maybe"})
        code, _, _ = self._main(self._argv("C", out), [bad, bad])
        self.assertEqual(code, 0)
        config = json.loads((out / "manifest.json").read_text(encoding="utf-8"))["config"]
        self.assertEqual((config["counts"]["incomplete"], config["counts"]["model_unavailable"]), (1, 0))
        self.assertNotIn("invalid_reason", config)

    def test_replay_says_when_no_result_came_back(self) -> None:
        out = Path(self.work.name) / "budget-run"
        history = _reply("section_history", {"path": "notes/指标.md", "heading_path": "学习率"})
        code, _, _ = self._main(self._argv("C", out, "--max-steps", "1"), [history])
        self.assertEqual(code, 0)
        import replay_case

        printed = io.StringIO()
        with redirect_stdout(printed):
            replay_case.main(["--run", str(out), "--pair", "p1"])
        text = printed.getvalue()
        self.assertIn("结束原因：budget", text)
        self.assertIn("最终：link", text)
        self.assertIn("没交结果：合并或取代退成 link", text)
        self.assertIn('第 1 步  section_history {"path": "notes/指标.md", "heading_path": "学习率"}', text)
        # The whole observation, as the model saw it, not a 200-character digest.
        self.assertIn('"earlier_versions": [{"date": "2026-01-01 00:00", "chars": 38, "new_section_overlap": 1.0}]}', text)

    def test_limit_copies_only_the_selected_new_sections_ledger_rows(self) -> None:
        out = Path(self.work.name) / "limited"
        code, _, _ = self._main(self._argv("C", out, "--limit", "1"), [_reply("finish", _verdict("supersede"))])
        self.assertEqual(code, 0)
        copied = [r.call_id for r in Ledger(out / "ledger.jsonl").records() if r.system == "Bplus"]
        self.assertEqual(copied, ["b-0", "b-1"])  # the retried attempt of n1 too, not n2's call
        self.assertEqual(len(list(read_jsonl(out / "judgments.jsonl", PairJudgment))), 2)

    def test_c0_run_needs_no_repo(self) -> None:
        out = Path(self.work.name) / "c0-run"
        argv = [a for a in self._argv("C0", out) if a not in ("--repo", str(self.repo))]
        code, stdout, script = self._main(argv, [json.dumps(_verdict("link"), ensure_ascii=False)])
        self.assertEqual(code, 0)
        self.assertEqual(len(script.requests), 1)
        ledger = Ledger(out / "ledger.jsonl").records()
        self.assertEqual(sorted({r.system for r in ledger}), ["Bplus", "C0"])
        manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
        self.assertIsNone(manifest["config"]["max_steps"])
        self.assertIn("送去重判：对 1", stdout)

    def test_bad_inputs_exit_1_without_writing(self) -> None:
        root = Path(self.work.name)
        other_guide = root / "other.json"
        guide = _guide()
        guide["rules"][0]["statement"] = "改过的规范"
        other_guide.write_text(json.dumps(guide, ensure_ascii=False), encoding="utf-8")
        argv = self._argv("C", root / "o1")
        argv[argv.index(str(self.guide_path))] = str(other_guide)
        self.assertEqual(self._main(argv, [])[0], 1)  # not the guide B+ used
        other_pairs = root / "other_pairs.jsonl"
        other_pairs.write_text(self.p1.model_dump_json() + "\n", encoding="utf-8")
        argv = self._argv("C", root / "o4")
        argv[argv.index(str(self.pairs_path))] = str(other_pairs)
        code, _, script = self._main(argv, [])
        self.assertEqual((code, script.requests), (1, []))  # not the pairs file B+ judged
        self.assertIn("--pairs 和 B+ 那次运行判的 pairs 文件不是同一份", self.last_stderr)
        no_repo = [a for a in self._argv("C", root / "o2") if a not in ("--repo", str(self.repo))]
        self.assertEqual(self._main(no_repo, [])[0], 1)
        not_bplus = root / "b-run"
        not_bplus.mkdir()
        for name in ("manifest.json", "ledger.jsonl"):
            (not_bplus / name).write_bytes((self.upstream / name).read_bytes())
        (not_bplus / "judgments.jsonl").write_text(
            _bplus(self.p1, "merge").model_copy(update={"system": "B"}).model_dump_json() + "\n", encoding="utf-8")
        argv = self._argv("C", root / "o3")
        argv[argv.index(str(self.upstream))] = str(not_bplus)
        self.assertEqual(self._main(argv, [])[0], 1)
        self.assertFalse(any((root / name).exists() for name in ("o1", "o2", "o3", "o4")))

    # -- E3a: C's task message follows the B+ run's request format ---------------

    def _upstream_with(self, prompt_version: str | None) -> None:
        """Give the pairs recall channels and the B+ run's manifest ``prompt_version``."""
        pairs = [_with_channels(pair) for pair in (self.p1, self.p2, self.p3)]
        self.pairs_path.write_text("".join(p.model_dump_json() + "\n" for p in pairs), encoding="utf-8")
        manifest = RunManifest.model_validate_json((self.upstream / "manifest.json").read_text(encoding="utf-8"))
        config = {**manifest.config}
        if prompt_version is not None:
            config["prompt_version"] = prompt_version
        manifest = manifest.model_copy(update={
            "config": config,
            "inputs": {str(self.pairs_path): sha256_file(self.pairs_path), str(self.guide_path): sha256_file(self.guide_path)},
        })
        (self.upstream / "manifest.json").write_text(manifest.model_dump_json(), encoding="utf-8")

    def test_c_task_message_follows_the_upstream_prompt_version(self) -> None:
        """【测】上游是 bplus_v2 时查证的任务消息是新写法；上游是 bplus_v1 或没记版本时是旧写法。"""
        tasks = {}
        for version in (None, "bplus_v1", "bplus_v2"):
            self._upstream_with(version)
            out = Path(self.work.name) / f"c-{version}"
            code, _, script = self._main(self._argv("C", out), [_reply("finish", _verdict("none"))])
            self.assertEqual(code, 0, self.last_stderr)
            tasks[version] = script.requests[0]["messages"][1]["content"]
            config = json.loads((out / "manifest.json").read_text(encoding="utf-8"))["config"]
            self.assertEqual(config["upstream_prompt_version"], version)
        self.assertEqual(tasks["bplus_v1"], tasks[None])
        self.assertIn(OLD_CHANNEL_LINE, tasks[None])
        changed = [(a, b) for a, b in zip(tasks[None].split("\n"), tasks["bplus_v2"].split("\n")) if a != b]
        self.assertEqual(changed, [(OLD_CHANNEL_LINE, NEW_CHANNEL_LINE)])
        self.assertEqual(len(tasks[None].split("\n")), len(tasks["bplus_v2"].split("\n")))

    def test_an_unknown_upstream_prompt_version_is_refused(self) -> None:
        self._upstream_with("bplus_v9")
        out = Path(self.work.name) / "c-unknown"
        code, _, script = self._main(self._argv("C", out), [])
        self.assertEqual((code, script.requests), (1, []))
        self.assertIn("bplus_v9", self.last_stderr)
        self.assertFalse(out.exists())


# ---------------------------------------------------------------------------
# E3a: the recall reason in C's task message
# ---------------------------------------------------------------------------

# sha256 of c_task_message(_with_channels(_pair("p1", "x")), _bplus(..., "supersede"),
# max_steps=6, min_confidence=0.5) as the pre-E3a code (ca21607) built it.
PRE_E3A_C_TASK_SHA256 = "983e6f80cd7b96fed584168736491eb7600c413ef5e03020034438260e6fa6ca"
OLD_CHANNEL_LINE = "- 召回原因：vector 第3名（分数 0.5）；title 第1名（分数 2）"
NEW_CHANNEL_LINE = "- 召回原因：vector、title"


def _with_channels(pair: CandidatePair) -> CandidatePair:
    return pair.model_copy(update={"recall": RecallInfo(fused_rank=1, fused_score=1.0, channels=[
        RecallChannelHit(channel="vector", rank=3, score=0.5), RecallChannelHit(channel="title", rank=1, score=2.0),
    ])})


class CTaskRecallReasonTests(unittest.TestCase):
    def _task(self, verifier: Verifier | None = None) -> str:
        pair = _with_channels(_pair("p1", "x"))
        kwargs = {} if verifier is None else {"recall_reason": verifier.recall_reason}
        return c_task_message(pair, _bplus(pair, "supersede"), max_steps=6, min_confidence=0.5, **kwargs)

    def test_old_upstream_versions_give_the_pre_e3a_bytes(self) -> None:
        """【测】上游是旧版本（或没记版本）时，查证的任务消息逐字节不变。"""
        self.assertEqual(hashlib.sha256(self._task().encode("utf-8")).hexdigest(), PRE_E3A_C_TASK_SHA256)
        for version in (None, "bplus_v1"):
            verifier = Verifier("C0", _guide(), upstream_prompt_version=version)
            self.assertEqual(self._task(verifier), self._task(), version)
        self.assertIn(OLD_CHANNEL_LINE, self._task())

    def test_a_bplus_v2_upstream_gives_the_new_form_and_nothing_else_changes(self) -> None:
        new = self._task(Verifier("C0", _guide(), upstream_prompt_version="bplus_v2"))
        old_lines, new_lines = self._task().split("\n"), new.split("\n")
        self.assertEqual(len(old_lines), len(new_lines))
        self.assertEqual([(a, b) for a, b in zip(old_lines, new_lines) if a != b], [(OLD_CHANNEL_LINE, NEW_CHANNEL_LINE)])

    def test_an_unknown_upstream_version_is_refused(self) -> None:
        with self.assertRaises(ValueError):
            Verifier("C0", _guide(), upstream_prompt_version="bplus_v9")

    def test_c0_message_carries_no_recall_reason(self) -> None:
        pair = _with_channels(_pair("p1", "x"))
        message = c0_user_message(pair, _bplus(pair, "supersede"), min_confidence=0.5)
        self.assertNotIn("召回原因", message)


# ---------------------------------------------------------------------------
# E3b1: C on the vault as it is now, a deadline per pair, and "a retreat needs real grounds"
# ---------------------------------------------------------------------------

OTHER_NOTE = "# 另一篇\n\n## 记录\n另一篇笔记里写着学习率后来改成了 0.01。\n"


def _make_live_vault(root: Path) -> Path:
    """notes/指标.md committed as OLD_V1 then OLD_V2 (so the new section is an old copy),
    notes/另一篇.md with a line no material holds, and the new note itself (to be hidden)."""
    vault = root / "live"
    (vault / "notes").mkdir(parents=True)
    (vault / "inbox").mkdir()
    _git(vault, "init", "-q")
    (vault / "notes" / "指标.md").write_text(OLD_V1, encoding="utf-8")
    _git(vault, "add", "-A")
    _git(vault, "commit", "-q", "-m", "v1")
    (vault / "notes" / "指标.md").write_text(OLD_V2, encoding="utf-8")
    (vault / "notes" / "另一篇.md").write_text(OTHER_NOTE, encoding="utf-8")
    (vault / "inbox" / "n1.md").write_text("# 新笔记\n\n" + NEW_SECTION_TEXT + "\n", encoding="utf-8")
    _git(vault, "add", "-A")
    _git(vault, "commit", "-q", "-m", "v2")
    return vault


class _LiveCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        cls.vault_dir = _make_live_vault(Path(cls.tmp.name))

    @classmethod
    def tearDownClass(cls) -> None:
        cls.tmp.cleanup()

    def vault(self) -> LiveVault:
        return LiveVault(self.vault_dir, hidden_paths=["inbox/n1.md"])

    def run_live(self, pairs, upstream, replies, **verifier_args):
        script = _Script(replies)
        with tempfile.TemporaryDirectory() as tmp:
            ctx = _ctx(tmp)
            verifier_args.setdefault("vault", self.vault())
            verifier = Verifier("C", _guide(), **verifier_args)
            with mock.patch("app.relations.llm.urllib_request.urlopen", side_effect=script):
                result = verify_run(pairs, {j.pair_id: j for j in upstream}, verifier, ctx)
            records = ctx.ledger.records()
        return result, script, records


class LiveVaultVerifyTests(_LiveCase):
    def test_with_a_vault_the_pair_needs_no_snapshot_commit(self) -> None:
        """【测】给 vault 时不需要 snapshot_commit（空字符串的对也能查）。"""
        pair = _pair("p1", "")
        result, script, _ = self.run_live([pair], [_bplus(pair, "supersede")], [
            _reply("search", {"text": "学习率后来改成"}),
            _reply("finish", _verdict("link")),
        ])
        self.assertEqual(result.trajectories[0]["stop_reason"], "finished")
        self.assertEqual(result.judgments[0].relation, Relation.LINK)
        self.assertEqual(result.counts["snapshot_missing"], 0)
        observation = script.requests[1]["messages"][-1]["content"]
        self.assertIn("notes/另一篇.md", observation)  # the actions read the vault directory
        # Without a vault the same pair has no snapshot to read (as before).
        with tempfile.TemporaryDirectory() as tmp:
            verifier = Verifier("C", _guide(), repo=self.vault_dir)
            outcome = verifier.check(pair, _bplus(pair, "supersede"), _ctx(tmp))
        self.assertTrue(outcome.snapshot_missing)

    def test_the_new_settings_belong_to_c_and_need_a_repo_or_a_vault(self) -> None:
        with self.assertRaises(ValueError):
            Verifier("C", _guide())
        for extra in ({"vault": self.vault()}, {"guarded": True}, {"pair_deadline_s": 5.0}):
            with self.assertRaises(ValueError):
                Verifier("C0", _guide(), **extra)
        for bad in (0, -1.0):
            with self.assertRaises(ValueError):
                Verifier("C", _guide(), vault=self.vault(), pair_deadline_s=bad)


class PairDeadlineTests(_LiveCase):
    def test_a_tiny_pair_deadline_turns_merge_into_link_without_a_call(self) -> None:
        """【测】pair_deadline_s 很小时：合并退成互链，带 verify_incomplete，stop_reason 是 deadline。"""
        pair = _pair("p1", "")
        result, script, records = self.run_live([pair], [_bplus(pair, "merge")], [], pair_deadline_s=1e-9)
        [judgment] = result.judgments
        self.assertEqual(judgment.relation, Relation.LINK)
        self.assertIn(INCOMPLETE_FLAG, judgment.flags)
        self.assertEqual(result.trajectories[0]["stop_reason"], "deadline")
        self.assertEqual((script.requests, records), ([], []))
        self.assertEqual((result.counts["incomplete"], result.counts["model_unavailable"]), (1, 0))

    def test_the_loop_gets_the_earlier_of_the_pair_deadline_and_ctx_give_up_at(self) -> None:
        pair = _pair("p1", "")
        seen: list = []

        def fake_run_agent(**kwargs):  # noqa: ANN003
            seen.append((kwargs["give_up_at"], kwargs["guarded"]))
            return AgentResult(result=None, stop_reason="budget", steps=[], call_ids=[])

        def give_up_at(ctx_give_up_at, **verifier_args):  # noqa: ANN001, ANN003
            with tempfile.TemporaryDirectory() as tmp:
                ctx = RunContext(run_id="C-test", ledger=Ledger(Path(tmp) / "l.jsonl"), chat_config=_chat_config(),
                                 out_dir=Path(tmp), give_up_at=ctx_give_up_at)
                verifier = Verifier("C", _guide(), vault=self.vault(), **verifier_args)
                before = time.monotonic()
                with mock.patch("app.relations.verify.run_agent", side_effect=fake_run_agent):
                    verifier.check(pair, _bplus(pair, "merge"), ctx)
                return before, time.monotonic(), seen.pop()

        _, _, (value, guarded) = give_up_at(None)
        self.assertEqual((value, guarded), (None, False))  # defaults: no deadline, no guard
        soon = time.monotonic() + 5
        self.assertEqual(give_up_at(soon, pair_deadline_s=100.0, guarded=True)[2], (soon, True))
        before, after, (value, _) = give_up_at(None, pair_deadline_s=100.0)
        self.assertTrue(before + 100 <= value <= after + 100)
        later = time.monotonic() + 1000
        before, after, (value, _) = give_up_at(later, pair_deadline_s=100.0)
        self.assertTrue(before + 100 <= value <= after + 100)


class RetreatGuardTests(_LiveCase):
    """【测】guarded=True: a retreat from merge / supersede stands only with real grounds."""

    HISTORY = _reply("section_history", {"path": "notes/指标.md", "heading_path": "指标 > 学习率"})

    def check_one(self, initial_relation: str, replies: list, *, confidence: float = 0.8, guarded: bool = True):
        pair = _pair("p1", "")
        initial = _bplus(pair, initial_relation, confidence)
        result, _, records = self.run_live([pair], [initial], replies, guarded=guarded)
        [judgment] = result.judgments
        [trajectory] = result.trajectories
        return initial, judgment, trajectory, records, result.counts

    def test_a_retreat_without_any_action_keeps_the_merge(self) -> None:
        initial, judgment, trajectory, records, counts = self.check_one("merge", [_reply("finish", _verdict("link"))])
        self.assertEqual(judgment.relation, Relation.MERGE)
        self.assertEqual((judgment.confidence, judgment.reason, judgment.rule_refs, judgment.evidence),
                         (initial.confidence, initial.reason, initial.rule_refs, initial.evidence))
        self.assertEqual(judgment.flags, [*initial.flags, RETREAT_UNSUPPORTED_FLAG])
        self.assertEqual((judgment.system, judgment.run_id, judgment.escalated), ("C", "C-test", True))
        self.assertEqual(judgment.call_ids, [*initial.call_ids, *[r.call_id for r in records]])
        self.assertEqual(trajectory["guard"], RETREAT_UNSUPPORTED_FLAG)
        self.assertEqual(trajectory["result"]["relation"], "link")  # what the model handed in stays recorded
        self.assertEqual((trajectory["final"]["relation"], trajectory["final"]["changed"]), ("merge", False))
        self.assertEqual(counts["changed"], 0)
        # Not guarded (the default): the same retreat goes through, and the trajectory has no "guard".
        _, judgment, trajectory, _, _ = self.check_one("merge", [_reply("finish", _verdict("link"))], guarded=False)
        self.assertEqual(judgment.relation, Relation.LINK)
        self.assertNotIn("guard", trajectory)

    def test_history_pointing_to_an_earlier_version_is_grounds(self) -> None:
        _, judgment, trajectory, _, _ = self.check_one("merge", [self.HISTORY, _reply("finish", _verdict("link"))])
        self.assertEqual(judgment.relation, Relation.LINK)
        self.assertNotIn(RETREAT_UNSUPPORTED_FLAG, judgment.flags)
        self.assertNotIn("guard", trajectory)

    def test_a_quote_from_a_search_result_is_grounds(self) -> None:
        quote = {"source": "notes/另一篇.md", "quote": "学习率后来改成了 0.01"}
        _, judgment, _, _, _ = self.check_one("merge", [
            _reply("search", {"text": "学习率后来改成"}), _reply("finish", _verdict("none", evidence=[quote])),
        ])
        self.assertEqual(judgment.relation, Relation.NONE)
        self.assertTrue(judgment.evidence[0].location.startswith("动作:search"))

    def test_a_quote_the_materials_already_hold_is_not_grounds(self) -> None:
        quote = {"source": "notes/指标.md", "quote": "批大小是 64"}  # in the search result and in the materials
        _, judgment, trajectory, _, _ = self.check_one("merge", [
            _reply("search", {"text": "批大小是 64"}), _reply("finish", _verdict("link", evidence=[quote])),
        ])
        self.assertEqual(judgment.relation, Relation.MERGE)
        self.assertEqual(trajectory["guard"], RETREAT_UNSUPPORTED_FLAG)
        self.assertEqual(trajectory["result"]["evidence"], [quote])

    def test_merge_to_supersede_and_low_confidence_link_to_none_are_not_checked(self) -> None:
        _, judgment, trajectory, _, _ = self.check_one("merge", [_reply("finish", _verdict("supersede"))])
        self.assertEqual(judgment.relation, Relation.SUPERSEDE)
        self.assertNotIn("guard", trajectory)
        _, judgment, trajectory, _, _ = self.check_one("link", [_reply("finish", _verdict("none"))], confidence=0.3)
        self.assertEqual(judgment.relation, Relation.NONE)
        self.assertNotIn("guard", trajectory)


class RetreatGroundsTests(unittest.TestCase):
    """The two pure checks the guard and the replay script share."""

    @staticmethod
    def history(current: object, *earlier: object) -> dict:
        return {"current": {"new_section_overlap": current},
                "earlier_versions": [{"new_section_overlap": value} for value in earlier]}

    def test_history_points_earlier_only_when_an_earlier_version_is_strictly_more_alike(self) -> None:
        self.assertTrue(history_points_earlier(self.history(0.0, 0.2, 1.0)))
        self.assertTrue(history_points_earlier(self.history(0.5, 0.51)))
        self.assertFalse(history_points_earlier(self.history(0.5, 0.5, 0.1)))  # equal is not more alike
        self.assertFalse(history_points_earlier(self.history(1.0)))  # no earlier version
        self.assertFalse(history_points_earlier(self.history(None, None)))  # a new section without sentences
        self.assertFalse(history_points_earlier(self.history(0.0, True)))
        self.assertFalse(history_points_earlier({"error": "找不到标题"}))
        self.assertFalse(history_points_earlier("不是对象"))  # type: ignore[arg-type]

    def test_retreat_has_grounds_reads_evidence_objects_or_dicts(self) -> None:
        from_action = Evidence(source="a", quote="q", location="动作:search（第 1 个动作）", verified=True)
        from_material = Evidence(source="a", quote="q", location="材料:候选章节正文", verified=True)
        unverified = Evidence(source="a", quote="q", location="", verified=False)
        self.assertTrue(retreat_has_grounds([], [from_material, from_action]))
        self.assertTrue(retreat_has_grounds([], [from_action.model_dump()]))
        self.assertFalse(retreat_has_grounds([], [from_material, unverified, from_material.model_dump()]))
        self.assertTrue(retreat_has_grounds([self.history(0.0), self.history(0.0, 1.0)], []))
        self.assertFalse(retreat_has_grounds([self.history(0.5, 0.5)], [from_material]))
        self.assertFalse(retreat_has_grounds([], []))


if __name__ == "__main__":
    unittest.main()
