"""Tests for T19: ``app.relations.revision`` + ``eval/relations/build_revision_pairs.py``.

Every repository here is a throwaway git repo in a temp directory with
made-up content; the vectorizer is a deterministic offline fake (no network).
``KS_REPLAY_DIR`` points into the temp dir because ``parse_new_note_stable``
writes its parse file under ``shared_dir()``.

Covers each item the card marks 【测】: excluded / dot directory, bulk commit,
the 24-hour creation window, the body threshold, the two-sided change rule,
one revision per (file, heading path), at most two sections per (commit,
file), the copy-name rule (same in both directions), dropping both directions
when the designated section is not in the top 3, and the dev/test cut.
Plus ``file_at``, the self-check and the CLI (freeze, refuse, ``--check``,
clone restored).
"""
from __future__ import annotations

import contextlib
from datetime import datetime, timedelta, timezone
import importlib.util
import io
import json
import os
from pathlib import Path
import random
import subprocess
import tempfile
import unittest
from unittest import mock

from app.relations import revision
from app.relations.contracts import CandidatePair, LabelRecord, Relation
from app.relations.jsonl import append_jsonl, read_jsonl
from app.relations.ledger import Ledger
from app.relations.snapshot import CachedEmbedder, EmbedCache, EmbeddingConfig
from app.relations.timeline import PoolEntry, build_lineage, file_at
from app.retrieval.embeddings import EmbeddingBatchResult

UTC = timezone.utc
_REPO_ROOT = Path(__file__).resolve().parents[2]
_CLI_PATH = _REPO_ROOT / "eval" / "relations" / "build_revision_pairs.py"
_WINDOW = (datetime(2025, 12, 1, tzinfo=UTC), datetime(2026, 11, 27, tzinfo=UTC))
_SEED = 7


def _load_cli_module() -> object:
    spec = importlib.util.spec_from_file_location("relations_build_revision_pairs_cli", _CLI_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"unable to load CLI module from {_CLI_PATH}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# ---------------------------------------------------------------------------
# git + content helpers (each relation test file keeps its own)
# ---------------------------------------------------------------------------


def _run_git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, encoding="utf-8", check=True
    ).stdout


def _init_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _run_git(repo, "init", "-q", "-b", "trunk")


def _write(repo: Path, rel_path: str, content: str) -> None:
    target = repo / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")


def _commit(repo: Path, when: str) -> str:
    env = dict(os.environ)
    env.update(
        GIT_AUTHOR_NAME="test",
        GIT_AUTHOR_EMAIL="test@example.com",
        GIT_COMMITTER_NAME="test",
        GIT_COMMITTER_EMAIL="test@example.com",
        GIT_AUTHOR_DATE=when,
        GIT_COMMITTER_DATE=when,
    )
    _run_git(repo, "add", "-A")
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-q", "-m", "c"], capture_output=True, text=True, check=True, env=env
    )
    return _run_git(repo, "rev-parse", "HEAD").strip()


def _lines(tag: str, count: int = 18) -> list[str]:
    """``count`` distinct made-up lines (each 17+ characters)."""
    return [f"{tag}第{index}行，这是编造的测试内容。" for index in range(count)]


def _note(title: str | None, sections: list[tuple[str, list[str]]], preamble: list[str] | None = None) -> str:
    parts: list[str] = []
    if preamble:
        parts.append("\n".join(preamble) + "\n")
    if title:
        parts.append(f"# {title}\n")
    for heading, lines in sections:
        parts.append(f"## {heading}\n\n" + "\n".join(lines) + "\n")
    return "\n".join(parts)


def _two_sided(lines: list[str], marker: str) -> list[str]:
    """Rewrite one line (each side then has a line the other lacks)."""
    changed = list(lines)
    changed[3] = f"{marker}改写后的一行，内容和原来不同。"
    return changed


def _appended(lines: list[str], marker: str) -> list[str]:
    return [*lines, f"{marker}追加在最后的一行，只多不少。"]


# ---------------------------------------------------------------------------
# Fake vectorizer (same per-character bucket formula as test_relations_pairs.py)
# ---------------------------------------------------------------------------

_FAKE_MODEL = "fake-model"


def _fake_embed_vector(text: str) -> list[float]:
    buckets = [1.0, 1.0, 1.0, 1.0]
    for index, char in enumerate(text):
        buckets[index % 4] += (ord(char) % 13) + 1
    return buckets


def _fake_embed_texts(texts, *, settings, provider_targets):  # noqa: ANN001 - test double
    texts = list(texts)
    return EmbeddingBatchResult(
        embeddings=[_fake_embed_vector(text) for text in texts],
        provider_key="relation_embed",
        provider_name="fake-provider",
        model_name=_FAKE_MODEL,
        usage={"prompt_tokens": sum(len(text) for text in texts) or 1},
    )


def _embedding_config() -> EmbeddingConfig:
    return EmbeddingConfig(provider="fake-provider", base_url="https://fake.example/v1", api_key="k", model=_FAKE_MODEL)


