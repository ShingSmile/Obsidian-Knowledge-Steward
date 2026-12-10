"""Tests for T22: judge B+ (B plus a vault guide). All fixtures are invented.

Reuses the fixtures of test_relations_judges.py (fake model = mocked urlopen,
so the real ``chat()`` + ledger code runs).
"""
from __future__ import annotations

import copy
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

from app.relations.contracts import CandidatePair, PairJudgment, Relation
from app.relations.judges.single_call import (
    PROMPT_PATHS,
    BJudge,
    load_guide,
    render_guide,
    validate_guide,
)
from tests.test_relations_judges import (
    NEW_RECALL_LINE,
    OLD_RECALL_LINE,
    _chat_config,
    _chat_response_payload,
    _ctx,
    _good_payload_text,
    _note,
    _pair,
    _pair_v2,
    _Response,
    changed_user_lines,
    e3a_pairs,
    sent_requests,
    sha256_of,
)

PROMPT_DIR = Path(__file__).resolve().parents[1] / "app" / "relations" / "judges" / "prompts"


def _guide() -> dict:
    return {
        "vault": {"until_commit": "abc", "commits_scanned": 10, "notes": 5},
        "kinds": [
            {"scope": "daily", "role": "每日流水"},
            {"scope": "projects/alpha", "role": "项目甲的资料"},
        ],
        "rules": [
            {
                "id": "R1", "about": "duplicate", "new_scope": "daily", "old_scope": "projects",
                "habit": "keep_both", "statement": "日记里重抄项目内容，是有意留两份。",
                "evidence": {"events": 4, "consistent": 4, "examples": ["e1", "e2"]},
            },
            {
                "id": "R2", "about": "new_version", "new_scope": "projects/alpha", "old_scope": "projects/alpha",
                "habit": "replace", "statement": "同一指标出了新数值，旧值会被改掉。",
                "evidence": {"events": 3, "consistent": 2, "examples": []},
            },
        ],
    }


def _pairs(new_folder: str = "daily", cand_folder: str = "projects/alpha") -> list[CandidatePair]:
    new = _note("n1", title="新笔记甲").model_copy(update={"folder": new_folder})
    cand = _note("c1", title="候选乙").model_copy(update={"folder": cand_folder})
    return [_pair_v2(pair_id="p1", new_note=new, candidate=cand)]


def _run_judge(guide: dict, entries: list[dict], pairs: list[CandidatePair] | None = None):
    pairs = pairs or _pairs()
    with tempfile.TemporaryDirectory() as tmp:
        ctx = _ctx(tmp, chat_config=_chat_config())
        with mock.patch(
            "app.relations.llm.urllib_request.urlopen",
            return_value=_Response(_chat_response_payload(content=_good_payload_text(entries))),
        ) as m:
            judgments = BJudge(system="Bplus", guide=guide).judge_note(pairs, ctx)
        sent = json.loads(m.call_args.args[0].data.decode("utf-8"))
        records = ctx.ledger.records()
        trace = json.loads((Path(tmp) / "traces.jsonl").read_text(encoding="utf-8").splitlines()[0])
    return judgments, sent, records, trace


def _entry(rules: object, relation: str = "link") -> dict:
    entry = {"candidate": 1, "relation": relation, "confidence": 0.6, "evidence": [], "reason": "x"}
    if rules is not ...:
        entry["rules"] = rules
    return entry


class PromptFileTests(unittest.TestCase):
    def test_bplus_prompt_is_b_v2_plus_exactly_the_two_additions(self) -> None:
        b = (PROMPT_DIR / "b_v2.md").read_text(encoding="utf-8")
        bplus = (PROMPT_DIR / "bplus_v1.md").read_text(encoding="utf-8")
        start = bplus.index("## 这个库的规范")
        end = bplus.index("## 输出格式")
        stripped = bplus[:start] + bplus[end:]
        stripped = stripped.replace(', "rules": ["R1"]}]}', "}]}")
        lines = stripped.splitlines(keepends=True)
        rules_lines = [ln for ln in lines if ln.startswith("- `rules`")]
        self.assertEqual(len(rules_lines), 1)
        lines.remove(rules_lines[0])
        self.assertEqual("".join(lines), b)

    def test_prompt_registered(self) -> None:
        self.assertEqual(PROMPT_PATHS["bplus_v1"], PROMPT_DIR / "bplus_v1.md")


