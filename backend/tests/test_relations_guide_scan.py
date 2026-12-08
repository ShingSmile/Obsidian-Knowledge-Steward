"""Tests for T21a: the model-free history scan (backend/app/relations/guide/scan.py).

Every test builds its own throwaway git repository in a temp dir, with
made-up note names and text. There is no global git identity on this
machine, so each commit sets author/committer name, email and date through
``GIT_AUTHOR_*`` / ``GIT_COMMITTER_*`` (which also fixes the timestamps the
"days after the event" facts are measured in).
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from typing import Sequence
import unittest

from app.relations.guide import commit_before, event_texts, scan_history, split_sentences

UTC = timezone.utc
_CLI_PATH = Path(__file__).resolve().parents[2] / "eval" / "relations" / "guide_scan.py"
_LETTERS = "甲乙丙丁戊己庚辛壬癸子丑寅卯辰巳午未申酉戌亥"


def _s(tag: str, i: int) -> str:
    """One made-up sentence (about 22 characters, no digits), unique per (tag, i)."""
    return f"{tag}{_LETTERS[i]}号句子是编造的测试内容，只为凑够长度。"


def _many(tag: str, count: int, start: int = 0) -> list[str]:
    return [_s(tag, i) for i in range(start, start + count)]


def _body(sentences: Sequence[str], *, heading: str | None = None, extra: str = "") -> str:
    text = "".join(sentences) + "\n"
    if extra:
        text += "\n" + extra + "\n"
    return (f"## {heading}\n\n" + text) if heading else text


class _Repo:
    def __init__(self, root: Path) -> None:
        self.root = root
        root.mkdir(parents=True)
        self._git("init", "-q", "-b", "trunk")

    def _git(self, *args: str, when: str | None = None) -> str:
        env = dict(os.environ)
        if when is not None:
            env.update(
                GIT_AUTHOR_NAME="test",
                GIT_AUTHOR_EMAIL="test@example.com",
                GIT_COMMITTER_NAME="test",
                GIT_COMMITTER_EMAIL="test@example.com",
                GIT_AUTHOR_DATE=when,
                GIT_COMMITTER_DATE=when,
            )
        return subprocess.run(
            ["git", "-C", str(self.root), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
            env=env,
        ).stdout

    def write(self, path: str, content: str | bytes) -> None:
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            target.write_bytes(content)
        else:
            target.write_text(content, encoding="utf-8")
        self._git("add", path)

    def move(self, old: str, new: str) -> None:
        (self.root / new).parent.mkdir(parents=True, exist_ok=True)
        self._git("mv", old, new)

    def remove(self, path: str) -> None:
        self._git("rm", "-q", path)

    def commit(self, day: int, message: str = "c") -> str:
        when = f"2024-01-{day:02d}T12:00:00+00:00"
        self._git("commit", "-q", "--allow-empty", "-m", message, when=when)
        return self._git("rev-parse", "HEAD").strip()


class _TempRepoCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.repo = _Repo(Path(self._tmp.name) / "vault")


class SentenceSplitTests(unittest.TestCase):
    def test_splits_normalizes_and_drops_short_pieces(self) -> None:
        text = "第一句话在这里。第二句话  在\t这里！短句；\n  英文 sentence here. 3.5 stays whole?yes ![[x]] stays"
        self.assertEqual(
            split_sentences(text),
            {"第一句话在这里", "第二句话 在 这里", "英文 sentence here", "3.5 stays whole?yes ![[x]] stays"},
        )


class OverlapEventTests(_TempRepoCase):
    def test_threshold_and_minimum_shared_sentences(self) -> None:
        r = self.repo
        r.write("alpha/source.md", _body(_many("甲", 8), heading="小节"))
        r.commit(1)
        r.write("beta/half.md", _body(_many("甲", 4) + _many("乙", 4)))  # 4/8 = 0.5
        r.commit(2)
        r.write("beta/one.md", _body(_many("甲", 1, start=4) + _many("丙", 7)))  # 1 shared
        r.commit(3)
        r.write("beta/low.md", _body(_many("甲", 3, start=5) + _many("丁", 5)))  # 3/8 = 0.375
        until = r.commit(4)

        scan = scan_history(r.root, until=until)
        self.assertEqual([e.new_path for e in scan.events], ["beta/half.md"])
        event = scan.events[0]
        self.assertEqual(event.old_path, "alpha/source.md")
        self.assertEqual((event.new_folder, event.old_folder), ("beta", "alpha"))
        self.assertEqual(event.old_heading_path, "小节")
        self.assertEqual(event.new_heading_path, "")
        self.assertEqual((event.overlap, event.shared_sentences), (0.5, 4))
        self.assertEqual(event.new_added_at, datetime(2024, 1, 2, 12, tzinfo=UTC))
        self.assertEqual(event.old_added_at, datetime(2024, 1, 1, 12, tzinfo=UTC))
        self.assertFalse(event.numbers_differ)
        self.assertIs(event.old_absorbed_new, False)
        self.assertTrue(event.both_alive)

        # The thresholds are parameters.
        self.assertEqual(
            sorted(e.new_path for e in scan_history(r.root, until=until, min_overlap=0.3).events),
            ["beta/half.md", "beta/low.md"],
        )
        self.assertEqual(scan_history(r.root, until=until, min_shared=5).events, [])

    def test_one_long_shared_sentence_is_not_enough(self) -> None:
        r = self.repo
        long_sentence = "这是一个很长的编造句子没有任何断句符号" * 10
        r.write("a/old.md", _body([long_sentence]))
        r.commit(1)
        r.write("b/new.md", _body([long_sentence]))
        until = r.commit(2)
        self.assertEqual(scan_history(r.root, until=until).events, [])
        events = scan_history(r.root, until=until, min_shared=1).events
        self.assertEqual([(e.overlap, e.shared_sentences) for e in events], [(1.0, 1)])

    def test_rename_is_not_an_add_and_copy_is(self) -> None:
        r = self.repo
        content = _body(_many("甲", 8))
        r.write("a/note.md", content)
        r.commit(1)
        r.move("a/note.md", "b/note.md")
        r.commit(2)
        r.write("c/copy.md", content)
        until = r.commit(3)

        events = scan_history(r.root, until=until).events
        self.assertEqual([(e.new_path, e.old_path) for e in events], [("c/copy.md", "b/note.md")])
        # Fully contained: no sentence of the new section was missing from the old note.
        self.assertIsNone(events[0].old_absorbed_new)

    def test_same_commit_adds_are_not_old_and_ties_take_smallest_path(self) -> None:
        r = self.repo
        content = _body(_many("甲", 8))
        r.write("q/two.md", content)
        r.write("p/one.md", content)
        r.commit(1)
        r.write("r/three.md", content)
        until = r.commit(2)
        events = scan_history(r.root, until=until).events
        self.assertEqual([(e.new_path, e.old_path) for e in events], [("r/three.md", "p/one.md")])

    def test_numbers_differ(self) -> None:
        r = self.repo
        base = _many("甲", 8)
        r.write("a/old.md", _body(base + ["版本号是十二的那段说明 12 写在这里。"]))
        r.commit(1)
        r.write("b/same.md", _body(base[:7] + ["另一句话也提到了 12 这个数字。"]))
        r.write("c/other.md", _body(base[:7] + ["另一句话提到的是 13 这个数字。"]))
        until = r.commit(2)
        by_path = {e.new_path: e for e in scan_history(r.root, until=until).events}
        self.assertFalse(by_path["b/same.md"].numbers_differ)
        self.assertTrue(by_path["c/other.md"].numbers_differ)


class AfterwardsTests(_TempRepoCase):
    def _build(self) -> dict[str, str]:
        r = self.repo
        commits = {}
        old_sentences = _many("甲", 8)
        r.write("a/old.md", _body(old_sentences, heading="旧小节"))
        commits["old"] = r.commit(1)
        r.write("b/new.md", _body(_many("甲", 5) + _many("乙", 4), extra="参考 [[old]] 这一篇"))
        commits["event"] = r.commit(10)
        r.write("a/old.md", _body(old_sentences + _many("乙", 3), heading="旧小节"))
        commits["absorb"] = r.commit(12)
        r.write("a/old.md", _body(old_sentences + _many("乙", 3), heading="旧小节", extra="另见 [[new|新的那篇]]"))
        commits["link"] = r.commit(15)
        r.move("a/old.md", "a/old-renamed.md")  # same folder: not a move
        commits["rename"] = r.commit(18)
        r.move("a/old-renamed.md", "c/old-renamed.md")
        commits["move"] = r.commit(20)
        r.remove("b/new.md")
        commits["delete"] = r.commit(30)
        return commits

    def test_facts_after_the_event(self) -> None:
        commits = self._build()
        scan = scan_history(self.repo.root, until=commits["delete"])
        self.assertEqual(len(scan.events), 1)
        event = scan.events[0]
        self.assertEqual(event.commit, commits["event"])
        self.assertEqual((event.overlap, event.shared_sentences), (0.5, 5))
        self.assertTrue(event.new_links_old)
        self.assertIs(event.old_absorbed_new, True)
        self.assertEqual(event.old_absorbed_commit, commits["absorb"])
        self.assertEqual(event.old_links_new_days, 5.0)
        self.assertEqual(event.old_links_new_commit, commits["link"])
        self.assertEqual(event.old_moved_days, 10.0)
        self.assertEqual(event.new_deleted_days, 20.0)
        self.assertIsNone(event.old_deleted_days)
        self.assertFalse(event.both_alive)

        def blob_at(commit: str, path: str) -> str:
            return self.repo._git("rev-parse", f"{commit}:{path}").strip()

        self.assertEqual(event.new_blob, blob_at(commits["event"], "b/new.md"))
        self.assertEqual(event.old_blob, blob_at(commits["old"], "a/old.md"))
        self.assertEqual(event.old_absorbed_blob, blob_at(commits["absorb"], "a/old.md"))
        self.assertEqual(event.old_links_new_blob, blob_at(commits["link"], "a/old.md"))

    def test_cutoff_hides_later_commits(self) -> None:
        commits = self._build()
        scan = scan_history(self.repo.root, until=commits["event"])
        event = scan.events[0]
        self.assertIs(event.old_absorbed_new, False)
        self.assertIsNone(event.old_absorbed_commit)
        self.assertIsNone(event.old_links_new_days)
        self.assertIsNone(event.old_moved_days)
        self.assertIsNone(event.new_deleted_days)
        self.assertTrue(event.both_alive)
        self.assertEqual(scan.counts.commits_scanned, 2)
        self.assertEqual([f.folder for f in scan.folders], ["a", "b"])

        # A note added after the cutoff is not an event either.
        r = self.repo
        r.write("d/late.md", _body(_many("甲", 8)))
        late = r.commit(31)
        self.assertEqual(len(scan_history(r.root, until=late).events), 2)
        self.assertEqual(len(scan_history(r.root, until=commits["delete"]).events), 1)

        # --before: last first-parent commit strictly earlier than the date.
        self.assertEqual(commit_before(r.root, datetime(2024, 1, 11, tzinfo=UTC)), commits["event"])
        self.assertEqual(commit_before(r.root, datetime(2024, 1, 10, 12, tzinfo=UTC)), commits["old"])

    def test_link_present_before_the_new_note_is_not_gained(self) -> None:
        r = self.repo
        old_sentences = _many("甲", 8)
        r.write("a/old.md", _body(old_sentences, extra="待写 [[new]] 这一篇"))
        r.commit(1)
        r.write("b/new.md", _body(_many("甲", 6) + _many("乙", 2)))
        r.commit(2)
        r.write("a/old.md", _body(old_sentences + ["后来补的一句话，不涉及链接。"], extra="待写 [[new]] 这一篇"))
        until = r.commit(3)
        event = scan_history(r.root, until=until).events[0]
        self.assertIsNone(event.old_links_new_days)
        self.assertFalse(event.new_links_old)

    def test_event_texts_reads_sections_back_from_git_objects(self) -> None:
        commits = self._build()
        event = scan_history(self.repo.root, until=commits["delete"]).events[0]
        texts = event_texts(self.repo.root, event)
        self.assertEqual(texts["event_id"], event.event_id)
        self.assertIn(_s("乙", 0), texts["new_section"])
        self.assertIn(_s("甲", 7), texts["old_section"])
        self.assertNotIn(_s("乙", 0), texts["old_section"])
        self.assertIn(_s("乙", 0), texts["old_section_absorbed"])
        self.assertIn("[[new|新的那篇]]", texts["old_section_linked"])

        unchanged = scan_history(self.repo.root, until=commits["event"]).events[0]
        texts = event_texts(self.repo.root, unchanged)
        self.assertIsNone(texts["old_section_absorbed"])
        self.assertIsNone(texts["old_section_linked"])


class FolderAndSummaryTests(_TempRepoCase):
    def test_folder_overview(self) -> None:
        r = self.repo
        r.write("a/2024-01-01.md", "日记内容。\n")
        r.write("a/2024-01-02.md", "另一天的日记内容。\n")
        r.write("a/plain.md", "# 标题样例\n\n正文内容。\n")
        r.write("x/gone.md", "后来被删掉的笔记。\n")
        r.write(".hidden/h.md", "隐藏目录里的笔记。\n")
        r.write("tpl/t.md", "排除目录里的笔记。\n")
        r.write("top.md", "根目录的笔记。\n")
        r.commit(1)
        r.write("a/plain.md", "# 标题样例\n\n正文内容，改过一次。\n")
        r.commit(2)
        r.move("a/2024-01-02.md", "b/20240102.md")
        r.commit(3)
        r.move("a/plain.md", "a/plain2.md")
        r.commit(4)
        r.remove("x/gone.md")
        r.commit(5)
        for day in range(6, 12):
            r.write(f"many/n{day:02d}.md", f"第{day}篇。\n")
            r.commit(day)
        until = r.commit(12)

        scan = scan_history(r.root, until=until, exclude_dirs=["tpl/"])
        folders = {f.folder: f for f in scan.folders}
        self.assertEqual(sorted(folders), ["", "a", "b", "many"])
        a = folders["a"]
        self.assertEqual(
            (a.notes, a.added, a.modified, a.renamed_in, a.renamed_out, a.deleted), (2, 3, 1, 0, 1, 0)
        )
        self.assertEqual(a.date_named_ratio, 0.5)
        self.assertEqual(a.title_samples, ["2024-01-01", "标题样例"])
        b = folders["b"]
        self.assertEqual((b.notes, b.added, b.renamed_in, b.date_named_ratio), (1, 0, 1, 1.0))
        self.assertEqual(folders["many"].title_samples, ["n11", "n10", "n09", "n08", "n07"])
        self.assertEqual(folders[""].notes, 1)
        self.assertEqual(scan.counts.notes_at_cutoff, 2 + 1 + 6 + 1)
        self.assertEqual(scan.counts.folders_at_cutoff, 4)
        self.assertEqual(scan.counts.notes_added, 5 + 6)  # .hidden and tpl are not counted

    def test_summary_groups_and_lookup(self) -> None:
        r = self.repo
        content = _body(_many("甲", 8))
        r.write("src/one.md", content)
        r.commit(1)
        r.write("dst/two.md", _body(_many("甲", 5) + ["这里写了 2024 年的一个数字。"] + _many("乙", 2)))
        r.commit(2)
        r.write("dst/three.md", content)
        r.commit(3)
        r.write("src/four.md", content)
        r.commit(4)
        r.remove("dst/three.md")
        until = r.commit(5)

        scan = scan_history(r.root, until=until)
        rows = [
            (g.new_folder, g.old_folder, g.events, g.numbers_differ, g.new_deleted, g.both_alive)
            for g in scan.summary()
        ]
        # src/four.md ties between src/one.md and dst/three.md: the smaller path wins.
        self.assertEqual(rows, [("dst", "src", 2, 1, 1, 1), ("src", "dst", 1, 0, 0, 0)])
        group = scan.events_for("dst", "src")
        self.assertEqual([e.new_path for e in group], ["dst/two.md", "dst/three.md"])
        self.assertEqual(len(scan.events_for("dst", "src", limit=1)), 1)
        self.assertEqual(scan.events_for("src", "src"), [])
        four = scan.events_for("src", "dst")[0]
        self.assertEqual((four.old_path, four.old_deleted_days, four.both_alive), ("dst/three.md", 1.0, False))
        self.assertEqual(scan.event_by_id(group[1].event_id), group[1])
        self.assertEqual(len({e.event_id for e in scan.events}), len(scan.events))
        self.assertIsNone(scan.event_by_id("ev_missing"))


class RobustnessAndOutputTests(_TempRepoCase):
    def test_unreadable_blob_is_skipped_and_counted(self) -> None:
        r = self.repo
        r.write("a/old.md", _body(_many("甲", 8)))
        r.write("a/bad.md", b"\xff\xfe\x00 not utf-8 \xc3\x28")
        r.commit(1)
        r.write("b/new.md", _body(_many("甲", 8)))
        until = r.commit(2)
        scan = scan_history(r.root, until=until)
        self.assertEqual(scan.counts.unreadable_blobs, 1)
        self.assertEqual(len(scan.events), 1)

    def test_json_is_deterministic_with_fixed_key_order(self) -> None:
        r = self.repo
        r.write("a/old.md", _body(_many("甲", 8)))
        r.commit(1)
        r.write("b/new.md", _body(_many("甲", 6) + _many("乙", 2)))
        until = r.commit(2)
        first = scan_history(r.root, until=until).to_json()
        second = scan_history(r.root, until=until).to_json()
        self.assertEqual(first, second)
        data = json.loads(first)
        self.assertEqual(list(data), ["until_commit", "until_time", "params", "counts", "folders", "summary", "events"])
        self.assertEqual(list(data["events"][0])[:3], ["event_id", "commit", "new_path"])

    def test_cli_writes_scan_json_prints_counts_only_and_leaves_repo_untouched(self) -> None:
        r = self.repo
        r.write("alpha/source-note.md", _body(_many("甲", 8)))
        r.commit(1)
        r.write("beta/copied-note.md", _body(_many("甲", 6) + _many("乙", 2)))
        r.commit(2)
        r.write("gamma/later-note.md", _body(_many("甲", 8)))
        r.commit(20)
        head_before = r._git("rev-parse", "HEAD")
        out = Path(self._tmp.name) / "out"
        config = Path(self._tmp.name) / "config.json"
        config.write_text(json.dumps({"exclude_dirs": ["gamma"]}), encoding="utf-8")

        result = subprocess.run(
            [sys.executable, str(_CLI_PATH), "--repo", str(r.root), "--before", "2024-01-10",
             "--config", str(config), "--out", str(out)],
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads((out / "scan.json").read_text(encoding="utf-8"))
        self.assertEqual(data["counts"]["events"], 1)
        self.assertIn(data["until_commit"][:8], result.stdout)
        for private in ("alpha", "beta", "gamma", "source-note", "copied-note", "甲", "编造"):
            self.assertNotIn(private, result.stdout)
        self.assertEqual(r._git("rev-parse", "HEAD"), head_before)
        self.assertEqual(r._git("status", "--porcelain"), "")


if __name__ == "__main__":
    unittest.main()