class _TempReplayDir(unittest.TestCase):
    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory()
        self.addCleanup(self._temp.cleanup)
        self.temp_dir = Path(self._temp.name)
        patch = mock.patch.dict(os.environ, {"KS_REPLAY_DIR": str(self.temp_dir / "replay")}, clear=False)
        patch.start()
        self.addCleanup(patch.stop)


# ---------------------------------------------------------------------------
# file_at
# ---------------------------------------------------------------------------


class FileAtTests(_TempReplayDir):
    def test_reads_the_file_as_it_was_in_each_commit(self) -> None:
        repo = self.temp_dir / "repo"
        _init_repo(repo)
        _write(repo, "dir/a b.md", "first\n")
        first = _commit(repo, "2026-01-01T00:00:00+00:00")
        _write(repo, "dir/a b.md", "second\n")
        second = _commit(repo, "2026-01-02T00:00:00+00:00")
        self.assertEqual(file_at(repo, first, "dir/a b.md"), "first\n")
        self.assertEqual(file_at(repo, second, "dir/a b.md"), "second\n")

    def test_missing_path_directory_and_prefix_give_none(self) -> None:
        repo = self.temp_dir / "repo"
        _init_repo(repo)
        _write(repo, "dir/note.md", "x\n")
        commit = _commit(repo, "2026-01-01T00:00:00+00:00")
        self.assertIsNone(file_at(repo, commit, "dir/other.md"))
        self.assertIsNone(file_at(repo, commit, "dir"))
        self.assertIsNone(file_at(repo, commit, "dir/note"))
        self.assertIsNone(file_at(repo, commit, "dir/*.md"))

    def test_unknown_commit_raises(self) -> None:
        repo = self.temp_dir / "repo"
        _init_repo(repo)
        _write(repo, "a.md", "x\n")
        _commit(repo, "2026-01-01T00:00:00+00:00")
        with self.assertRaises(subprocess.CalledProcessError):
            file_at(repo, "f" * 40, "a.md")


# ---------------------------------------------------------------------------
# find_revisions: every filter on one repo
# ---------------------------------------------------------------------------


