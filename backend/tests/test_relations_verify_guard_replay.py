"""E3b1: the replay of "a retreat needs real grounds" (eval/relations/verify_guard_replay.py).

All trajectories here are invented and written to temporary directories;
nothing under data/private/ is read. The last test runs the real verifier
(the model faked at the HTTP layer) on a throwaway vault and checks that the
replay of its unguarded trajectories agrees with the guard run online.
"""
from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
import importlib.util
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

from app.relations.contracts import LabelRecord, Relation
from app.relations.verify import RETREAT_UNSUPPORTED_FLAG, Verifier, verify_run
from app.relations.verify_tools import LiveVault
from tests.test_relations_bplus import _guide
from tests.test_relations_verify import _bplus, _ctx, _make_live_vault, _pair, _reply, _Script, _verdict

_SCRIPT = Path(__file__).resolve().parents[2] / "eval" / "relations" / "verify_guard_replay.py"
_spec = importlib.util.spec_from_file_location("relations_verify_guard_replay_under_test", _SCRIPT)
replay = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = replay  # dataclass 要从 sys.modules 找到模块
_spec.loader.exec_module(replay)

FROM_ACTION = {"source": "x", "quote": "q", "location": "动作:search（第 1 个动作）", "verified": True}
FROM_MATERIAL = {"source": "x", "quote": "q", "location": "材料:候选章节正文", "verified": True}


def _history_observation(current: float, *earlier: float) -> str:
    output = {"path": "notes/秘密.md", "heading_path": "秘密 > 小节", "current": {"new_section_overlap": current},
              "earlier_versions": [{"date": "2026-01-01 00:00", "new_section_overlap": value} for value in earlier]}
    return " ".join(json.dumps(output, ensure_ascii=False).split())


def _step(action: str, observation: str = "", status: str = "ok") -> dict:
    return {"step": 1, "call_id": "c", "thought": "t", "action": action, "args": {}, "status": status,
            "observation": observation, "observation_chars": len(observation), "truncated": False,
            "reply": None, "trailing_ignored": False}


def _trajectory(pair_id: str, initial: str, result: str | None, final: str | None = None, *,
                steps: list | None = None, evidence: list | None = None, stop_reason: str = "finished",
                run_id: str = "C-run", **extra) -> dict:
    trajectory = {
        "run_id": run_id, "system": "C", "pair_id": pair_id, "new_path": "inbox/秘密新笔记.md",
        "candidate_path": "notes/秘密.md", "initial": {"relation": initial, "confidence": 0.8},
        "stop_reason": stop_reason, "steps": steps or [],
        "result": None if result is None else {"relation": result, "confidence": 0.9, "evidence": [], "reason": "r"},
        "final": {"relation": final or result or initial, "evidence": evidence or []},
    }
    trajectory.update(extra)
    return trajectory


def _label(pair_id: str, label: str, annotator: str = "primary", day: int = 1) -> LabelRecord:
    return LabelRecord(pair_id=pair_id, annotator=annotator, label=Relation(label), sure=True,
                       guideline_version="v2", tool_version="t", labeled_at=datetime(2026, 1, day, tzinfo=timezone.utc))


def _write_run(root: Path, name: str, dataset: str, trajectories: list[dict], labels: list[LabelRecord]) -> tuple[Path, Path]:
    run = root / name
    run.mkdir()
    (run / "trajectories.jsonl").write_text("".join(json.dumps(t, ensure_ascii=False) + "\n" for t in trajectories),
                                            encoding="utf-8")
    (run / "manifest.json").write_text(json.dumps({"run_id": name, "config": {"dataset_version": dataset}}),
                                       encoding="utf-8")
    labels_path = root / f"{name}.labels.jsonl"
    labels_path.write_text("".join(record.model_dump_json() + "\n" for record in labels), encoding="utf-8")
    return run, labels_path


def _main(argv: list[str]) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = replay.main(argv)
    return code, out.getvalue(), err.getvalue()


