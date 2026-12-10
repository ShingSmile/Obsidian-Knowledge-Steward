"""Tests for E3b0: the live guide files (approve / load) and the vault_guide CLI.

Everything is made up. The model is faked at the HTTP layer (mocked ``urlopen``),
as in test_relations_guide_extract.py; git repos are throwaway temp dirs.
"""
from __future__ import annotations

import contextlib
import copy
import importlib.util
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from app.config import Settings
from app.relations.guide.live import (
    active_guide_path,
    approve_rules,
    draft_dir,
    guide_dir,
    load_active_guide,
    replace_draft,
)
from app.relations.guide.schema import render_guide, validate_guide
from tests.test_relations_guide_extract import _build_repo, _rule, _Script, _step
from tests.test_relations_guide_scan import _Repo

CLI_PATH = Path(__file__).resolve().parents[2] / "eval" / "writeback" / "vault_guide.py"
ENV = {"KS_RELATION_BASE_URL": "https://example.invalid", "KS_RELATION_MODEL": "deepseek-flash",
       "KS_RELATION_API_KEY": "sk-test", "KS_RELATION_PROVIDER": "deepseek"}


def _load_cli():
    spec = importlib.util.spec_from_file_location("_e3b0_vault_guide", CLI_PATH)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _draft_guide() -> dict:
    def rule(rule_id: str, habit: str) -> dict:
        return {"id": rule_id, "about": "duplicate", "new_scope": "copy", "old_scope": "src", "habit": habit,
                "statement": f"说明 {rule_id}。", "evidence": {"events": 4, "consistent": 3, "examples": ["ev_0"]}}

    return {
        "vault": {"until_commit": "abc", "commits_scanned": 5, "notes": 7},
        "kinds": [{"scope": "copy", "role": "抄来的"}, {"scope": "src", "role": "原始资料"}],
        "rules": [rule("R1", "keep_both"), rule("R2", "merge")],
    }


def _put_draft(live_dir: Path, guide: dict) -> None:
    draft = draft_dir(live_dir)
    draft.mkdir(parents=True, exist_ok=True)
    (draft / "guide.json").write_text(json.dumps(guide, ensure_ascii=False), encoding="utf-8")


class _LiveCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.live = self.tmp / "live"


class ApproveRulesTests(_LiveCase):
    def test_one_of_two_rules(self) -> None:
        draft = _draft_guide()
        _put_draft(self.live, draft)
        result = approve_rules(self.live, ["R2"])
        self.assertIsNotNone(result)
        active = load_active_guide(self.live)
        self.assertEqual(active, result)
        validate_guide(active)
        self.assertEqual([r["id"] for r in active["rules"]], ["R2"])
        self.assertEqual(active["rules"][0], draft["rules"][1])  # copied as is, id kept
        self.assertEqual(active["kinds"], draft["kinds"])
        self.assertEqual(active["vault"], draft["vault"])
        self.assertEqual(active_guide_path(self.live).with_suffix(".md").read_text(encoding="utf-8"),
                         render_guide(active))
        self.assertEqual(sorted(p.name for p in guide_dir(self.live).iterdir()), ["draft", "guide.json", "guide.md"])

    def test_unknown_id_raises_and_writes_nothing(self) -> None:
        _put_draft(self.live, _draft_guide())
        with self.assertRaises(ValueError):
            approve_rules(self.live, ["R1", "R9"])
        self.assertFalse(active_guide_path(self.live).exists())
        approve_rules(self.live, ["R1"])
        before = active_guide_path(self.live).read_bytes()
        with self.assertRaises(ValueError):
            approve_rules(self.live, ["R2", "nope"])
        self.assertEqual(active_guide_path(self.live).read_bytes(), before)

    def test_no_draft_raises(self) -> None:
        with self.assertRaises(ValueError):
            approve_rules(self.live, ["R1"])

    def test_empty_list_removes_the_active_guide(self) -> None:
        _put_draft(self.live, _draft_guide())
        approve_rules(self.live, ["R1", "R2"])
        self.assertIsNotNone(load_active_guide(self.live))
        self.assertIsNone(approve_rules(self.live, []))
        self.assertIsNone(load_active_guide(self.live))
        self.assertFalse(active_guide_path(self.live).with_suffix(".md").exists())
        self.assertIsNone(approve_rules(self.live, []))  # nothing to remove: still fine

    def test_a_new_draft_leaves_the_active_guide_alone(self) -> None:
        _put_draft(self.live, _draft_guide())
        approve_rules(self.live, ["R1"])
        before = active_guide_path(self.live).read_bytes()
        newer = self.tmp / "new_draft"
        newer.mkdir()
        other = copy.deepcopy(_draft_guide())
        other["rules"] = [other["rules"][1]]
        other["vault"]["until_commit"] = "def"
        (newer / "guide.json").write_text(json.dumps(other), encoding="utf-8")
        replace_draft(self.live, newer)
        self.assertEqual(json.loads((draft_dir(self.live) / "guide.json").read_text(encoding="utf-8")), other)
        self.assertFalse(newer.exists())
        self.assertFalse((guide_dir(self.live) / "draft.old").exists())
        self.assertEqual(active_guide_path(self.live).read_bytes(), before)