class FindRevisionsTests(_TempReplayDir):
    """One repo, one file per rule. Expected verdicts:

    - Topic: 甲 rewritten (kept); 乙 only appended (one-sided); 丙 untouched.
    - Append: 子 only appended (one-sided).
    - Short: its only section is under 150 body characters (short body).
    - 模板/Tpl and .hidden/Dot: edited in excluded / dot directories.
    - Repeat: 寅 rewritten twice in two commits (one revision kept).
    - Three: 卯 辰 巳 rewritten in one commit (two kept).
    - Dup: two sections share one heading path (skipped, counted).
    - Preamble: only the text before the first heading changes (skipped).
    - Fresh: edited one hour after it was added (creation window).
    - BulkTarget: edited in a commit changing 11 .md files (bulk).
    - TenTarget: edited in a commit changing exactly 10 .md files (kept).
    - Topic is then renamed with an edit (a rename is not scanned), and
      Append is edited after the window ends (not scanned).
    """

    def setUp(self) -> None:
        super().setUp()
        self.repo = self.temp_dir / "repo"
        _init_repo(self.repo)
        self.base = {
            "甲节": _lines("甲节"), "乙节": _lines("乙节"), "丙节": _lines("丙节"),
            "子节": _lines("子节"), "寅节": _lines("寅节"),
            "卯节": _lines("卯节"), "辰节": _lines("辰节"), "巳节": _lines("巳节"),
            "记录一": _lines("记录一"), "记录二": _lines("记录二"),
        }
        b = self.base
        files = {
            "Topic.md": _note("主题笔记", [("甲节", b["甲节"]), ("乙节", b["乙节"]), ("丙节", b["丙节"])]),
            "Append.md": _note("追加笔记", [("子节", b["子节"])]),
            "Short.md": _note("短笔记", [("短节", _lines("短节", 5))]),
            "模板/Tpl.md": _note("模板笔记", [("模板节", _lines("模板节"))]),
            ".hidden/Dot.md": _note("隐藏笔记", [("隐藏节", _lines("隐藏节"))]),
            "Repeat.md": _note("重复修改", [("寅节", b["寅节"])]),
            "Three.md": _note("三节笔记", [("卯节", b["卯节"]), ("辰节", b["辰节"]), ("巳节", b["巳节"])]),
            "Dup.md": _note("同名小标题", [("记录", b["记录一"]), ("记录", b["记录二"])]),
            "Preamble.md": _note(None, [("正文节", _lines("正文节"))], preamble=_lines("前言")),
            "Fresh.md": _note("新写的", [("初稿节", _lines("初稿节"))]),
            "BulkTarget.md": _note("批量目标", [("批量节", _lines("批量节"))]),
            "TenTarget.md": _note("十个目标", [("十个节", _lines("十个节"))]),
        }
        for path, content in files.items():
            _write(self.repo, path, content)
        _commit(self.repo, "2026-01-01T00:00:00+00:00")

        _write(self.repo, "Fresh.md", _note("新写的", [("初稿节", _two_sided(_lines("初稿节"), "初稿"))]))
        _commit(self.repo, "2026-01-01T01:00:00+00:00")

        _write(self.repo, "Topic.md", _note("主题笔记", [
            ("甲节", _two_sided(b["甲节"], "甲")), ("乙节", _appended(b["乙节"], "乙")), ("丙节", b["丙节"]),
        ]))
        _write(self.repo, "Append.md", _note("追加笔记", [("子节", _appended(b["子节"], "子"))]))
        short = _lines("短节", 5)
        short[2] = "短节改写的一行。"
        _write(self.repo, "Short.md", _note("短笔记", [("短节", short)]))
        _write(self.repo, "Repeat.md", _note("重复修改", [("寅节", _two_sided(b["寅节"], "寅一"))]))
        self.commit_a = _commit(self.repo, "2026-01-05T00:00:00+00:00")

        _write(self.repo, "模板/Tpl.md", _note("模板笔记", [("模板节", _two_sided(_lines("模板节"), "模板"))]))
        _write(self.repo, ".hidden/Dot.md", _note("隐藏笔记", [("隐藏节", _two_sided(_lines("隐藏节"), "隐藏"))]))
        _write(self.repo, "Three.md", _note("三节笔记", [
            ("卯节", _two_sided(b["卯节"], "卯")), ("辰节", _two_sided(b["辰节"], "辰")),
            ("巳节", _two_sided(b["巳节"], "巳")),
        ]))
        _write(self.repo, "Dup.md", _note("同名小标题", [("记录", _two_sided(b["记录一"], "记录")), ("记录", b["记录二"])]))
        _write(self.repo, "Preamble.md", _note(None, [("正文节", _lines("正文节"))], preamble=_two_sided(_lines("前言"), "前言")))
        self.commit_b = _commit(self.repo, "2026-01-06T00:00:00+00:00")

        repeat_second = _two_sided(b["寅节"], "寅一")
        repeat_second[8] = "寅二又改写的一行，第二次修改。"
        _write(self.repo, "Repeat.md", _note("重复修改", [("寅节", repeat_second)]))
        self.commit_c = _commit(self.repo, "2026-01-07T00:00:00+00:00")

        _write(self.repo, "BulkTarget.md", _note("批量目标", [("批量节", _two_sided(_lines("批量节"), "批量"))]))
        for index in range(10):
            _write(self.repo, f"导入/导入{index}.md", f"# 导入{index}\n\n导入的内容{index}。\n")
        _commit(self.repo, "2026-01-08T00:00:00+00:00")

        _write(self.repo, "TenTarget.md", _note("十个目标", [("十个节", _two_sided(_lines("十个节"), "十个"))]))
        for index in range(9):
            _write(self.repo, f"另一批/文件{index}.md", f"# 文件{index}\n\n另一批的内容{index}。\n")
        self.commit_e = _commit(self.repo, "2026-01-09T00:00:00+00:00")

        topic_text = (self.repo / "Topic.md").read_text(encoding="utf-8")
        (self.repo / "Topic.md").unlink()
        _write(self.repo, "Topic2.md", topic_text.replace("甲改写后", "甲再改写后"))
        _commit(self.repo, "2026-01-10T00:00:00+00:00")

        _write(self.repo, "Append.md", _note("追加笔记", [("子节", _two_sided(b["子节"], "窗口外"))]))
        _commit(self.repo, "2026-12-05T00:00:00+00:00")

        self.lineages = build_lineage(self.repo)
        self.key = {lineage.first_path: key for key, lineage in self.lineages.items()}

    def _scan(self, seed: int = _SEED) -> revision.RevisionScan:
        return revision.find_revisions(
            self.repo,
            self.lineages,
            window_start=_WINDOW[0],
            window_end=_WINDOW[1],
            exclude_dirs=["模板/"],
            seed=seed,
            max_sections_per_note=2,
        )

    def test_counts_for_every_filter(self) -> None:
        counts = self._scan().counts
        self.assertEqual(counts["modifications_in_window"], 13)
        self.assertEqual(counts["removed_excluded_dir"], 2)
        self.assertEqual(counts["removed_bulk_commit"], 1)
        self.assertEqual(counts["removed_creation_window"], 1)
        self.assertEqual(counts["modifications_kept"], 9)
        self.assertEqual(counts["skipped_no_heading_path"], 1)
        self.assertEqual(counts["skipped_duplicate_heading_path"], 1)
        self.assertEqual(counts["skipped_duplicate_heading_path_pseudo"], 0)
        self.assertEqual(counts["changed_sections"], 10)
        self.assertEqual(counts["removed_short_body"], 1)
        self.assertEqual(counts["removed_one_sided"], 2)
        self.assertEqual(counts["removed_repeat_revision"], 1)
        self.assertEqual(counts["removed_per_note_cap"], 1)
        self.assertEqual(counts["sections_kept"], 5)

    def test_kept_sections_are_the_expected_ones(self) -> None:
        kept = {(self._path_of(r.note_key), r.heading_path.split(" > ")[-1]) for r in self._scan().revisions}
        self.assertIn(("Topic.md", "甲节"), kept)
        self.assertIn(("Repeat.md", "寅节"), kept)
        self.assertIn(("TenTarget.md", "十个节"), kept)
        self.assertEqual(sum(1 for path, _h in kept if path == "Three.md"), 2)
        self.assertEqual(len(kept), 5)
        for excluded in ("模板/Tpl.md", ".hidden/Dot.md", "BulkTarget.md", "Fresh.md", "Short.md", "Append.md",
                         "Dup.md", "Preamble.md"):
            self.assertNotIn(excluded, {path for path, _h in kept})

    def test_revision_fields(self) -> None:
        topic = next(r for r in self._scan().revisions if self._path_of(r.note_key) == "Topic.md")
        self.assertEqual(topic.path, "Topic.md")
        self.assertEqual(topic.commit, self.commit_a)
        self.assertEqual(topic.parent, _run_git(self.repo, "rev-parse", f"{self.commit_a}^1").strip())
        self.assertEqual(topic.commit_time, datetime(2026, 1, 5, tzinfo=UTC))
        self.assertEqual(topic.heading_path, "主题笔记 > 甲节")
        self.assertIn(self.base["甲节"][3], topic.early_text)
        self.assertNotIn(self.base["甲节"][3], topic.late_text)
        self.assertIn("甲改写后的一行", topic.late_text)

    def test_two_sided_rule(self) -> None:
        self.assertTrue(revision.has_two_sided_change("a\nb\nc", "a\nB\nc"))
        self.assertFalse(revision.has_two_sided_change("a\nb", "a\nb\nc"))  # appended only
        self.assertFalse(revision.has_two_sided_change("a\nb\nc", "a\nc"))  # deleted only
        self.assertFalse(revision.has_two_sided_change("a\n  b  \n", "a\nb\n\n"))  # whitespace only

    def test_one_revision_per_section_is_a_seeded_draw(self) -> None:
        def repeat_commit(seed: int) -> str:
            return next(r.commit for r in self._scan(seed).revisions if self._path_of(r.note_key) == "Repeat.md")

        self.assertEqual(repeat_commit(_SEED), repeat_commit(_SEED))
        picks = {repeat_commit(seed) for seed in range(12)}
        self.assertEqual(picks, {self.commit_a, self.commit_c})

    def test_per_note_cap_keeps_two_in_document_order(self) -> None:
        three = [r for r in self._scan().revisions if self._path_of(r.note_key) == "Three.md"]
        self.assertEqual(len(three), 2)
        self.assertEqual([r.position for r in three], sorted(r.position for r in three))
        expected = sorted(random.Random(f"{_SEED}:{self.commit_b}:{self.key['Three.md']}").sample(range(3), 2))
        self.assertEqual([r.position for r in three], expected)

    def test_output_is_sorted_by_commit_time_then_document_order(self) -> None:
        revisions = self._scan().revisions
        self.assertEqual(revisions, sorted(revisions, key=lambda r: (r.commit_time, r.commit, r.note_key, r.position)))

    def _path_of(self, note_key: str) -> str:
        return self.lineages[note_key].first_path