class ReplayCountTests(unittest.TestCase):
    """【测】编造的轨迹文件上，计数和预期一致。"""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        history = [_step("section_history", _history_observation(0.0, 0.4, 1.0))]
        flat_history = [_step("section_history", _history_observation(0.5, 0.5))]
        cut = [_step("section_history", _history_observation(0.0, 1.0)[:40] + "\n…（结果太长，已截断）")]
        run_a = [
            _trajectory("p_1", "merge", "link", steps=history),  # history -> right
            _trajectory("p_2", "supersede", "none", steps=[_step("search")], evidence=[FROM_ACTION]),  # quote -> right
            _trajectory("p_3", "merge", "link", steps=history, evidence=[FROM_ACTION]),  # both -> wrong
            _trajectory("p_4", "merge", "link", steps=flat_history, evidence=[FROM_MATERIAL]),  # none -> wrong
            _trajectory("p_5", "merge", "merge", "link"),  # downgraded after checking: not a retreat
            _trajectory("p_6", "merge", None, "link", stop_reason="budget"),  # no result: not a retreat
            _trajectory("p_7", "link", "none"),  # B+ was not merge/supersede: not checked
            _trajectory("p_8", "merge", "none", steps=cut),  # unparsable history, no quote -> none, unlabeled
            _trajectory("p_9", "supersede", "supersede"),  # kept
            _trajectory("p_10", "merge", "link", steps=[_step("section_history", "", status="tool_error")]),
        ]
        labels_a = [
            _label("p_1", "link"), _label("p_1", "merge", annotator="second"),  # only primary counts here
            _label("p_2", "merge"), _label("p_2", "none", day=2),  # the latest label wins
            _label("p_3", "merge"), _label("p_4", "supersede"), _label("p_10", "none"),
        ]
        run_b = [  # a run where the guard already refused one retreat
            _trajectory("p_b1", "supersede", "link", "supersede", evidence=[FROM_ACTION],
                        guard=RETREAT_UNSUPPORTED_FLAG, run_id="C-run-b"),
        ]
        labels_b = [_label("p_b1", "link", annotator="program"), _label("p_b1", "merge")]  # program counts on planted
        self.run_a, self.labels_a = _write_run(root, "C-run-a", "replay-v2", run_a, labels_a)
        self.run_b, self.labels_b = _write_run(root, "C-run-b", "planted-v1", run_b, labels_b)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_counts_per_run_and_in_total_with_labels(self) -> None:
        code, out, err = _main(["--run", str(self.run_a), str(self.run_b),
                                "--labels", str(self.labels_a), str(self.labels_b)])
        self.assertEqual((code, err), (0, ""))
        lines = out.splitlines()
        a, b, total = lines[0:7], lines[7:14], lines[14:21]
        self.assertEqual(len(lines), 21)
        self.assertTrue(a[0].startswith("运行 1（C-run）：送去查证 10 对；"))
        self.assertTrue(a[0].endswith("6 次：有凭据 3（只靠修改历史 1、只靠摘录 1、两样都有 1），没有凭据 3"))
        self.assertEqual(a[1], "  带标签的撤回 5 次：有凭据 3（只靠修改历史 1、只靠摘录 1、两样都有 1），没有凭据 2")
        self.assertEqual(a[2], "    改对（标签不是合并也不是取代）3 次：有凭据 2（只靠修改历史 1、只靠摘录 1、两样都有 0），没有凭据 1")
        self.assertEqual(a[3], "    改错（标签是合并或取代）2 次：有凭据 1（只靠修改历史 0、只靠摘录 0、两样都有 1），没有凭据 1")
        self.assertEqual(a[4], "  没有标签的撤回 1 次：有凭据 0（只靠修改历史 0、只靠摘录 0、两样都有 0），没有凭据 1")
        self.assertEqual(a[5], "  结果是合并或取代、之后被“每个新章节只留一个”降成互链的：1 次（不算撤回）")
        self.assertEqual(a[6], "  撤回里解析不了的修改历史结果：1 个（当作没有凭据）")
        self.assertTrue(b[0].startswith("运行 2（C-run-b）：送去查证 1 对；"))
        self.assertTrue(b[0].endswith("1 次：有凭据 0（只靠修改历史 0、只靠摘录 0、两样都有 0），没有凭据 1"))
        self.assertTrue(b[2].startswith("    改对（标签不是合并也不是取代）1 次"))
        self.assertTrue(total[0].startswith("合计（2 个运行）：送去查证 11 对；"))
        self.assertTrue(total[0].endswith("7 次：有凭据 3（只靠修改历史 1、只靠摘录 1、两样都有 1），没有凭据 4"))
        self.assertTrue(total[2].startswith("    改对（标签不是合并也不是取代）4 次：有凭据 2"))
        self.assertTrue(total[3].startswith("    改错（标签是合并或取代）2 次：有凭据 1"))
        # Counts only: no pair ids, paths or text.
        for secret in ("p_1", "p_b1", "秘密", "notes/", "inbox/", str(self.tmp.name)):
            self.assertNotIn(secret, out)

    def test_without_labels_only_the_totals(self) -> None:
        code, out, _ = _main(["--run", str(self.run_a)])
        self.assertEqual(code, 0)
        lines = out.splitlines()
        self.assertEqual(len(lines), 3)
        self.assertTrue(lines[0].endswith("6 次：有凭据 3（只靠修改历史 1、只靠摘录 1、两样都有 1），没有凭据 3"))
        self.assertNotIn("改对", out)

    def test_bad_input_exits_1(self) -> None:
        code, out, err = _main(["--run", str(self.run_a), str(self.run_b), "--labels", str(self.labels_a)])
        self.assertEqual((code, out), (1, ""))
        self.assertIn("一一对应", err)
        c0 = Path(self.tmp.name) / "c0"
        _write_run(Path(self.tmp.name), "c0", "replay-v2",
                   [{**_trajectory("p_1", "merge", "link"), "system": "C0"}], [])
        self.assertEqual(_main(["--run", str(c0)])[0], 1)
        unknown, labels = _write_run(Path(self.tmp.name), "odd", "replay-v9", [_trajectory("p_1", "merge", "link")], [])
        code, _, err = _main(["--run", str(unknown), "--labels", str(labels)])
        self.assertEqual(code, 1)
        self.assertIn("不认识", err)
        self.assertEqual(_main(["--run", str(Path(self.tmp.name) / "没有")])[0], 1)

    def test_help_shows_the_usage(self) -> None:
        out = io.StringIO()
        with redirect_stdout(out), self.assertRaises(SystemExit) as exit_:
            replay.main(["--help"])
        self.assertEqual(exit_.exception.code, 0)
        self.assertIn("--run", out.getvalue())
        self.assertIn("--labels", out.getvalue())


