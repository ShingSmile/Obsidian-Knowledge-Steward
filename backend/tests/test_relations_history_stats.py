"""E0b：修改历史统计（eval/relations/history_stats.py）。

临时 git 仓库里编造的提交（提交时间都固定，身份用环境变量给），手算如下（UTC，2026 年）：

    06-01 00:00  新增 a.md（单篇）
    06-01 00:20  改 a.md
    06-01 00:50  改 a.md
    06-02 00:00  新增 b.md
    06-02 12:00  新增 c.md
    06-02 13:00  b.md 纯改名为 b2.md（内容不变，不算被改）
    06-03 00:00  一次新增 12 篇 bulk/x01.md … x12.md（批量导入）
    06-03 01:00  改 bulk/x01.md
    06-04 00:00  改 a.md（新增后 3 天）
    06-04 01:00  新增 excl/z.md（排除目录）
    06-05 00:00  新增 d.md
    06-05 00:30  d.md 改名为 e.md 且内容有改动（算一次被改）
    06-10 00:00  改 c.md（新增后 8 天，超出 7 天）

不带 since、排除 excl：单篇新增 a b c d = 4 篇；24 小时内被改过：a（2 次）、d（1 次）= 2 篇；
平均 24 小时内再改 (2+1)/2 = 1.5，7 天内 (3+1)/2 = 2.0（a 的 06-04 那次在 7 天内）。
批量 12 篇，24 小时内被改过 x01 = 1 篇，平均 1.0 / 1.0。批量提交 1 个，新增 12 篇，全部新增 16 篇，最大一次 12 篇。
since = 06-02：a 不算；单篇 b c d = 3 篇，被改过 d = 1 篇，平均 1.0 / 1.0；批量同上；全部新增 15 篇。
"""
from __future__ import annotations

from contextlib import redirect_stdout
from datetime import datetime, timezone
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

_SCRIPT = Path(__file__).resolve().parents[2] / "eval" / "relations" / "history_stats.py"
_spec = importlib.util.spec_from_file_location("relations_history_stats_under_test", _SCRIPT)
hs = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = hs
_spec.loader.exec_module(hs)

from app.relations.timeline import build_lineage  # noqa: E402

BODY = "".join(f"第{i}行的编造内容，随便写点什么占位。\n" for i in range(30))


def _git(repo: Path, *args: str, date: str | None = None) -> None:
    env = dict(os.environ)
    env.update(
        GIT_AUTHOR_NAME="test", GIT_AUTHOR_EMAIL="test@example.com",
        GIT_COMMITTER_NAME="test", GIT_COMMITTER_EMAIL="test@example.com",
    )
    if date:
        env["GIT_AUTHOR_DATE"] = date
        env["GIT_COMMITTER_DATE"] = date
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, env=env)


def _commit(repo: Path, date: str, message: str) -> None:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", message, date=f"2026-{date}:00+0000")


def _write(repo: Path, rel: str, text: str) -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def build_repo(repo: Path) -> None:
    _git(repo, "init", "-q", "-b", "main")
    _write(repo, "a.md", "A\n" + BODY)
    _commit(repo, "06-01T00:00", "add a")
    _write(repo, "a.md", "A1\n" + BODY)
    _commit(repo, "06-01T00:20", "edit a")
    _write(repo, "a.md", "A2\n" + BODY)
    _commit(repo, "06-01T00:50", "edit a again")
    _write(repo, "b.md", "B-note\n" + BODY.replace("第", "乙"))
    _commit(repo, "06-02T00:00", "add b")
    _write(repo, "c.md", "C-note\n" + BODY.replace("第", "丙"))
    _commit(repo, "06-02T12:00", "add c")
    _git(repo, "mv", "b.md", "b2.md")
    _commit(repo, "06-02T13:00", "rename b")
    for i in range(1, 13):
        _write(repo, f"bulk/x{i:02d}.md", f"X{i:02d}\n" + BODY.replace("第", f"批{i}-"))
    _commit(repo, "06-03T00:00", "bulk import")
    _write(repo, "bulk/x01.md", "X01 changed\n" + BODY.replace("第", "批1-"))
    _commit(repo, "06-03T01:00", "edit x01")
    _write(repo, "a.md", "A3\n" + BODY)
    _commit(repo, "06-04T00:00", "edit a 3 days later")
    _write(repo, "excl/z.md", "Z\n" + BODY.replace("第", "丁"))
    _commit(repo, "06-04T01:00", "add excluded")
    _write(repo, "d.md", "D-note\n" + BODY.replace("第", "戊"))
    _commit(repo, "06-05T00:00", "add d")
    _git(repo, "mv", "d.md", "e.md")
    _write(repo, "e.md", "D-note renamed\n" + BODY.replace("第", "戊"))
    _commit(repo, "06-05T00:30", "rename d with edit")
    _write(repo, "c.md", "C-note late\n" + BODY.replace("第", "丙"))
    _commit(repo, "06-10T00:00", "edit c 8 days later")


class HistoryStatsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        cls.repo = Path(cls._tmp.name) / "vault"
        cls.repo.mkdir()
        build_repo(cls.repo)
        cls.lineages = build_lineage(cls.repo)

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmp.cleanup()

    def test_all_history_with_excluded_dir(self) -> None:
        r = hs.compute_stats(self.lineages, exclude_dirs=["excl"], since=None)
        self.assertEqual(r["excluded_notes"], 1)
        plain = r["plain"]
        self.assertEqual((plain["added"], plain["edited_24h"]), (4, 2))
        self.assertAlmostEqual(plain["mean_edits_24h"], 1.5)
        self.assertAlmostEqual(plain["mean_edits_7d"], 2.0)
        bulk_notes = r["bulk_notes_edit"]
        self.assertEqual((bulk_notes["added"], bulk_notes["edited_24h"]), (12, 1))
        self.assertAlmostEqual(bulk_notes["mean_edits_24h"], 1.0)
        self.assertAlmostEqual(bulk_notes["mean_edits_7d"], 1.0)
        self.assertEqual(
            r["bulk"], {"bulk_commits": 1, "bulk_notes": 12, "added": 16, "max_per_commit": 12}
        )

    def test_pure_rename_is_not_an_edit_but_rename_with_edit_is(self) -> None:
        by_first_path = {n.first_path: n for n in self.lineages.values()}
        self.assertEqual(len(by_first_path["b.md"].versions), 2)  # 改名也是一个版本
        self.assertEqual(hs.content_edit_times(by_first_path["b.md"]), [])
        self.assertEqual(len(hs.content_edit_times(by_first_path["d.md"])), 1)
        self.assertEqual(len(hs.content_edit_times(by_first_path["a.md"])), 3)

    def test_without_exclusion_the_excluded_note_counts_as_plain(self) -> None:
        r = hs.compute_stats(self.lineages, exclude_dirs=[], since=None)
        self.assertEqual(r["excluded_notes"], 0)
        self.assertEqual(r["plain"]["added"], 5)
        self.assertEqual(r["bulk"]["added"], 17)

    def test_since_keeps_only_later_additions(self) -> None:
        since = datetime(2026, 6, 2, tzinfo=timezone.utc)
        r = hs.compute_stats(self.lineages, exclude_dirs=["excl"], since=since)
        plain = r["plain"]
        self.assertEqual((plain["added"], plain["edited_24h"]), (3, 1))
        self.assertAlmostEqual(plain["mean_edits_24h"], 1.0)
        self.assertAlmostEqual(plain["mean_edits_7d"], 1.0)
        self.assertEqual(r["bulk_notes_edit"]["added"], 12)
        self.assertEqual(r["bulk"]["added"], 15)
        self.assertEqual(r["bulk"]["bulk_commits"], 1)

    def test_unobserved_counts_use_last_commit_time(self) -> None:
        # 最后一次提交 06-10 00:00；d 新增于 06-05 00:00，7 天窗口到 06-12，观察期不足 7 天；24 小时的都够
        r = hs.compute_stats(self.lineages, exclude_dirs=["excl"], since=None)
        self.assertEqual(r["plain"]["unobserved_24h"], 0)
        # 手算：单篇 a(06-01)、b(06-02 00:00 -> 06-09 00:00)、c(06-02 12:00 -> 06-09 12:00) 的 7 天窗口都不晚于 06-10，
        # 只有 d（06-05 -> 06-12）不足；批量的 12 篇 06-03 + 7 天 = 06-10 00:00，不晚于最后提交，够
        self.assertEqual(r["plain"]["unobserved_7d"], 1)
        self.assertEqual(r["bulk_notes_edit"]["unobserved_7d"], 0)

    def test_empty_repo_has_no_division_by_zero(self) -> None:
        r = hs.compute_stats({}, exclude_dirs=[], since=None)
        self.assertEqual(r["plain"]["added"], 0)
        self.assertIsNone(r["plain"]["mean_edits_24h"])
        lines = hs.render(r, "标题")
        self.assertTrue(any("没有数" in line for line in lines))


class CliTests(unittest.TestCase):
    def test_output_has_numbers_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "vault"
            repo.mkdir()
            build_repo(repo)
            config = Path(tmp) / "replay_config.json"
            config.write_text(json.dumps({"exclude_dirs": ["excl"]}), encoding="utf-8")
            buffer = io.StringIO()
            with redirect_stdout(buffer):
                code = hs.main(["--repo", str(repo), "--since", "2026-06-02", "--config", str(config)])
            text = buffer.getvalue()
        self.assertEqual(code, 0)
        self.assertIn("单篇或小批新增：新增 4 篇，24 小时内又被改过 2 / 4 = 50.00%", text)
        self.assertIn("平均 24 小时内再改 1.50 次，7 天内再改 2.00 次", text)
        self.assertIn("批量导入的提交 1 个", text)
        self.assertIn("全部新增 16 篇，最大的一次新增 12 篇", text)
        self.assertIn("二、2026-06-02 之后新增的", text)
        self.assertIn("单篇或小批新增：新增 3 篇，24 小时内又被改过 1 / 3 = 33.33%", text)
        for secret in ("a.md", "b2.md", "bulk", "excl", "x01", "note", tmp):
            self.assertNotIn(secret, text)


if __name__ == "__main__":
    unittest.main()