# ---------------------------------------------------------------------------
# Naming, keys, split, size cap
# ---------------------------------------------------------------------------


def _revision(day: int, *, note_key: str = "n_x", position: int = 0) -> revision.Revision:
    return revision.Revision(
        note_key=note_key, path="a.md", commit=f"{day:040d}", parent=f"{day - 1:040d}",
        commit_time=datetime(2026, 1, day, tzinfo=UTC), heading_path=f"h{position}",
        early_text="e", late_text="l", position=position,
    )


class NamingSplitAndCapTests(unittest.TestCase):
    def test_copy_path_adds_one_then_counts_up(self) -> None:
        self.assertEqual(revision.copy_path("dir/Note.md", lambda p: False), "dir/Note 1.md")
        self.assertEqual(revision.copy_path("Note.md", lambda p: False), "Note 1.md")
        taken = {"dir/Note 1.md", "dir/Note 2.md"}
        self.assertEqual(revision.copy_path("dir/Note.md", taken.__contains__), "dir/Note 3.md")

    def test_is_copy_path(self) -> None:
        self.assertTrue(revision.is_copy_path("dir/Note 1.md", "dir/Note.md"))
        self.assertTrue(revision.is_copy_path("dir/Note 12.md", "dir/Note.md"))
        self.assertFalse(revision.is_copy_path("other/Note 1.md", "dir/Note.md"))
        self.assertFalse(revision.is_copy_path("dir/Note.md", "dir/Note.md"))
        self.assertFalse(revision.is_copy_path("dir/Note 0.md", "dir/Note.md"))
        self.assertFalse(revision.is_copy_path("dir/Notes 1.md", "dir/Note.md"))

    def test_note_key_is_recomputable_and_differs_by_direction(self) -> None:
        update = revision.revision_note_key("n_abc", "c" * 40, "update")
        self.assertEqual(update, revision.revision_note_key("n_abc", "c" * 40, "update"))
        self.assertNotEqual(update, revision.revision_note_key("n_abc", "c" * 40, "stale"))
        self.assertTrue(update.startswith("rev_"))

    def test_split_cut_is_inclusive_for_dev(self) -> None:
        cutoff = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)
        self.assertEqual(revision.split_of(cutoff, cutoff), "dev")
        self.assertEqual(revision.split_of(cutoff + timedelta(seconds=1), cutoff), "test")
        self.assertEqual(revision.split_of(cutoff - timedelta(days=30), cutoff), "dev")

    def test_dev_cutoff_is_the_latest_dev_note(self) -> None:
        def entry(day: int, split: str) -> PoolEntry:
            return PoolEntry(
                note_key=f"n_{day}", first_add_commit="a" * 40, first_add_time=datetime(2026, 1, day, tzinfo=UTC),
                content_commit="a" * 40, path="x.md", snapshot_commit="b" * 40, split=split,  # type: ignore[arg-type]
            )

        pool = [entry(3, "dev"), entry(9, "dev"), entry(10, "test"), entry(2, "dev")]
        self.assertEqual(revision.dev_cutoff(pool), datetime(2026, 1, 9, tzinfo=UTC))
        with self.assertRaises(ValueError):
            revision.dev_cutoff([entry(10, "test")])

    def test_cap_keeps_split_proportions_and_is_reproducible(self) -> None:
        revisions = [_revision(day) for day in range(2, 22)]  # 20: days 2..21
        cutoff = datetime(2026, 1, 6, tzinfo=UTC)  # dev: days 2..6 (5); test: 15
        capped = revision.cap_sections(revisions, max_sections=8, seed=_SEED, cutoff=cutoff)
        self.assertEqual(len(capped), 8)
        self.assertEqual(sum(1 for r in capped if revision.split_of(r.commit_time, cutoff) == "dev"), 2)
        self.assertEqual(capped, revision.cap_sections(list(reversed(revisions)), max_sections=8, seed=_SEED,
                                                       cutoff=cutoff))
        self.assertEqual(revision.cap_sections(revisions, max_sections=50, seed=_SEED, cutoff=cutoff), revisions)