class GuideValidationTests(unittest.TestCase):
    def test_valid_guide_passes(self) -> None:
        guide = _guide()
        self.assertIs(validate_guide(guide), guide)

    def test_bad_about_habit_combinations_rejected(self) -> None:
        for about, habit in (("duplicate", "replace"), ("new_version", "merge"), ("other", "keep_both")):
            guide = _guide()
            guide["rules"][0].update(about=about, habit=habit)
            with self.assertRaises(ValueError):
                validate_guide(guide)

    def test_missing_keys_rejected(self) -> None:
        for key in ("id", "about", "new_scope", "old_scope", "habit", "statement", "evidence"):
            guide = _guide()
            del guide["rules"][0][key]
            with self.assertRaises(ValueError, msg=key):
                validate_guide(guide)
        for key in ("kinds", "rules"):
            guide = _guide()
            del guide[key]
            with self.assertRaises(ValueError, msg=key):
                validate_guide(guide)

    def test_duplicate_ids_rejected_and_not_an_object(self) -> None:
        guide = _guide()
        guide["rules"][1]["id"] = "R1"
        with self.assertRaises(ValueError):
            validate_guide(guide)
        with self.assertRaises(ValueError):
            validate_guide([])

    def test_load_guide_bad_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "g.json"
            with self.assertRaises(ValueError):
                load_guide(path)  # missing
            path.write_text("{not json", encoding="utf-8")
            with self.assertRaises(ValueError):
                load_guide(path)


class RenderTests(unittest.TestCase):
    def test_render_is_deterministic_and_complete(self) -> None:
        text = render_guide(_guide())
        self.assertEqual(text, render_guide(copy.deepcopy(_guide())))
        for needle in ("daily：每日流水", "projects/alpha：项目甲的资料", "### R1", "### R2",
                       "日记里重抄项目内容，是有意留两份。", "历史里这样的情况 4 次，4 次如此",
                       "历史里这样的情况 3 次，2 次如此", "两边都留着", "旧的被换掉"):
            self.assertIn(needle, text)
        self.assertLess(text.index("### R1"), text.index("### R2"))

    def test_empty_rules_say_so(self) -> None:
        guide = _guide()
        guide["rules"] = []
        text = render_guide(guide)
        self.assertIn("这个库还没有归纳出规则。", text)
        self.assertNotIn("###", text)


