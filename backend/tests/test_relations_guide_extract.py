"""Tests for T21b: the guide format, evidence, extraction actions, CLI and scorer.

All fixtures are made up. Git repositories are throwaway temp dirs built with
the helpers of test_relations_guide_scan.py; the model is faked at the HTTP
layer (mocked ``urlopen``), so the real ``chat()`` and ledger code run.
"""
from __future__ import annotations

import contextlib
from datetime import datetime, timezone
import importlib.util
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from app.relations.guide.extract import (
    PROMPT_PATH,
    build_guide,
    build_tools,
    check_proposal,
    extract_guide,
    fill_evidence,
    supports,
    vault_facts,
)
from app.relations.guide.scan import (
    FolderOverview,
    HistoryScan,
    OverlapEvent,
    ScanCounts,
    ScanParams,
    scan_history,
)
from app.relations.guide.schema import load_guide, render_guide, validate_guide
from app.relations.judges import single_call
from tests.test_relations_guide_scan import _body, _many, _Repo
from tests.test_relations_judges import _chat_config, _chat_response_payload, _ctx, _Response

UTC = timezone.utc
EVAL_DIR = Path(__file__).resolve().parents[2] / "eval" / "relations"
T0 = datetime(2024, 1, 1, tzinfo=UTC)


def _load_script(name: str):
    spec = importlib.util.spec_from_file_location(f"_t21b_{name}", EVAL_DIR / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _event(event_id: str = "ev_1", new_folder: str = "copy", old_folder: str = "src", **facts) -> OverlapEvent:
    values = dict(
        event_id=event_id, commit="c" * 40,
        new_path=f"{new_folder}/n.md", new_folder=new_folder, new_heading_path="", new_section_index=0,
        new_blob="b" * 40, new_added_at=T0,
        old_path=f"{old_folder}/o.md", old_folder=old_folder, old_heading_path="", old_section_index=0,
        old_blob="d" * 40, old_added_at=T0,
        overlap=0.8, shared_sentences=4, numbers_differ=False,
        new_deleted_days=None, old_deleted_days=None,
        old_absorbed_new=False, old_absorbed_commit=None, old_absorbed_blob=None, old_absorbed_section_index=None,
        old_links_new_days=None, old_links_new_commit=None, old_links_new_blob=None, old_links_new_section_index=None,
        new_links_old=False, old_moved_days=None, both_alive=True,
    )
    values.update(facts)
    return OverlapEvent(**values)


def _scan(events: list[OverlapEvent], folders: list[str] = ("copy", "src")) -> HistoryScan:
    return HistoryScan(
        until_commit="f" * 40,
        until_time=T0,
        params=ScanParams(min_overlap=0.5, min_shared=2, min_section_body_chars=150, min_sentence_chars=6,
                          absorb_min_fraction=0.5, exclude_dirs=[]),
        counts=ScanCounts(commits_scanned=9, commits_with_note_changes=9, notes_at_cutoff=len(folders) * 3,
                          folders_at_cutoff=len(folders), notes_added=6, notes_added_with_eligible_sections=6,
                          events=len(events), unreadable_blobs=0, unparsable_notes=0),
        folders=[
            FolderOverview(folder=name, notes=3 + i, added=3, modified=0, renamed_in=0, renamed_out=0, deleted=0,
                           date_named_ratio=0.0, title_samples=[f"{name} 标题"])
            for i, name in enumerate(folders)
        ],
        events=events,
    )


def _guide() -> dict:
    return {
        "vault": {"until_commit": "abc", "commits_scanned": 3, "notes": 2},
        "kinds": [{"scope": "copy", "role": "抄来的"}],
        "rules": [{"id": "R1", "about": "duplicate", "new_scope": "copy", "old_scope": "src", "habit": "keep_both",
                   "statement": "两份都留。", "evidence": {"events": 2, "consistent": 1, "examples": ["ev_1"]}}],
    }


def _rule(about: str = "duplicate", habit: str = "keep_both", new_scope: str = "copy", old_scope: str = "src", **extra):
    return {"about": about, "new_scope": new_scope, "old_scope": old_scope, "habit": habit,
            "statement": "一句给人看的话。", **extra}


# ---------------------------------------------------------------------------
# Format: one validator / renderer, shared with B+
# ---------------------------------------------------------------------------


class SchemaTests(unittest.TestCase):
    def test_single_call_uses_the_schema_module(self) -> None:
        from app.relations.guide import schema

        self.assertIs(single_call.validate_guide, schema.validate_guide)
        self.assertIs(single_call.load_guide, schema.load_guide)
        self.assertIs(single_call.render_guide, schema.render_guide)
        self.assertIs(single_call._folder_in_scope, schema.folder_in_scope)

    def test_about_habit_combinations(self) -> None:
        for about, habit in (("duplicate", "keep_both"), ("duplicate", "merge"),
                             ("new_version", "keep_both"), ("new_version", "replace")):
            guide = _guide()
            guide["rules"][0].update(about=about, habit=habit)
            validate_guide(guide)
        for about, habit in (("duplicate", "replace"), ("new_version", "merge"), ("other", "keep_both")):
            guide = _guide()
            guide["rules"][0].update(about=about, habit=habit)
            with self.assertRaises(ValueError):
                validate_guide(guide)
            with tempfile.TemporaryDirectory() as tmp:  # rejected on read, too
                path = Path(tmp) / "guide.json"
                path.write_text(json.dumps(guide), encoding="utf-8")
                with self.assertRaises(ValueError):
                    load_guide(path)

    def test_vault_and_examples_are_required(self) -> None:
        for broken in (
            lambda g: g.pop("vault"),
            lambda g: g["vault"].pop("until_commit"),
            lambda g: g["vault"].update(notes="2"),
            lambda g: g["vault"].update(commits_scanned=True),
            lambda g: g["rules"][0]["evidence"].pop("examples"),
            lambda g: g["rules"][0]["evidence"].update(examples=[1]),
            lambda g: g["rules"][0]["evidence"].update(examples="ev_1"),
        ):
            guide = _guide()
            broken(guide)
            with self.assertRaises(ValueError):
                validate_guide(guide)

    def test_folder_in_scope_is_whole_component_prefix(self) -> None:
        from app.relations.guide.schema import folder_in_scope

        self.assertTrue(folder_in_scope("a/b/c", "a/b"))
        self.assertTrue(folder_in_scope("a/b", "/a/b/"))
        self.assertTrue(folder_in_scope("anything", ""))
        self.assertFalse(folder_in_scope("a/bc", "a/b"))
        self.assertFalse(folder_in_scope("a", "a/b"))


# ---------------------------------------------------------------------------
# Evidence: counted by the program
# ---------------------------------------------------------------------------


class SupportsTests(unittest.TestCase):
    def test_duplicate_keep_both(self) -> None:
        self.assertTrue(supports(_event(), "duplicate", "keep_both"))
        self.assertTrue(supports(_event(old_absorbed_new=None), "duplicate", "keep_both"))
        self.assertFalse(supports(_event(old_absorbed_new=True), "duplicate", "keep_both"))
        self.assertFalse(supports(_event(new_deleted_days=2.0, both_alive=False), "duplicate", "keep_both"))

    def test_duplicate_merge(self) -> None:
        self.assertTrue(supports(_event(new_deleted_days=1.0, both_alive=False), "duplicate", "merge"))
        self.assertTrue(supports(_event(old_deleted_days=1.0, both_alive=False), "duplicate", "merge"))
        self.assertTrue(supports(_event(old_absorbed_new=True), "duplicate", "merge"))
        self.assertFalse(supports(_event(), "duplicate", "merge"))

    def test_new_version_replace(self) -> None:
        self.assertTrue(supports(_event(old_links_new_days=3.0), "new_version", "replace"))
        self.assertTrue(supports(_event(old_deleted_days=3.0, both_alive=False), "new_version", "replace"))
        self.assertFalse(
            supports(_event(old_deleted_days=3.0, new_deleted_days=4.0, both_alive=False), "new_version", "replace")
        )
        self.assertFalse(supports(_event(), "new_version", "replace"))

    def test_new_version_keep_both(self) -> None:
        self.assertTrue(supports(_event(numbers_differ=True), "new_version", "keep_both"))
        self.assertFalse(supports(_event(old_links_new_days=3.0), "new_version", "keep_both"))
        self.assertFalse(supports(_event(old_deleted_days=3.0, both_alive=False), "new_version", "keep_both"))

    def test_a_move_is_evidence_of_nothing(self) -> None:
        moved = _event(old_moved_days=2.0)
        self.assertFalse(supports(moved, "duplicate", "merge"))
        self.assertFalse(supports(moved, "new_version", "replace"))
        # It does not count against "keep both" either: the pair is still there.
        self.assertEqual(supports(moved, "duplicate", "keep_both"), supports(_event(), "duplicate", "keep_both"))

    def test_unknown_combination_raises(self) -> None:
        with self.assertRaises(ValueError):
            supports(_event(), "duplicate", "replace")


class FillEvidenceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.scan = _scan([
            _event("ev_a"),
            _event("ev_b", new_folder="copy/sub"),
            _event("ev_c", new_deleted_days=1.0, both_alive=False),
            _event("ev_d"),
            _event("ev_e"),
            _event("ev_x", new_folder="other", old_folder="src"),
            _event("ev_y", new_folder="copyist", old_folder="src"),
        ])

    def test_counts_come_from_the_scan_not_the_model(self) -> None:
        proposed = [_rule(new_scope="/copy/", evidence={"events": 99, "consistent": 99, "examples": ["made_up"]},
                          id="R9")]
        rules, dropped = fill_evidence(proposed, self.scan)
        self.assertEqual(dropped, 0)
        self.assertEqual(len(rules), 1)
        rule = rules[0]
        self.assertEqual(rule["id"], "R1")
        self.assertEqual(rule["new_scope"], "copy")
        # copy and copy/sub are in range; "copyist" and "other" are not.
        self.assertEqual(rule["evidence"], {"events": 5, "consistent": 4, "examples": ["ev_a", "ev_b", "ev_d"]})

    def test_rules_without_a_consistent_event_are_dropped_and_counted(self) -> None:
        proposed = [
            _rule(habit="merge"),  # ev_c supports it
            _rule(about="new_version", habit="replace"),  # nothing supports it
            _rule(new_scope="nowhere"),  # no event in range
            _rule(new_scope="other"),
        ]
        rules, dropped = fill_evidence(proposed, self.scan)
        self.assertEqual(dropped, 2)
        self.assertEqual([(r["id"], r["habit"], r["new_scope"]) for r in rules],
                         [("R1", "merge", "copy"), ("R2", "keep_both", "other")])
        self.assertEqual(rules[0]["evidence"], {"events": 5, "consistent": 1, "examples": ["ev_c"]})
        self.assertEqual(rules[1]["evidence"], {"events": 1, "consistent": 1, "examples": ["ev_x"]})

    def test_build_guide_validates_and_cleans(self) -> None:
        proposal = {"kinds": [{"scope": "copy/", "role": " 抄来的 "}], "rules": [_rule(), _rule(habit="merge")]}
        guide, dropped = build_guide(proposal, self.scan)
        self.assertEqual(dropped, 0)
        self.assertEqual(guide["vault"], {"until_commit": "f" * 40, "commits_scanned": 9, "notes": 6})
        self.assertEqual(guide["kinds"], [{"scope": "copy", "role": "抄来的"}])
        self.assertEqual([r["id"] for r in guide["rules"]], ["R1", "R2"])
        self.assertIs(validate_guide(guide), guide)

    def test_check_proposal(self) -> None:
        vault = vault_facts(self.scan)
        check_proposal({"kinds": [], "rules": []}, vault)
        for bad in (
            {"rules": []},
            {"kinds": [], "rules": "x"},
            {"kinds": [], "rules": ["x"]},
            {"kinds": [], "rules": [_rule(habit="replace")]},
            {"kinds": [], "rules": [{k: v for k, v in _rule().items() if k != "old_scope"}]},
            {"kinds": [], "rules": [_rule(statement="  ")]},
            {"kinds": [{"scope": "copy"}], "rules": []},
        ):
            with self.assertRaises(ValueError, msg=bad):
                check_proposal(bad, vault)


# ---------------------------------------------------------------------------
# The read-only actions
# ---------------------------------------------------------------------------


class ToolTests(unittest.TestCase):
    def setUp(self) -> None:
        events = [_event(f"ev_{i}", new_folder="copy/sub" if i % 2 else "copy") for i in range(7)]
        events.append(_event("ev_n", new_folder="notes/day", old_folder="src/deep", numbers_differ=True))
        self.tools = build_tools(_scan(events, folders=["copy", "copy/sub", "notes/day", "src", "src/deep"]), "/none")

    def test_overview_lists_folders_largest_first(self) -> None:
        overview = self.tools["overview"]()
        self.assertEqual(overview["events"], 8)
        self.assertEqual([f["folder"] for f in overview["folders"]][0], "src/deep")
        self.assertEqual(set(overview["folders"][0]), set(FolderOverview.model_fields))

    def test_overlap_summary_by_depth(self) -> None:
        rows = self.tools["overlap_summary"]()
        self.assertEqual([(r["new_folder"], r["old_folder"], r["events"]) for r in rows],
                         [("copy", "src", 7), ("notes", "src", 1)])
        self.assertEqual(rows[1]["numbers_differ"], 1)
        rows = self.tools["overlap_summary"](depth=2)
        self.assertEqual([(r["new_folder"], r["old_folder"], r["events"]) for r in rows],
                         [("copy", "src", 4), ("copy/sub", "src", 3), ("notes/day", "src/deep", 1)])
        with self.assertRaises(ValueError):
            self.tools["overlap_summary"](depth=0)

    def test_events_by_folder_prefix_at_most_five(self) -> None:
        result = self.tools["events"]("copy", "src", limit=50)
        self.assertEqual((result["total"], result["shown"]), (7, 5))
        self.assertEqual(result["events"][0]["event_id"], "ev_0")
        self.assertIn("both_alive", result["events"][0])
        self.assertEqual(self.tools["events"]("copy/sub", "src", limit=2)["shown"], 2)
        self.assertEqual(self.tools["events"]("notes", "src")["total"], 1)
        with self.assertRaises(ValueError):
            self.tools["events"]("copy", "src", limit=0)

    def test_read_event_unknown_id(self) -> None:
        with self.assertRaises(ValueError):
            self.tools["read_event"]("ev_missing")


# ---------------------------------------------------------------------------
# A real (made-up) repository, the extraction and the CLI
# ---------------------------------------------------------------------------


def _build_repo(root: Path) -> _Repo:
    """Two events from copy/ to src/: one kept both, one whose new note was deleted."""
    r = _Repo(root)
    r.write("src/first.md", _body(_many("甲", 8), heading="第一节"))
    r.write("src/second.md", _body(_many("丙", 8), heading="第二节"))
    r.commit(1)
    r.write("copy/kept.md", _body(_many("甲", 6) + _many("乙", 2), heading="抄来的"))
    r.commit(2)
    r.write("copy/gone.md", _body(_many("丙", 6) + _many("丁", 2), heading="又抄一份"))
    r.commit(3)
    r.remove("copy/gone.md")
    r.commit(5)
    return r


class _Script:
    def __init__(self, replies: list[str]) -> None:
        self.replies = list(replies)
        self.requests: list[dict] = []

    def __call__(self, request, timeout=None):  # noqa: ANN001
        self.requests.append(json.loads(request.data.decode("utf-8")))
        return _Response(_chat_response_payload(content=self.replies.pop(0)))


def _step(action: str, args: dict) -> str:
    return json.dumps({"thought": "看一看", "action": action, "args": args}, ensure_ascii=False)


class RepoTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.repo = _build_repo(self.tmp / "vault")
        self.scan = scan_history(self.repo.root, until="HEAD")

    def test_read_event_returns_both_sections(self) -> None:
        self.assertEqual(len(self.scan.events), 2)
        event = self.scan.events[0]
        result = build_tools(self.scan, self.repo.root)["read_event"](event.event_id)
        self.assertEqual((result["new_path"], result["old_path"]), ("copy/kept.md", "src/first.md"))
        extra_sentence = _many("乙", 1)[0]
        self.assertIn(extra_sentence, result["new_section"])
        self.assertNotIn(extra_sentence, result["old_section"])
        self.assertIn(_many("甲", 1)[0], result["old_section"])
        self.assertIsNone(result["old_section_after_linking"])

    def test_no_events_means_no_model_call_and_no_rules(self) -> None:
        empty = _Repo(self.tmp / "empty")
        empty.write("a/one.md", _body(_many("甲", 8)))
        empty.commit(1)
        scan = scan_history(empty.root, until="HEAD")
        self.assertEqual(scan.events, [])
        ctx = _ctx(str(self.tmp / "out0"), chat_config=_chat_config())
        with mock.patch("app.relations.llm.urllib_request.urlopen") as urlopen:
            extraction = extract_guide(scan, empty.root, ctx)
        urlopen.assert_not_called()
        self.assertIsNone(extraction.agent)
        self.assertEqual(extraction.guide["rules"], [])
        self.assertIs(validate_guide(extraction.guide), extraction.guide)

    def _run_cli(self, replies: list[str], out: Path, *extra: str) -> tuple[int, str, _Script]:
        module = _load_script("extract_guide")
        script = _Script(replies)
        env = {"KS_RELATION_BASE_URL": "https://example.invalid", "KS_RELATION_MODEL": "deepseek-flash",
               "KS_RELATION_API_KEY": "sk-test", "KS_RELATION_PROVIDER": "deepseek"}
        stdout = io.StringIO()
        with mock.patch.dict(os.environ, env), \
                mock.patch("app.relations.llm.urllib_request.urlopen", side_effect=script), \
                contextlib.redirect_stdout(stdout):
            code = module.main(["--repo", str(self.repo.root), "--until", "HEAD", "--out", str(out), *extra])
        return code, stdout.getvalue(), script

    def test_cli_end_to_end_with_a_scripted_model(self) -> None:
        kept, gone = self.scan.events
        replies = [
            _step("overview", {}),
            _step("overlap_summary", {"depth": 1}),
            _step("events", {"new_folder": "copy", "old_folder": "src", "limit": 5}),
            _step("read_event", {"event_id": gone.event_id}),
            _step("finish", {
                "kinds": [{"scope": "copy", "role": "从别处抄来的笔记"}, {"scope": "src", "role": "原始资料"}],
                "rules": [
                    {**_rule(habit="merge"), "evidence": {"events": 50, "consistent": 50, "examples": []}},
                    _rule(about="new_version", habit="replace"),  # nothing supports it: dropped
                ],
            }),
        ]
        out = self.tmp / "out"
        code, stdout, script = self._run_cli(replies, out)
        self.assertEqual(code, 0, stdout)
        self.assertEqual(len(script.requests), 5)
        # The system message is the prompt file, verbatim.
        self.assertEqual(script.requests[0]["messages"][0]["content"], PROMPT_PATH.read_text(encoding="utf-8"))

        guide = load_guide(out / "guide.json")
        self.assertEqual(guide["rules"], [{
            "id": "R1", "about": "duplicate", "new_scope": "copy", "old_scope": "src", "habit": "merge",
            "statement": "一句给人看的话。",
            "evidence": {"events": 2, "consistent": 1, "examples": [gone.event_id]},
        }])
        self.assertEqual(guide["vault"]["until_commit"], self.scan.until_commit)
        # guide.md is exactly what B+ would append to its system message.
        self.assertEqual((out / "guide.md").read_text(encoding="utf-8"), render_guide(guide))
        self.assertIn("历史里这样的情况 2 次，1 次如此", render_guide(guide))

        ledger = [json.loads(line) for line in (out / "ledger.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(ledger), 5)
        self.assertEqual({row["system"] for row in ledger}, {"guide"})
        self.assertEqual({row["prompt_version"] for row in ledger}, {"guide_v1"})
        trace = [json.loads(line) for line in (out / "trace.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual([t["action"] for t in trace],
                         ["overview", "overlap_summary", "events", "read_event", "finish"])
        self.assertEqual([t["status"] for t in trace], ["ok"] * 4 + ["finished"])

        manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
        self.assertTrue(any(k.endswith("guide_v1.md") and len(v) == 64 for k, v in manifest["inputs"].items()))
        self.assertTrue(any(k.endswith("scan.json") and len(v) == 64 for k, v in manifest["inputs"].items()))
        self.assertEqual(manifest["config"]["stop_reason"], "finished")
        self.assertEqual((manifest["config"]["rules_proposed"], manifest["config"]["rules_dropped"]), (2, 1))
        for needle in ("步数: 5", "模型调用: 5 次", "token: 输入 250", "费用:", "提出 2 条", "丢掉 1 条", "留下 1 条"):
            self.assertIn(needle, stdout)
        self.assertNotIn("copy", stdout)  # counts only

    def test_cli_reuses_a_scan_of_the_same_cutoff_and_refuses_a_used_out_dir(self) -> None:
        scan_path = self.tmp / "scan.json"
        scan_path.write_text(self.scan.to_json(), encoding="utf-8")
        out = self.tmp / "out2"
        code, _, _ = self._run_cli([_step("finish", {"kinds": [], "rules": []})], out, "--scan", str(scan_path))
        self.assertEqual(code, 0)
        self.assertFalse((out / "scan.json").exists())
        self.assertEqual(load_guide(out / "guide.json")["rules"], [])
        with contextlib.redirect_stderr(io.StringIO()):
            code, _, _ = self._run_cli([], out)  # out is not empty now
            self.assertEqual(code, 1)
            # A scan of another cutoff is refused.
            other = self.repo._git("rev-parse", "HEAD~1").strip()
            module = _load_script("extract_guide")
            code = module.main(["--repo", str(self.repo.root), "--until", other, "--scan", str(scan_path),
                                "--out", str(self.tmp / "out3")])
            self.assertEqual(code, 1)
            self.assertFalse((self.tmp / "out3").exists())

    def test_cli_without_a_result_exits_2_and_writes_no_guide(self) -> None:
        out = self.tmp / "out5"
        code, stdout, _ = self._run_cli(["坏的"] * 12, out)
        self.assertEqual(code, 2)
        self.assertFalse((out / "guide.json").exists())
        self.assertIn("结束原因: budget", stdout)
        self.assertEqual(len((out / "trace.jsonl").read_text(encoding="utf-8").splitlines()), 12)


# ---------------------------------------------------------------------------
# Scorer
# ---------------------------------------------------------------------------


class ScoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.module = _load_script("score_guide")

    def _guide(self, rules: list[dict]) -> dict:
        full = [{**rule, "id": f"R{i}", "evidence": {"events": 1, "consistent": 1, "examples": []}}
                for i, rule in enumerate(rules, start=1)]
        return validate_guide({"vault": {"until_commit": "x", "commits_scanned": 1, "notes": 1},
                               "kinds": [], "rules": full})

    def test_match_needs_same_about_habit_and_scopes_modulo_slashes(self) -> None:
        planted = [{"about": "duplicate", "new_scope": "copy/", "old_scope": "/src", "habit": "merge", "slot": "D1"}]
        for rule, recovered in (
            (_rule(habit="merge"), 1),
            (_rule(habit="merge", new_scope="/copy/", old_scope="src/"), 1),
            (_rule(habit="keep_both"), 0),
            (_rule(about="new_version", habit="keep_both"), 0),
            (_rule(habit="merge", new_scope="copy/sub"), 0),
        ):
            self.assertEqual(self.module.score(self._guide([rule]), planted)["recovered"], recovered, rule)

    def test_recovered_reversed_extra(self) -> None:
        planted = [
            {"about": "duplicate", "new_scope": "a", "old_scope": "b", "habit": "keep_both"},
            {"about": "duplicate", "new_scope": "c", "old_scope": "b", "habit": "merge"},
            {"about": "new_version", "new_scope": "d", "old_scope": "d", "habit": "replace"},
        ]
        guide = self._guide([
            _rule(new_scope="a", old_scope="b", habit="keep_both"),  # recovered
            _rule(new_scope="c", old_scope="b", habit="keep_both"),  # reversed
            _rule(about="new_version", new_scope="e", old_scope="e", habit="replace"),  # extra
            _rule(new_scope="d", old_scope="d", habit="keep_both"),  # extra: about differs
        ])
        result = self.module.score(guide, planted)
        self.assertEqual((result["recovered"], result["planted"]), (1, 3))
        self.assertEqual(result["reversed_rules"], ["R2"])
        self.assertEqual(result["extra_rules"], ["R3", "R4"])

        with tempfile.TemporaryDirectory() as tmp:
            guide_path, planted_path = Path(tmp) / "guide.json", Path(tmp) / "planted.json"
            guide_path.write_text(json.dumps(guide, ensure_ascii=False), encoding="utf-8")
            planted_path.write_text(json.dumps(planted), encoding="utf-8")
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                code = self.module.main(["--guide", str(guide_path), "--planted", str(planted_path)])
            self.assertEqual(code, 0)
            text = stdout.getvalue()
            for needle in ("找回: 1/3", "判反: 1 条", "多出: 2 条"):
                self.assertIn(needle, text)

    def test_planted_file_forms(self) -> None:
        entry = {"slot": "D1", "about": "duplicate", "new_scope": "a", "old_scope": "b", "habit": "merge"}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "planted.json"
            for good in ([entry], {"vault_id": "v", "seed": 1, "rules": [entry]}):
                path.write_text(json.dumps(good), encoding="utf-8")
                self.assertEqual(self.module.load_planted(path), [entry])
            for bad in ({"items": [entry]}, [{**entry, "habit": None}], "x"):
                path.write_text(json.dumps(bad), encoding="utf-8")
                with self.assertRaises(ValueError):
                    self.module.load_planted(path)


if __name__ == "__main__":
    unittest.main()