# ---------------------------------------------------------------------------
# build_revision_pairs + self-check
# ---------------------------------------------------------------------------


def _build_fixture(repo: Path) -> dict:
    """Library notes + Topic (two sections rewritten in one commit) + Other
    (rewritten later; ``Other 1.md`` already exists, so its copy is ``Other 2.md``)."""
    _init_repo(repo)
    for name, heading in (("LibA.md", "苹果"), ("LibB.md", "香蕉"), ("LibC.md", "樱桃"), ("LibD.md", "葡萄")):
        _write(repo, f"库/{name}", _note(f"库{heading}", [(f"{heading}复盘", _lines(heading)),
                                                         (f"{heading}计划", _lines(heading + "计划"))]))
    topic = {"甲节": _lines("甲节"), "乙节": _lines("乙节")}
    other = _lines("戊节")
    _write(repo, "笔记/Topic.md", _note("主题", [("甲节", topic["甲节"]), ("乙节", topic["乙节"])]))
    _write(repo, "笔记/Other.md", _note("其它", [("戊节", other)]))
    _write(repo, "笔记/Other 1.md", _note("其它的副本", [("无关节", _lines("无关"))]))
    _commit(repo, "2026-01-01T00:00:00+00:00")
    _write(repo, "笔记/Topic.md", _note("主题", [
        ("甲节", _two_sided(topic["甲节"], "甲")), ("乙节", _two_sided(topic["乙节"], "乙")),
    ]))
    topic_commit = _commit(repo, "2026-01-05T00:00:00+00:00")
    _write(repo, "笔记/Other.md", _note("其它", [("戊节", _two_sided(other, "戊"))]))
    other_commit = _commit(repo, "2026-01-08T00:00:00+00:00")
    return {"topic_commit": topic_commit, "other_commit": other_commit}