class BplusCallTests(unittest.TestCase):
    def test_system_message_is_prompt_plus_guide_and_ledger_and_judgment_say_bplus(self) -> None:
        judgments, sent, records, trace = _run_judge(_guide(), [_entry(["R1"])])
        system_message = sent["messages"][0]
        self.assertEqual(system_message["role"], "system")
        prompt = (PROMPT_DIR / "bplus_v1.md").read_text(encoding="utf-8")
        self.assertTrue(system_message["content"].startswith(prompt.rstrip("\n") + "\n\n# 知识库规范"))
        self.assertTrue(system_message["content"].endswith(render_guide(_guide())))
        self.assertNotIn("知识库规范", sent["messages"][1]["content"])
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0].system, "Bplus")
        self.assertEqual(records[0].prompt_version, "bplus_v1")
        self.assertEqual(judgments[0].system, "Bplus")
        self.assertEqual(judgments[0].rule_refs, ["R1"])
        self.assertEqual(judgments[0].flags, [])
        self.assertEqual(trace["system"], "Bplus")

    def test_rule_refs_cases(self) -> None:
        cases = [
            (["R1"], ["R1"], []),
            ([], [], []),
            (..., [], ["rules_missing_in_output"]),
            ("R1", [], ["rules_missing_in_output"]),
            (["R1", "R9"], ["R1"], ["unknown_rule_ref"]),
            ([7, "R1"], ["R1"], ["unknown_rule_ref"]),
            (["R1", "R1"], ["R1"], []),
            # R2 is scoped to projects/alpha -> projects/alpha; the pair is daily -> projects/alpha.
            (["R2"], ["R2"], ["rule_scope_mismatch"]),
        ]
        for rules, refs, flags in cases:
            judgments, *_ = _run_judge(_guide(), [_entry(rules)])
            self.assertEqual(judgments[0].rule_refs, refs, rules)
            self.assertEqual(judgments[0].flags, flags, rules)

    def test_scope_is_a_path_prefix_on_whole_components(self) -> None:
        guide = _guide()
        guide["rules"][0].update(new_scope="daily", old_scope="projects")
        judgments, *_ = _run_judge(guide, [_entry(["R1"])], _pairs("daily/2026", "projects/alpha/sub"))
        self.assertEqual(judgments[0].flags, [])
        judgments, *_ = _run_judge(guide, [_entry(["R1"])], _pairs("dailyish", "projects"))
        self.assertEqual(judgments[0].flags, ["rule_scope_mismatch"])

    def test_missing_candidate_has_empty_rule_refs(self) -> None:
        judgments, *_ = _run_judge(_guide(), [{"candidate": 5, "relation": "none"}])
        self.assertEqual(judgments[0].flags, ["missing_in_output"])
        self.assertEqual(judgments[0].rule_refs, [])
        self.assertEqual(judgments[0].system, "Bplus")

    def test_failed_note_has_empty_rule_refs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctx = _ctx(tmp, chat_config=_chat_config())
            with mock.patch(
                "app.relations.llm.urllib_request.urlopen",
                return_value=_Response(_chat_response_payload(content="not json")),
            ):
                judgments = BJudge(system="Bplus", guide=_guide()).judge_note(_pairs(), ctx)
            self.assertEqual(judgments[0].status, "failed")
            self.assertEqual(judgments[0].rule_refs, [])
            self.assertEqual([r.system for r in ctx.ledger.records()], ["Bplus", "Bplus"])

    def test_constructor_guards(self) -> None:
        with self.assertRaises(ValueError):
            BJudge(system="Bplus")  # no guide
        with self.assertRaises(ValueError):
            BJudge(guide=_guide())  # guide on plain B
        with self.assertRaises(ValueError):
            BJudge(system="Bplus", guide=_guide(), prompt_version="b_v2")
        with self.assertRaises(ValueError):
            BJudge(prompt_version="bplus_v1")
        bad = _guide()
        bad["rules"][0]["habit"] = "replace"
        with self.assertRaises(ValueError):
            BJudge(system="Bplus", guide=bad)

    def test_whole_note_pairs_rejected(self) -> None:
        pair = _pair(pair_id="p", new_note=_note("n1", title="甲"), candidate=_note("c1", title="乙"))
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                BJudge(system="Bplus", guide=_guide()).judge_note([pair], _ctx(tmp, chat_config=_chat_config()))


class PlainBUnchangedTests(unittest.TestCase):
    def test_plain_b_has_no_guide_no_rule_refs_and_the_old_system_message(self) -> None:
        pairs = _pairs()
        with tempfile.TemporaryDirectory() as tmp:
            ctx = _ctx(tmp, chat_config=_chat_config())
            content = _good_payload_text([_entry(["R1"])])
            with mock.patch(
                "app.relations.llm.urllib_request.urlopen",
                return_value=_Response(_chat_response_payload(content=content)),
            ) as m:
                judgments = BJudge(prompt_version="b_v2").judge_note(pairs, ctx)
            sent = json.loads(m.call_args.args[0].data.decode("utf-8"))
            self.assertEqual(sent["messages"][0]["content"], (PROMPT_DIR / "b_v2.md").read_text(encoding="utf-8"))
            self.assertEqual(judgments[0].system, "B")
            self.assertIsNone(judgments[0].rule_refs)
            self.assertNotIn("rule_refs", json.loads(PairJudgment.model_dump_json(judgments[0])))
            self.assertEqual(judgments[0].flags, [])
            self.assertEqual(ctx.ledger.records()[0].system, "B")