class LoadActiveGuideTests(_LiveCase):
    def test_missing_is_none(self) -> None:
        self.assertIsNone(load_active_guide(self.live))
        _put_draft(self.live, _draft_guide())  # a draft alone is never an active guide
        self.assertIsNone(load_active_guide(self.live))

    def test_broken_file_raises(self) -> None:
        path = active_guide_path(self.live)
        path.parent.mkdir(parents=True)
        path.write_text("{半截", encoding="utf-8")
        with self.assertRaises(ValueError):
            load_active_guide(self.live)
        path.write_text(json.dumps({"vault": {}, "kinds": [], "rules": []}), encoding="utf-8")
        with self.assertRaises(ValueError):
            load_active_guide(self.live)


class CliTests(_LiveCase):
    def setUp(self) -> None:
        super().setUp()
        self.vault = _build_repo(self.tmp / "vault").root
        self.module = _load_cli()
        self.settings = Settings(vault_dir=self.vault, relation_live_dir=self.live)

    def run_cli(self, *argv: str, replies: list[str] | None = None, env: dict | None = None):
        script = _Script(replies or [])
        out, err = io.StringIO(), io.StringIO()
        with mock.patch("app.relations.llm.urllib_request.urlopen", side_effect=script), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = self.module.main(list(argv), settings=self.settings, env=ENV if env is None else env)
        return code, out.getvalue(), err.getvalue(), script

    def _ledger(self) -> list[dict]:
        path = guide_dir(self.live) / "ledger.jsonl"
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]

    def _good_replies(self) -> list[str]:
        return [
            _step("overview", {}),
            _step("events", {"new_folder": "copy", "old_folder": "src", "limit": 5}),
            _step("finish", {
                "kinds": [{"scope": "copy", "role": "从别处抄来的笔记"}],
                "rules": [_rule(habit="merge")],
            }),
        ]

    def test_extract_writes_the_draft_and_leaves_the_active_guide(self) -> None:
        _put_draft(self.live, _draft_guide())
        approve_rules(self.live, ["R1"])
        active_before = active_guide_path(self.live).read_bytes()
        code, out, err, script = self.run_cli("extract", replies=self._good_replies())
        self.assertEqual(code, 0, err)
        self.assertEqual(len(script.requests), 3)
        draft = draft_dir(self.live)
        self.assertEqual(sorted(p.name for p in draft.iterdir()),
                         ["guide.json", "guide.md", "scan.json", "trace.jsonl"])
        guide = validate_guide(json.loads((draft / "guide.json").read_text(encoding="utf-8")))
        self.assertEqual([r["id"] for r in guide["rules"]], ["R1"])
        self.assertEqual((draft / "guide.md").read_text(encoding="utf-8"), render_guide(guide))
        self.assertEqual(len(self._ledger()), 3)
        self.assertEqual(active_guide_path(self.live).read_bytes(), active_before)
        self.assertEqual(sorted(p.name for p in guide_dir(self.live).iterdir()), ["draft", "guide.json", "guide.md", "ledger.jsonl"])
        for needle in ("# 知识库规范", "规则编号: R1", "模型调用: 3 次", "费用:", "approve R1"):
            self.assertIn(needle, out)
        self.assertEqual(sorted(p.name for p in self.vault.iterdir() if not p.name.startswith(".")), ["copy", "src"])
        self.assertFalse((self.vault / "guide").exists())

    def test_not_a_git_repo_exits_nonzero_without_calling_the_model(self) -> None:
        plain = self.tmp / "plain"
        plain.mkdir()
        (plain / "a.md").write_text("x", encoding="utf-8")
        self.settings = Settings(vault_dir=plain, relation_live_dir=self.live)
        code, _, err, script = self.run_cli("extract", replies=self._good_replies())
        self.assertNotEqual(code, 0)
        self.assertIn("没有 git 历史", err)
        self.assertEqual(script.requests, [])
        self.assertFalse(self.live.exists())

    def test_repo_without_commits_and_subdirectory_of_a_repo_are_refused(self) -> None:
        empty = _Repo(self.tmp / "empty")
        self.settings = Settings(vault_dir=empty.root, relation_live_dir=self.live)
        code, _, err, script = self.run_cli("extract")
        self.assertNotEqual(code, 0)
        self.assertIn("没有 git 历史", err)
        self.settings = Settings(vault_dir=self.vault / "copy", relation_live_dir=self.live)
        code, _, err, script = self.run_cli("extract")
        self.assertNotEqual(code, 0)
        self.assertIn("顶层", err)
        self.assertEqual(script.requests, [])

    def test_missing_model_config_exits_1_without_a_call(self) -> None:
        code, _, err, script = self.run_cli("extract", env={})
        self.assertEqual(code, 1)
        self.assertIn("KS_RELATION_BASE_URL", err)
        self.assertEqual(script.requests, [])
        self.assertFalse(draft_dir(self.live).exists())

    def test_failed_extraction_keeps_the_old_draft(self) -> None:
        old = _draft_guide()
        _put_draft(self.live, old)
        code, out, _, script = self.run_cli("extract", replies=["坏的"] * 12)
        self.assertEqual(code, 2)
        self.assertEqual(len(script.requests), 12)
        self.assertIn("没有成功", out)
        self.assertIn("费用:", out)
        self.assertEqual(json.loads((draft_dir(self.live) / "guide.json").read_text(encoding="utf-8")), old)
        self.assertEqual([p.name for p in draft_dir(self.live).iterdir()], ["guide.json"])
        self.assertEqual(sorted(p.name for p in guide_dir(self.live).iterdir()), ["draft", "ledger.jsonl"])  # no temp dir
        self.assertEqual(len(self._ledger()), 12)  # the failed run's calls are kept

    def test_ledger_is_append_only_and_cost_is_per_run(self) -> None:
        _, out1, _, _ = self.run_cli("extract", replies=self._good_replies())
        first = self._ledger()
        self.assertEqual(len(first), 3)
        _, out2, _, _ = self.run_cli("extract", replies=self._good_replies()[-1:])
        rows = self._ledger()
        self.assertEqual(len(rows), 4)
        self.assertEqual(rows[:3], first)
        self.assertEqual(len({r["run_id"] for r in rows}), 2)
        self.assertIn("模型调用: 3 次", out1)
        self.assertIn("模型调用: 1 次", out2)
        approve_rules(self.live, [])
        self.assertEqual(len(self._ledger()), 4)  # approve --none leaves it alone

    def test_approve_and_show(self) -> None:
        code, out, _, _ = self.run_cli("show")
        self.assertEqual(code, 0)
        self.assertIn("现在没有生效的规范", out)
        self.assertIn("没有草稿", out)
        _put_draft(self.live, _draft_guide())
        code, _, err, _ = self.run_cli("approve", "R7")
        self.assertEqual(code, 1)
        self.assertIn("R7", err)
        code, out, _, _ = self.run_cli("approve", "R1")
        self.assertEqual((code, "现在生效的规则: R1" in out), (0, True))
        code, out, _, _ = self.run_cli("show")
        self.assertIn("### R1", out)
        self.assertIn("还没同意的规则: R2", out)
        code, out, _, _ = self.run_cli("approve", "--all")
        self.assertIn("现在生效的规则: R1 R2", out)
        code, out, _, _ = self.run_cli("approve", "--none")
        self.assertEqual(code, 0)
        self.assertIsNone(load_active_guide(self.live))
        with self.assertRaises(SystemExit):
            self.run_cli("approve")  # needs ids, --all or --none


if __name__ == "__main__":
    unittest.main()