class BuildRevisionPairsTests(_TempReplayDir):
    def setUp(self) -> None:
        super().setUp()
        self.cli = _load_cli_module()
        self.repo = self.temp_dir / "vault-clone"
        self.fixture = _build_fixture(self.repo)
        self.lineages = build_lineage(self.repo)
        self.key = {lineage.first_path: key for key, lineage in self.lineages.items()}
        self.cutoff = datetime(2026, 1, 6, tzinfo=UTC)
        self.scan = revision.find_revisions(
            self.repo, self.lineages, window_start=_WINDOW[0], window_end=_WINDOW[1], exclude_dirs=[],
            seed=_SEED, max_sections_per_note=2,
        )
        self.db = self.temp_dir / "snapshot.sqlite3"
        self.cache = EmbedCache(self.temp_dir / "embed_cache.sqlite3")
        self.addCleanup(self.cache.close)
        self.ledger = Ledger(self.temp_dir / "ledger.jsonl")

    def _build(self) -> revision.RevisionBuild:
        embedder = CachedEmbedder(_embedding_config(), self.cache, self.ledger, "run-rev")
        original_head = _run_git(self.repo, "rev-parse", "HEAD").strip()
        with mock.patch("app.relations.snapshot.embed_texts", side_effect=_fake_embed_texts):
            try:
                return revision.build_revision_pairs(
                    self.scan.revisions, clone=self.repo, db=self.db, lineages=self.lineages, embedder=embedder,
                    embed_cache=self.cache, embed_model=_FAKE_MODEL, exclude_dirs=[], cutoff=self.cutoff,
                    make_pair_id=self.cli.make_pair_id_v2, tool_version="test",
                )
            finally:
                revision.checkout(self.repo, original_head)

    def _labeled(self, build: revision.RevisionBuild) -> list[tuple[CandidatePair, LabelRecord]]:
        by_id = {pair.pair_id: pair for pair in build.pairs}
        return [(by_id[label.pair_id], label) for label in build.labels]

    def test_scan_finds_three_sections(self) -> None:
        self.assertEqual(len(self.scan.revisions), 3)

    def test_two_directions_with_program_labels(self) -> None:
        build = self._build()
        self.assertEqual(build.counts["sections_out"], 3)
        self.assertEqual(build.counts["labels_update"], 3)
        self.assertEqual(build.counts["labels_stale"], 3)
        for pair, label in self._labeled(build):
            self.assertEqual(label.annotator, "program")
            self.assertTrue(label.sure)
            self.assertEqual(label.guideline_version, "revision-v1")
            self.assertEqual(label.tool_version, "test")
            if label.category == "revision.update":
                self.assertEqual(label.label, Relation.MERGE)
                self.assertEqual(label.accepted, [Relation.MERGE, Relation.SUPERSEDE])
            else:
                self.assertEqual(label.category, "revision.stale")
                self.assertEqual(label.label, Relation.NONE)
                self.assertEqual(label.accepted, [Relation.LINK, Relation.NONE])
            self.assertEqual(pair.dataset_version, "revision-v1")
            self.assertEqual(pair.source, "revision")
            self.assertEqual(pair.candidate.note_key, self.key[pair.candidate.path])
            self.assertEqual(pair.new_section.heading_path, pair.candidate_section.heading_path)

    def test_snapshots_texts_and_times_swap_between_directions(self) -> None:
        build = self._build()
        topic_commit = self.fixture["topic_commit"]
        parent = _run_git(self.repo, "rev-parse", f"{topic_commit}^1").strip()
        topic = [(p, l) for p, l in self._labeled(build) if p.candidate.path == "笔记/Topic.md"
                 and p.new_section.heading_path.endswith("甲节")]
        update = next(p for p, l in topic if l.category == "revision.update")
        stale = next(p for p, l in topic if l.category == "revision.stale")
        self.assertEqual(update.snapshot_commit, parent)
        self.assertEqual(stale.snapshot_commit, topic_commit)
        self.assertEqual(update.new_section.text, stale.candidate_section.text)
        self.assertEqual(update.candidate_section.text, stale.new_section.text)
        self.assertIn("甲改写后", update.new_section.text)
        self.assertNotIn("甲改写后", update.candidate_section.text)
        self.assertEqual(update.new_note.first_add_time, datetime(2026, 1, 5, tzinfo=UTC))
        self.assertEqual(stale.new_note.first_add_time, datetime(2026, 1, 5, 0, 0, 1, tzinfo=UTC))
        self.assertEqual(update.new_note.commit, topic_commit)
        self.assertEqual(stale.candidate.commit, topic_commit)
        self.assertNotEqual(update.new_note.note_key, stale.new_note.note_key)

    def test_copy_name_is_the_same_in_both_directions(self) -> None:
        build = self._build()
        new_paths: dict[str, set[str]] = {}
        for pair, _label in self._labeled(build):
            new_paths.setdefault(pair.candidate.path, set()).add(pair.new_note.path)
            self.assertEqual(pair.new_note.folder, "笔记")
        self.assertEqual(new_paths["笔记/Topic.md"], {"笔记/Topic 1.md"})
        self.assertEqual(new_paths["笔记/Other.md"], {"笔记/Other 2.md"})  # "Other 1.md" is taken

    def test_split_follows_the_cut(self) -> None:
        build = self._build()
        self.assertEqual({p.split for p in build.pairs if p.new_note.path == "笔记/Topic 1.md"}, {"dev"})
        self.assertEqual({p.split for p in build.pairs if p.new_note.path == "笔记/Other 2.md"}, {"test"})
        self.assertEqual(build.counts["sections_out_dev"], 2)
        self.assertEqual(build.counts["sections_out_test"], 1)

    def test_at_most_three_candidates_and_one_label_per_new_section(self) -> None:
        build = self._build()
        per_section: dict[tuple[str, str], int] = {}
        for pair in build.pairs:
            key = (pair.new_note.note_key, pair.new_section.section_id)
            per_section[key] = per_section.get(key, 0) + 1
        self.assertEqual(len(per_section), 6)
        self.assertTrue(all(count <= 3 for count in per_section.values()))
        self.assertEqual(len(build.labels), 6)

    def test_designated_missing_from_top3_drops_both_directions(self) -> None:
        topic_key = self.key["笔记/Topic.md"]
        stale_key = revision.revision_note_key(topic_key, self.fixture["topic_commit"], "stale")
        real_recall = revision.recall_sections

        def without_designated(db, new_section, new_note, **kwargs):  # noqa: ANN001 - test double
            hits = real_recall(db, new_section, new_note, **kwargs)
            if new_note.note_key == stale_key and new_section.heading_path.endswith("甲节"):
                hits = [hit for hit in hits if not (hit.note_key == topic_key and hit.heading_path.endswith("甲节"))]
            return hits

        with mock.patch.object(revision, "recall_sections", side_effect=without_designated):
            build = self._build()
        self.assertEqual(build.counts["dropped_not_in_top_k"], 1)
        self.assertEqual(build.counts["dropped_stale_missing_only"], 1)
        self.assertEqual(build.counts["sections_out"], 2)
        self.assertEqual(len(build.labels), 4)
        topic_paths = [p.new_section.heading_path for p in build.pairs if p.new_note.path == "笔记/Topic 1.md"]
        self.assertTrue(topic_paths)
        self.assertFalse(any(path.endswith("甲节") for path in topic_paths))
        violations = revision.check_revision_set(
            build.pairs, build.labels, cutoff=self.cutoff, make_pair_id=self.cli.make_pair_id_v2
        )
        self.assertEqual(violations, [0] * len(revision.CHECK_RULES))

    def test_two_builds_are_byte_identical(self) -> None:
        first = self._build()
        second = self._build()
        self.assertEqual(self.cli.jsonl_bytes(first.pairs), self.cli.jsonl_bytes(second.pairs))
        self.assertEqual(self.cli.jsonl_bytes(first.labels), self.cli.jsonl_bytes(second.labels))

    def test_self_check_passes_and_catches_each_kind_of_break(self) -> None:
        build = self._build()
        make_id = self.cli.make_pair_id_v2

        def check(pairs, labels) -> list[int]:
            return revision.check_revision_set(pairs, labels, cutoff=self.cutoff, make_pair_id=make_id)

        self.assertEqual(check(build.pairs, build.labels), [0] * 7)

        tampered_id = [build.pairs[0].model_copy(update={"pair_id": "p_000000000000"}), *build.pairs[1:]]
        self.assertGreater(check(tampered_id, build.labels)[0], 0)

        without_one_label = build.labels[1:]
        self.assertGreater(check(build.pairs, without_one_label)[1], 0)
        self.assertGreater(check(build.pairs, without_one_label)[2], 0)

        flipped = {"label": Relation.NONE, "accepted": [Relation.LINK, Relation.NONE]}
        swapped = [build.labels[0].model_copy(update=flipped), *build.labels[1:]]
        self.assertGreater(check(build.pairs, swapped)[3], 0)

        by_id = {pair.pair_id: pair for pair in build.pairs}
        stale_label = next(label for label in build.labels if label.category == "revision.stale")
        moved = by_id[stale_label.pair_id].model_copy(
            update={"new_note": by_id[stale_label.pair_id].new_note.model_copy(update={"path": "笔记/Topic 9.md"})}
        )
        pairs_moved = [moved if pair.pair_id == stale_label.pair_id else pair for pair in build.pairs]
        self.assertGreater(check(pairs_moved, build.labels)[4], 0)

        wrong_split = [build.pairs[0].model_copy(update={"split": "test" if build.pairs[0].split == "dev" else "dev"}),
                       *build.pairs[1:]]
        self.assertGreater(check(wrong_split, build.labels)[5], 0)

        first = build.pairs[0]
        short = first.model_copy(update={"new_section": first.new_section.model_copy(update={"text": "## 甲节\n短"})})
        self.assertGreater(check([short, *build.pairs[1:]], build.labels)[6], 0)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