class RunJudgesBplusCliTests(unittest.TestCase):
    def _main(self, argv: list[str]) -> int:
        sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "eval" / "relations"))
        import run_judges

        with mock.patch.object(run_judges, "load_chat_config", return_value=_chat_config()):
            return run_judges.main(argv)

    def _write(self, tmp: str, pairs: list[CandidatePair], guide: dict | None = None) -> tuple[Path, Path]:
        pairs_path = Path(tmp) / "pairs.jsonl"
        pairs_path.write_text("".join(p.model_dump_json() + "\n" for p in pairs), encoding="utf-8")
        guide_path = Path(tmp) / "guide.json"
        guide_path.write_text(json.dumps(guide or _guide(), ensure_ascii=False), encoding="utf-8")
        return pairs_path, guide_path

    def test_bplus_end_to_end_manifest_and_outputs(self) -> None:
        content = _good_payload_text([_entry(["R1"])])
        with tempfile.TemporaryDirectory() as tmp:
            pairs_path, guide_path = self._write(tmp, _pairs())
            out = Path(tmp) / "out"
            with mock.patch(
                "app.relations.llm.urllib_request.urlopen",
                return_value=_Response(_chat_response_payload(content=content)),
            ):
                code = self._main(["--system", "Bplus", "--pairs", str(pairs_path), "--guide", str(guide_path),
                                   "--out", str(out)])
            self.assertEqual(code, 0)
            rows = [json.loads(ln) for ln in (out / "judgments.jsonl").read_text(encoding="utf-8").splitlines()]
            self.assertEqual(rows[0]["system"], "Bplus")
            self.assertEqual(rows[0]["rule_refs"], ["R1"])
            ledger = [json.loads(ln) for ln in (out / "ledger.jsonl").read_text(encoding="utf-8").splitlines()]
            self.assertEqual({(r["system"], r["prompt_version"]) for r in ledger}, {("Bplus", "bplus_v1")})
            manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
            self.assertTrue(manifest["run_id"].startswith("Bplus"))
            keys = list(manifest["inputs"])
            self.assertTrue(any(k.endswith("bplus_v1.md") for k in keys))
            self.assertTrue(any(k.endswith("guide.json") and len(manifest["inputs"][k]) == 64 for k in keys))
            self.assertEqual(manifest["config"]["guide_rules"], 2)
            self.assertEqual(manifest["config"]["prompt_version"], "bplus_v1")

    def test_guide_required_for_bplus_and_forbidden_otherwise(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pairs_path, guide_path = self._write(tmp, _pairs())
            for argv in (
                ["--system", "Bplus", "--pairs", str(pairs_path)],
                ["--system", "B", "--pairs", str(pairs_path), "--guide", str(guide_path)],
                ["--system", "A1", "--pairs", str(pairs_path), "--guide", str(guide_path)],
            ):
                with self.assertRaises(SystemExit) as cm, mock.patch("sys.stderr"):
                    self._main(argv + ["--out", str(Path(tmp) / "o")])
                self.assertNotEqual(cm.exception.code, 0)
            self.assertFalse((Path(tmp) / "o").exists())

    def test_whole_note_dataset_and_bad_guide_exit_1(self) -> None:
        v1 = _pair(pair_id="p", new_note=_note("n1", title="甲"), candidate=_note("c1", title="乙"))
        with tempfile.TemporaryDirectory() as tmp:
            pairs_path, guide_path = self._write(tmp, [v1])
            out = Path(tmp) / "o1"
            self.assertEqual(self._main(["--system", "Bplus", "--pairs", str(pairs_path), "--guide",
                                         str(guide_path), "--out", str(out)]), 1)
            self.assertFalse(out.exists())
        bad = _guide()
        bad["rules"][0]["habit"] = "replace"
        with tempfile.TemporaryDirectory() as tmp:
            pairs_path, guide_path = self._write(tmp, _pairs(), bad)
            out = Path(tmp) / "o2"
            self.assertEqual(self._main(["--system", "Bplus", "--pairs", str(pairs_path), "--guide",
                                         str(guide_path), "--out", str(out)]), 1)
            self.assertFalse(out.exists())


# ---------------------------------------------------------------------------
# E3a: bplus_v2 (bplus_v1's prompt; recall reason names only the channels)
# ---------------------------------------------------------------------------

# sha256 of the whole request body the pre-E3a code (ca21607) sent from
# BJudge(system="Bplus", guide=_guide()) for e3a_pairs() with _chat_config().
PRE_E3A_BPLUS_V1_BODY_SHA256 = "e215033c920103c18b5ee3a824f535048e99247420ed6932766b09cf52379294"


class BplusV2Tests(unittest.TestCase):
    def test_bplus_v1_request_is_the_pre_e3a_bytes(self) -> None:
        """【测】旧版本号 bplus_v1 的请求体逐字节不变（默认版本，和显式写 bplus_v1 一样）。"""
        for judge in (BJudge(system="Bplus", guide=_guide()),
                      BJudge(system="Bplus", guide=_guide(), prompt_version="bplus_v1")):
            body, records = sent_requests(judge, e3a_pairs())
            self.assertEqual(sha256_of(body), PRE_E3A_BPLUS_V1_BODY_SHA256)
            self.assertEqual([r.prompt_version for r in records], ["bplus_v1"])

    def test_bplus_v2_differs_only_in_the_recall_reason_lines(self) -> None:
        """【测】bplus_v2：系统消息（提示词加规范）完全相同，用户消息只差“召回原因”那几行。"""
        old_body, _ = sent_requests(BJudge(system="Bplus", guide=_guide()), e3a_pairs())
        new_body, records = sent_requests(BJudge(system="Bplus", guide=_guide(), prompt_version="bplus_v2"), e3a_pairs())
        old, new = json.loads(old_body), json.loads(new_body)
        self.assertEqual(new["messages"][0], old["messages"][0])
        self.assertTrue(new["messages"][0]["content"].endswith(render_guide(_guide())))
        self.assertEqual(changed_user_lines(old_body, new_body), [(OLD_RECALL_LINE, NEW_RECALL_LINE)])
        self.assertEqual([(r.system, r.prompt_version) for r in records], [("Bplus", "bplus_v2")])

    def test_version_and_system_must_match(self) -> None:
        self.assertEqual(BJudge(system="Bplus", guide=_guide(), prompt_version="bplus_v2").prompt_version, "bplus_v2")
        for kwargs in ({"prompt_version": "bplus_v2"},
                       {"system": "Bplus", "guide": _guide(), "prompt_version": "b_v3"}):
            with self.assertRaises(ValueError, msg=kwargs):
                BJudge(**kwargs)

    def test_run_judges_bplus_v2_and_thinking_off(self) -> None:
        reply = _Response(_chat_response_payload(content=_good_payload_text([])))
        with tempfile.TemporaryDirectory() as tmp:
            pairs_path, guide_path = RunJudgesBplusCliTests._write(self, tmp, e3a_pairs())  # type: ignore[arg-type]
            base = ["--system", "Bplus", "--pairs", str(pairs_path), "--guide", str(guide_path)]
            out = Path(tmp) / "v2-off"
            with mock.patch("app.relations.llm.urllib_request.urlopen", return_value=reply) as m:
                code = RunJudgesBplusCliTests._main(self, [*base, "--out", str(out), "--prompt-version", "bplus_v2",  # type: ignore[arg-type]
                                                           "--thinking", "off"])
            self.assertEqual(code, 0)
            sent = json.loads(m.call_args.args[0].data)
            self.assertEqual(sent["thinking"], {"type": "disabled"})
            self.assertIn(NEW_RECALL_LINE, sent["messages"][1]["content"])
            config = json.loads((out / "manifest.json").read_text(encoding="utf-8"))["config"]
            self.assertEqual((config["prompt_version"], config["thinking"]), ("bplus_v2", "disabled"))
            with mock.patch("app.relations.llm.urllib_request.urlopen", return_value=reply) as m, \
                    mock.patch("sys.stderr"):
                code = RunJudgesBplusCliTests._main(self, [*base, "--out", str(Path(tmp) / "b3"),  # type: ignore[arg-type]
                                                           "--prompt-version", "b_v3"])
            self.assertEqual((code, m.call_count), (1, 0))


if __name__ == "__main__":
    unittest.main()