class ReplayAgreesWithTheGuardTests(unittest.TestCase):
    """The replay of unguarded trajectories decides as the guard does online."""

    def test_same_decisions_on_a_real_run(self) -> None:
        history = _reply("section_history", {"path": "notes/指标.md", "heading_path": "指标 > 学习率"})
        quote = {"source": "notes/另一篇.md", "quote": "学习率后来改成了 0.01"}
        cases = [  # (pair, replies, grounded)
            (_pair("p1", "", note="n1", section="s1"), [history, _reply("finish", _verdict("link"))], True),
            (_pair("p2", "", note="n2", section="s2"), [_reply("search", {"text": "学习率后来改成"}),
                                                        _reply("finish", _verdict("none", evidence=[quote]))], True),
            (_pair("p3", "", note="n3", section="s3"), [_reply("search", {"text": "批大小是 64"}),
                                                        _reply("finish", _verdict("link"))], False),
        ]
        pairs = [pair for pair, _, _ in cases]
        upstream = {pair.pair_id: _bplus(pair, "merge") for pair in pairs}
        replies = [reply for _, case_replies, _ in cases for reply in case_replies]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            vault = _make_live_vault(root)
            runs = {}
            for guarded in (False, True):
                verifier = Verifier("C", _guide(), vault=LiveVault(vault, hidden_paths=["inbox/n1.md"]), guarded=guarded)
                with mock.patch("app.relations.llm.urllib_request.urlopen", side_effect=_Script(list(replies))):
                    runs[guarded] = verify_run(pairs, upstream, verifier, _ctx(tmp, run_id=f"C-{guarded}"))
            online = {j.pair_id: RETREAT_UNSUPPORTED_FLAG not in j.flags for j in runs[True].judgments}
            self.assertEqual(online, {pair.pair_id: grounded for pair, _, grounded in cases})
            replayed = {t["pair_id"]: replay.grounds_kind(json.loads(json.dumps(t)))[0] != "none"
                        for t in runs[False].trajectories}
            self.assertEqual(replayed, online)
            run_dir = root / "unguarded"
            run_dir.mkdir()
            (run_dir / "trajectories.jsonl").write_text(
                "".join(json.dumps(t, ensure_ascii=False) + "\n" for t in runs[False].trajectories), encoding="utf-8")
            code, out, _ = _main(["--run", str(run_dir)])
        self.assertEqual(code, 0)
        self.assertIn("3 次：有凭据 2（只靠修改历史 1、只靠摘录 1、两样都有 0），没有凭据 1", out.splitlines()[0])


if __name__ == "__main__":
    unittest.main()