_CLI_ENV = {
    "KS_RELATION_EMBED_PROVIDER": "fake-provider",
    "KS_RELATION_EMBED_BASE_URL": "https://fake.example/v1",
    "KS_RELATION_EMBED_MODEL": _FAKE_MODEL,
    "KS_RELATION_EMBED_API_KEY": "k",
}


class CliTests(unittest.TestCase):
    def setUp(self) -> None:
        self.cli = _load_cli_module()
        self._temp = tempfile.TemporaryDirectory()
        self.addCleanup(self._temp.cleanup)
        self.temp_dir = Path(self._temp.name)
        self.root = self.temp_dir / "replay"
        (self.root / "v2").mkdir(parents=True)
        (self.root / "replay_config.json").write_text(json.dumps({"exclude_dirs": []}), encoding="utf-8")
        self.clone = self.root / "shared" / "vault-clone"
        _build_fixture(self.clone)
        pool = [
            PoolEntry(note_key="n_dev", first_add_commit="a" * 40, first_add_time=datetime(2026, 1, 6, tzinfo=UTC),
                      content_commit="a" * 40, path="x.md", snapshot_commit="b" * 40, split="dev"),
            PoolEntry(note_key="n_test", first_add_commit="c" * 40, first_add_time=datetime(2026, 1, 7, tzinfo=UTC),
                      content_commit="c" * 40, path="y.md", snapshot_commit="d" * 40, split="test"),
        ]
        append_jsonl(self.root / "v2" / "pool.jsonl", pool)
        env = mock.patch.dict(
            os.environ,
            {"KS_REPLAY_DIR": str(self.root), "KS_REVISION_DIR": str(self.temp_dir / "revision"), **_CLI_ENV},
            clear=False,
        )
        env.start()
        self.addCleanup(env.stop)
        embed = mock.patch("app.relations.snapshot.embed_texts", side_effect=_fake_embed_texts)
        embed.start()
        self.addCleanup(embed.stop)
        self.out = self.temp_dir / "out"

    def _main(self, *argv: str) -> tuple[int, str]:
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer), contextlib.redirect_stderr(io.StringIO()):
            code = self.cli.main(list(argv))
        return code, buffer.getvalue()

    def test_build_writes_frozen_files_and_restores_the_clone(self) -> None:
        head = _run_git(self.clone, "rev-parse", "HEAD").strip()
        code, output = self._main("--out", str(self.out))
        self.assertEqual(code, 0, output)
        for name in ("pairs.jsonl", "pairs.sha256", "labels.program.jsonl", "labels.sha256", "stats.json"):
            self.assertTrue((self.out / name).exists(), name)
        self.assertEqual(len(list((self.out / "runs").glob("*/manifest.json"))), 1)
        self.assertEqual(_run_git(self.clone, "rev-parse", "HEAD").strip(), head)
        self.assertEqual(_run_git(self.clone, "status", "--porcelain"), "")
        stats = json.loads((self.out / "stats.json").read_text(encoding="utf-8"))
        self.assertEqual(stats["build"]["sections_out"], 3)
        self.assertEqual(stats["sha256"]["pairs.jsonl"], (self.out / "pairs.sha256").read_text().split()[0])
        rule_lines = [line for line in output.splitlines() if line[:5] in {f"  {n}. " for n in range(1, 8)}]
        self.assertEqual(len(rule_lines), 7)
        self.assertTrue(all(line.endswith(": 0") for line in rule_lines), rule_lines)
        for private in ("Topic", "Other", "甲节", "主题", "笔记/"):
            self.assertNotIn(private, output)
            self.assertNotIn(private, (self.out / "stats.json").read_text(encoding="utf-8"))

    def test_written_files_equal_the_in_memory_bytes(self) -> None:
        self._main("--out", str(self.out))
        pairs = list(read_jsonl(self.out / "pairs.jsonl", CandidatePair))
        self.assertEqual(self.cli.jsonl_bytes(pairs), (self.out / "pairs.jsonl").read_bytes())

    def test_rerun_into_a_frozen_directory_is_refused(self) -> None:
        self._main("--out", str(self.out))
        code, output = self._main("--out", str(self.out))
        self.assertEqual(code, 1)
        self.assertIn("STOP", output)

    def test_check_rebuilds_with_the_same_hashes(self) -> None:
        self._main("--out", str(self.out))
        head = _run_git(self.clone, "rev-parse", "HEAD").strip()
        code, output = self._main("--out", str(self.out), "--check", str(self.out))
        self.assertEqual(code, 0, output)
        self.assertIn("OK", output)
        self.assertEqual(output.count("哈希相同"), 2)
        self.assertEqual(_run_git(self.clone, "rev-parse", "HEAD").strip(), head)

    def test_check_fails_on_a_tampered_label_file(self) -> None:
        self._main("--out", str(self.out))
        labels_path = self.out / "labels.program.jsonl"
        text = labels_path.read_text(encoding="utf-8")
        self.assertIn('"sure":true', text)
        labels_path.write_text(text.replace('"sure":true', '"sure":false', 1), encoding="utf-8")
        code, output = self._main("--check", str(self.out))
        self.assertEqual(code, 1)
        self.assertIn("labels.sha256 与 labels.program.jsonl: 不一致", output)
        self.assertIn("4. ", output)
        self.assertIn("哈希不同", output)

    def test_check_reports_an_unparsable_label_file(self) -> None:
        self._main("--out", str(self.out))
        labels_path = self.out / "labels.program.jsonl"
        text = labels_path.read_text(encoding="utf-8")
        labels_path.write_text(text.replace('"label":"merge"', '"label":"link"', 1), encoding="utf-8")
        code, output = self._main("--check", str(self.out))
        self.assertEqual(code, 1)
        self.assertIn("解析失败", output)

    def test_clone_is_restored_even_when_the_build_fails(self) -> None:
        head = _run_git(self.clone, "rev-parse", "HEAD").strip()
        with mock.patch.object(revision, "recall_sections", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                self._main("--out", str(self.out))
        self.assertEqual(_run_git(self.clone, "rev-parse", "HEAD").strip(), head)
        self.assertFalse((self.out / "pairs.jsonl").exists())


if __name__ == "__main__":
    unittest.main()
