"""Tests for T04: replay timeline reconstruction and pool selection
(backend/app/relations/timeline.py).

Every test builds its own throwaway git repository under
``tempfile.TemporaryDirectory()`` (auto-cleaned on exit) and never touches
the real project repository or the author's own vault. This machine has no
global git identity, so every commit sets author/committer name, email and
date explicitly via ``GIT_AUTHOR_*``/``GIT_COMMITTER_*`` environment
variables (also lets tests control timestamps precisely, which the
module's window/24h-creation-window/stratification logic all depend on).
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import os
from pathlib import Path
import subprocess
import tempfile
from typing import Sequence
import unittest

from app.relations.timeline import (
    BULK_IMPORT_THRESHOLD,
    NoteLineage,
    PoolEntry,
    build_lineage,
    classify_notes,
    creation_version,
    read_blob,
    select_pool,
)

UTC = timezone.utc

# A body long enough to clear the default 200-character pool minimum on its
# own, for tests that do not care about the exact content length.
_LONG_BODY = (
    "placeholder body text that is long enough to pass the default "
    "200-character minimum for pool eligibility tests. "
) * 3


def _run_git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )


def _init_repo(repo: Path) -> None:
    # -b trunk: an explicit initial branch name, so these tests do not
    # depend on whatever init.defaultBranch happens to be configured.
    _run_git(repo, "init", "-q", "-b", "trunk")


def _write(repo: Path, rel_path: str, content: str) -> None:
    target = repo / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")


def _git_env(when: str) -> dict[str, str]:
    env = dict(os.environ)
    env.update(
        GIT_AUTHOR_NAME="test",
        GIT_AUTHOR_EMAIL="test@example.com",
        GIT_COMMITTER_NAME="test",
        GIT_COMMITTER_EMAIL="test@example.com",
        GIT_AUTHOR_DATE=when,
        GIT_COMMITTER_DATE=when,
    )
    return env


def _commit(
    repo: Path,
    *,
    when: str,
    message: str = "commit",
    add: Sequence[str] = (),
    remove: Sequence[str] = (),
) -> tuple[str, datetime]:
    """Stage ``add``/``remove`` and commit at a fixed identity + timestamp.

    Returns ``(commit_hash, commit_time_utc)``; ``commit_time_utc`` is
    computed independently from ``when`` (not read back from git) so tests
    can compare it against module output without circularity.
    """
    if add:
        _run_git(repo, "add", *add)
    if remove:
        _run_git(repo, "rm", "-q", *remove)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-q", "-m", message],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
        env=_git_env(when),
    )
    head = _run_git(repo, "rev-parse", "HEAD").stdout.strip()
    return head, datetime.fromisoformat(when).astimezone(UTC)


def _add_note(
    repo: Path, path: str, *, when: str, content: str = _LONG_BODY, message: str | None = None
) -> tuple[str, datetime]:
    _write(repo, path, content)
    return _commit(repo, when=when, message=message or f"add {path}", add=[path])


def _rename(repo: Path, old: str, new: str) -> None:
    (repo / new).parent.mkdir(parents=True, exist_ok=True)
    _run_git(repo, "mv", old, new)


def _merge(repo: Path, branch: str, *, when: str, message: str = "merge") -> tuple[str, datetime]:
    subprocess.run(
        ["git", "-C", str(repo), "merge", "-q", "--no-ff", branch, "-m", message],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
        env=_git_env(when),
    )
    head = _run_git(repo, "rev-parse", "HEAD").stdout.strip()
    return head, datetime.fromisoformat(when).astimezone(UTC)


def _only_lineage(lineages: dict[str, NoteLineage], first_path: str) -> NoteLineage:
    matches = [lineage for lineage in lineages.values() if lineage.first_path == first_path]
    assert len(matches) == 1, f"expected exactly one lineage with first_path={first_path!r}, got {len(matches)}"
    return matches[0]


class BuildLineageAddModifyRenameTests(unittest.TestCase):
    """Acceptance point 1: add -> modify -> cross-directory rename keeps the
    lineage's first add anchored to the original add."""

    def test_first_add_survives_modify_and_cross_directory_rename(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_repo(repo)
            add_commit, add_time = _add_note(repo, "日记/a.md", when="2026-01-05T09:00:00+00:00")
            _write(repo, "日记/a.md", _LONG_BODY + " modified")
            _commit(repo, when="2026-01-06T09:00:00+00:00", message="modify", add=["日记/a.md"])
            _rename(repo, "日记/a.md", "归档/a.md")
            _commit(repo, when="2026-01-07T09:00:00+00:00", message="rename")

            lineages = build_lineage(repo)

            self.assertEqual(len(lineages), 1)
            lineage = _only_lineage(lineages, "日记/a.md")
            self.assertEqual(lineage.first_add_commit, add_commit)
            self.assertEqual(lineage.first_add_time, add_time)
            self.assertEqual(lineage.first_path, "日记/a.md")

    def test_rename_repoints_the_path_map_so_a_later_modify_still_resolves(self) -> None:
        """Stronger check of the same mechanism: a modify *after* the rename
        must land on the same lineage, at the new path. The rename itself
        is a pure rename here (no content change -> R100), and -- per the
        2026-11-27 review -- still appends its own version, at the new path."""
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_repo(repo)
            add_commit, _add_time = _add_note(repo, "日记/a.md", when="2026-01-05T09:00:00+00:00")
            _write(repo, "日记/a.md", _LONG_BODY + " v2")
            modify_commit, _ = _commit(repo, when="2026-01-06T09:00:00+00:00", message="modify", add=["日记/a.md"])
            _rename(repo, "日记/a.md", "归档/a.md")
            rename_commit, _ = _commit(repo, when="2026-01-07T09:00:00+00:00", message="rename")
            _write(repo, "归档/a.md", _LONG_BODY + " v3")
            modify_after_rename_commit, _ = _commit(
                repo, when="2026-01-08T09:00:00+00:00", message="modify after rename", add=["归档/a.md"]
            )

            lineages = build_lineage(repo)

            self.assertEqual(len(lineages), 1)
            lineage = _only_lineage(lineages, "日记/a.md")
            self.assertEqual(lineage.first_add_commit, add_commit)
            # 4 versions: the add, the pre-rename modify, the rename itself
            # (new path, content unchanged), and the post-rename modify.
            self.assertEqual(
                [v.commit for v in lineage.versions],
                [add_commit, modify_commit, rename_commit, modify_after_rename_commit],
            )
            self.assertEqual(lineage.versions[2].path, "归档/a.md")  # the rename's own version
            self.assertEqual(lineage.versions[-1].path, "归档/a.md")


class BuildLineageDeletionTests(unittest.TestCase):
    """Acceptance point 2: a deleted note's content is retrievable from the
    snapshot before deletion, and not from the path after deletion."""

    def test_content_readable_before_deletion_and_unreadable_after(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_repo(repo)
            content = "temporary note content, only ever lived briefly.\n"
            add_commit, _add_time = _add_note(repo, "临时/temp.md", when="2026-02-01T09:00:00+00:00", content=content)
            delete_commit, delete_time = _commit(
                repo, when="2026-02-02T09:00:00+00:00", message="delete", remove=["临时/temp.md"]
            )

            lineages = build_lineage(repo)
            lineage = _only_lineage(lineages, "临时/temp.md")

            # Our module's view: deleted_at is set, and no version exists at
            # the delete (deletion adds no version -- there is no content).
            self.assertEqual(lineage.deleted_at, delete_time)
            self.assertEqual(len(lineage.versions), 1)

            # Can retrieve content before deletion, via the recorded blob.
            self.assertEqual(read_blob(repo, lineage.versions[-1].blob), content)

            # Directly against git: the path resolves at the commit before
            # deletion, and fails to resolve at (and after) the delete
            # commit -- the thing deleted_at is supposed to capture.
            before = subprocess.run(
                ["git", "-C", str(repo), "show", f"{add_commit}:临时/temp.md"],
                capture_output=True, text=True, encoding="utf-8",
            )
            after = subprocess.run(
                ["git", "-C", str(repo), "show", f"{delete_commit}:临时/temp.md"],
                capture_output=True, text=True, encoding="utf-8",
            )
            self.assertEqual(before.returncode, 0)
            self.assertEqual(before.stdout, content)
            self.assertNotEqual(after.returncode, 0)


class BuildLineageBulkImportTests(unittest.TestCase):
    """Acceptance point 3: a single commit adding 11 .md files marks all of
    them bulk_import and keeps them out of the pool."""

    def test_eleven_notes_in_one_commit_are_bulk_import_and_excluded_from_pool(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_repo(repo)
            paths = [f"批量/note_{i:02d}.md" for i in range(11)]
            for path in paths:
                _write(repo, path, _LONG_BODY)
            commit, commit_time = _commit(repo, when="2026-03-01T09:00:00+00:00", message="bulk import", add=paths)

            lineages = build_lineage(repo)

            self.assertEqual(len(lineages), 11)
            self.assertTrue(all(lineage.bulk_import for lineage in lineages.values()))
            self.assertTrue(all(lineage.first_add_commit == commit for lineage in lineages.values()))

            classified = classify_notes(
                lineages,
                repo,
                window=(commit_time - timedelta(days=1), commit_time + timedelta(days=1)),
                exclude_dirs=[],
                min_chars=1,
            )
            self.assertEqual({c.reason for c in classified}, {"bulk_import"})
            self.assertEqual(len([c for c in classified if c.reason == "eligible"]), 0)

    def test_ten_notes_in_one_commit_is_not_bulk_import(self) -> None:
        """Boundary check: the threshold is "more than 10", so exactly 10 is fine."""
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_repo(repo)
            self.assertEqual(BULK_IMPORT_THRESHOLD, 10)
            paths = [f"批量/note_{i:02d}.md" for i in range(10)]
            for path in paths:
                _write(repo, path, _LONG_BODY)
            _commit(repo, when="2026-03-01T09:00:00+00:00", message="ten notes", add=paths)

            lineages = build_lineage(repo)

            self.assertEqual(len(lineages), 10)
            self.assertFalse(any(lineage.bulk_import for lineage in lineages.values()))


class BuildLineageMergeTests(unittest.TestCase):
    """Acceptance point 4: a note added on a side branch and later merged
    has its first add attributed to the mainline merge commit."""

    def test_side_branch_note_first_add_is_the_merge_commit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_repo(repo)
            _add_note(repo, "日记/seed.md", when="2026-04-01T09:00:00+00:00")

            _run_git(repo, "checkout", "-q", "-b", "feature")
            side_commit, side_time = _add_note(repo, "侧支/new.md", when="2026-04-02T09:00:00+00:00")

            _run_git(repo, "checkout", "-q", "trunk")
            main_commit, _main_time = _add_note(repo, "日记/main.md", when="2026-04-03T09:00:00+00:00")

            merge_commit, merge_time = _merge(repo, "feature", when="2026-04-04T09:00:00+00:00")

            lineages = build_lineage(repo)

            side_lineage = _only_lineage(lineages, "侧支/new.md")
            self.assertEqual(side_lineage.first_add_commit, merge_commit)
            self.assertEqual(side_lineage.first_add_time, merge_time)
            self.assertNotEqual(side_lineage.first_add_commit, side_commit)

            # Sanity control: a note added directly on the mainline is
            # unaffected by the merge machinery.
            main_lineage = _only_lineage(lineages, "日记/main.md")
            self.assertEqual(main_lineage.first_add_commit, main_commit)


class ClassifyNotesExclusionTests(unittest.TestCase):
    """Acceptance point 5: excluded directories and sub-200-char notes (after
    stripping frontmatter) do not enter the pool."""

    def test_excluded_dir_and_too_short_are_excluded_long_normal_note_is_eligible(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_repo(repo)

            # Long body, but under an excluded structural directory.
            _add_note(repo, "模板/tpl.md", when="2026-05-01T09:00:00+00:00", content=_LONG_BODY)

            # Big frontmatter block (>200 chars on its own) but a short
            # body -- must be classified too_short only once frontmatter is
            # stripped, proving the char count is body-only.
            frontmatter = "---\n" + "\n".join(f"field_{i}: value_{i}" for i in range(20)) + "\n---\n"
            short_note = frontmatter + "短正文。" * 10  # well under 200 chars of body
            _add_note(repo, "日记/short.md", when="2026-05-02T09:00:00+00:00", content=short_note)

            # Control: normal directory, long enough body -> eligible.
            _add_note(repo, "日记/long.md", when="2026-05-03T09:00:00+00:00", content=_LONG_BODY)

            lineages = build_lineage(repo)
            window = (datetime(2026, 5, 1, tzinfo=UTC), datetime(2026, 6, 1, tzinfo=UTC))
            classified = classify_notes(
                lineages, repo, window=window, exclude_dirs=["模板/", "个人 Skills/"], min_chars=200
            )

            by_path = {c.lineage.first_path: c for c in classified}
            self.assertEqual(by_path["模板/tpl.md"].reason, "excluded_dir")
            self.assertEqual(by_path["日记/short.md"].reason, "too_short")
            self.assertEqual(by_path["日记/long.md"].reason, "eligible")
            self.assertIsNotNone(by_path["日记/long.md"].version)

    def test_excluded_dir_matches_at_any_depth(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_repo(repo)
            _add_note(repo, "子目录/个人 Skills/foo.md", when="2026-05-10T09:00:00+00:00", content=_LONG_BODY)

            lineages = build_lineage(repo)
            window = (datetime(2026, 5, 1, tzinfo=UTC), datetime(2026, 6, 1, tzinfo=UTC))
            classified = classify_notes(lineages, repo, window=window, exclude_dirs=["个人 Skills/"], min_chars=200)

            self.assertEqual(classified[0].reason, "excluded_dir")


class ClassifyNotesDotDirExclusionTests(unittest.TestCase):
    """T11: a note under any dot-prefixed directory (a hidden/plugin
    folder -- e.g. the real vault's ``.pdftool/`` -- is never authored
    content) is excluded as "dot_dir", at any depth, regardless of
    ``exclude_dirs``."""

    def test_dot_prefixed_dir_is_excluded_at_any_depth(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_repo(repo)
            _add_note(repo, ".pdftool/cache.md", when="2026-05-10T09:00:00+00:00", content=_LONG_BODY)
            _add_note(repo, "子目录/.obsidian/x.md", when="2026-05-11T09:00:00+00:00", content=_LONG_BODY)
            _add_note(repo, "日记/normal.md", when="2026-05-12T09:00:00+00:00", content=_LONG_BODY)

            lineages = build_lineage(repo)
            window = (datetime(2026, 5, 1, tzinfo=UTC), datetime(2026, 6, 1, tzinfo=UTC))
            classified = classify_notes(lineages, repo, window=window, exclude_dirs=[], min_chars=200)

            by_path = {c.lineage.first_path: c for c in classified}
            self.assertEqual(by_path[".pdftool/cache.md"].reason, "dot_dir")
            self.assertEqual(by_path["子目录/.obsidian/x.md"].reason, "dot_dir")
            self.assertEqual(by_path["日记/normal.md"].reason, "eligible")

    def test_dot_prefixed_filename_itself_is_not_excluded_by_this_rule(self) -> None:
        """The rule is about *directories*, not the note's own filename --
        a leaf file named with a leading dot, in an otherwise normal
        directory, is unaffected."""
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_repo(repo)
            _add_note(repo, "日记/.特别.md", when="2026-05-10T09:00:00+00:00", content=_LONG_BODY)

            lineages = build_lineage(repo)
            window = (datetime(2026, 5, 1, tzinfo=UTC), datetime(2026, 6, 1, tzinfo=UTC))
            classified = classify_notes(lineages, repo, window=window, exclude_dirs=[], min_chars=200)

            self.assertEqual(classified[0].reason, "eligible")


class SelectPoolSamplingTests(unittest.TestCase):
    """Acceptance point 6: the same seed gives a stable sample, and every
    dev-split note's first_add_time is *strictly* earlier than every
    test-split note's (a tie at the cut point goes entirely to test)."""

    def _build_15_eligible_notes_across_3_months(self, repo: Path) -> dict[str, NoteLineage]:
        _init_repo(repo)
        # A non-.md seed commit so every real note's first_add_commit has a
        # resolvable parent (otherwise the earliest note would be the
        # repo's root commit, which has none -- unlike the real vault,
        # whose window starts years into its history).
        _write(repo, ".gitkeep", "seed\n")
        _commit(repo, when="2025-12-31T09:00:00+00:00", message="seed", add=[".gitkeep"])
        month_day_counts = [("2026-01", 6), ("2026-02", 5), ("2026-03", 4)]
        for month, count in month_day_counts:
            for day in range(1, count + 1):
                path = f"日记/{month}-{day:02d}.md"
                _add_note(repo, path, when=f"{month}-{day:02d}T09:00:00+00:00")
        return build_lineage(repo)

    def test_same_seed_is_stable_and_dev_entries_all_precede_test_entries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            lineages = self._build_15_eligible_notes_across_3_months(repo)
            window = (datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 4, 1, tzinfo=UTC))

            first = select_pool(lineages, repo, window=window, exclude_dirs=[], min_chars=1, n=9, seed=20261126)
            second = select_pool(lineages, repo, window=window, exclude_dirs=[], min_chars=1, n=9, seed=20261126)

            self.assertEqual(first, second)
            self.assertEqual(len(first), 9)

            dev = [e for e in first if e.split == "dev"]
            test = [e for e in first if e.split == "test"]
            self.assertEqual(len(dev), 6)  # floor(0.7 * 9) = 6, and this fixture has no boundary tie
            self.assertEqual(len(test), 3)
            self.assertTrue(all(d.first_add_time < t.first_add_time for d in dev for t in test))
            self.assertLess(max(d.first_add_time for d in dev), min(t.first_add_time for t in test))

    def test_cutpoint_tie_keeps_every_same_moment_note_in_test(self) -> None:
        """Acceptance point 6 / card item 7 (2026-11-27 review): if several
        notes share the exact first_add_time that lands on the cut point,
        none of them become "dev" -- not even ones sorted before the cut
        point index -- so every "test" note is still strictly later than
        every "dev" note.

        10 eligible notes, n=10 (so sampling is the trivial "take them
        all" path and the test is purely about the split): 6 at distinct
        earlier times, then 3 notes added in one commit (so they share one
        first_add_time) landing exactly on sorted position 7 (0-indexed;
        floor(0.7*10) = 7, i.e. the naive cut point), then 1 more at a
        later distinct time. Naively that would be dev=[0:7), test=[7:10);
        instead the 3-way tie must move position 6 (also at that moment)
        out of dev too, so dev ends up with only the 6 distinctly-earlier
        notes and test gets the tied 3 plus the final note.
        """
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_repo(repo)
            _write(repo, ".gitkeep", "seed\n")
            _commit(repo, when="2025-12-31T09:00:00+00:00", message="seed", add=[".gitkeep"])
            for day in range(1, 7):
                _add_note(repo, f"日记/early-{day:02d}.md", when=f"2026-01-{day:02d}T09:00:00+00:00")
            tied_paths = [f"日记/tied-{i}.md" for i in range(3)]
            for path in tied_paths:
                _write(repo, path, _LONG_BODY)
            _commit(repo, when="2026-01-20T09:00:00+00:00", message="three at once", add=tied_paths)
            _add_note(repo, "日记/later.md", when="2026-01-25T09:00:00+00:00")

            lineages = build_lineage(repo)
            window = (datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 2, 1, tzinfo=UTC))

            pool = select_pool(lineages, repo, window=window, exclude_dirs=[], min_chars=1, n=10, seed=1)

            self.assertEqual(len(pool), 10)
            dev = [e for e in pool if e.split == "dev"]
            test = [e for e in pool if e.split == "test"]
            self.assertEqual(len(dev), 6)
            self.assertEqual(len(test), 4)
            self.assertTrue(all(e.first_add_time.day <= 6 for e in dev))
            tied_time = datetime(2026, 1, 20, 9, 0, 0, tzinfo=UTC)
            self.assertEqual(sum(1 for e in test if e.first_add_time == tied_time), 3)
            self.assertTrue(all(d.first_add_time < t.first_add_time for d in dev for t in test))

    def test_stratified_allocation_follows_largest_remainder_method(self) -> None:
        """Jan=6, Feb=5, Mar=4 (15 total), n=9: exact shares 3.6/3.0/2.4 ->
        floor 3/3/2 (sum 8) -> 1 leftover seat to the largest remainder
        (Jan, 0.6) -> final allocation 4/3/2."""
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            lineages = self._build_15_eligible_notes_across_3_months(repo)
            window = (datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 4, 1, tzinfo=UTC))

            pool = select_pool(lineages, repo, window=window, exclude_dirs=[], min_chars=1, n=9, seed=20261126)

            month_counts: dict[str, int] = {}
            for entry in pool:
                key = f"{entry.first_add_time.year:04d}-{entry.first_add_time.month:02d}"
                month_counts[key] = month_counts.get(key, 0) + 1
            self.assertEqual(month_counts, {"2026-01": 4, "2026-02": 3, "2026-03": 2})

    def test_raises_when_eligible_pool_is_smaller_than_n(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            lineages = self._build_15_eligible_notes_across_3_months(repo)
            window = (datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 4, 1, tzinfo=UTC))

            with self.assertRaises(ValueError):
                select_pool(lineages, repo, window=window, exclude_dirs=[], min_chars=1, n=16, seed=1)

    def test_snapshot_commit_is_the_first_parent_of_first_add_commit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            lineages = self._build_15_eligible_notes_across_3_months(repo)
            window = (datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 4, 1, tzinfo=UTC))

            pool = select_pool(lineages, repo, window=window, exclude_dirs=[], min_chars=1, n=15, seed=1)

            for entry in pool:
                expected_parent = _run_git(repo, "rev-parse", f"{entry.first_add_commit}^1").stdout.strip()
                self.assertEqual(entry.snapshot_commit, expected_parent)


class CreationVersionTests(unittest.TestCase):
    """Extra coverage: creation_version() picks the *last* version within
    the window, ignoring edits made after it closes."""

    def test_picks_latest_version_strictly_within_24_hours(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_repo(repo)
            _add_note(repo, "日记/a.md", when="2026-06-01T09:00:00+00:00")
            _write(repo, "日记/a.md", _LONG_BODY + " v2")
            v2_commit, _ = _commit(repo, when="2026-06-01T20:00:00+00:00", add=["日记/a.md"])  # +11h
            _write(repo, "日记/a.md", _LONG_BODY + " v3 too late")
            _commit(repo, when="2026-06-03T09:00:00+00:00", add=["日记/a.md"])  # +48h, outside window

            lineages = build_lineage(repo)
            lineage = _only_lineage(lineages, "日记/a.md")

            version = creation_version(lineage)
            self.assertIsNotNone(version)
            assert version is not None
            self.assertEqual(version.commit, v2_commit)

    def test_boundary_at_exactly_24_hours_is_included(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_repo(repo)
            _add_note(repo, "日记/a.md", when="2026-06-01T09:00:00+00:00")
            _write(repo, "日记/a.md", _LONG_BODY + " exactly 24h later")
            boundary_commit, _ = _commit(repo, when="2026-06-02T09:00:00+00:00", add=["日记/a.md"])  # +24h exactly

            lineages = build_lineage(repo)
            lineage = _only_lineage(lineages, "日记/a.md")

            version = creation_version(lineage, within=timedelta(hours=24))
            assert version is not None
            self.assertEqual(version.commit, boundary_commit)

    def test_defaults_to_the_add_time_version_when_there_is_no_later_edit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_repo(repo)
            add_commit, _ = _add_note(repo, "日记/a.md", when="2026-06-01T09:00:00+00:00")

            lineages = build_lineage(repo)
            lineage = _only_lineage(lineages, "日记/a.md")

            version = creation_version(lineage)
            assert version is not None
            self.assertEqual(version.commit, add_commit)

    def test_rename_with_content_change_updates_the_creation_version(self) -> None:
        """Card item 2 / 2026-11-27 review: Obsidian's "create untitled,
        write, then rename" habit. A short shell note is renamed *and*
        rewritten (git must detect this as a rename with similarity below
        100%, not a plain delete+add -- see the two below), all within the
        24h creation window and with no other modify commit. The creation
        version must be the post-rename one: new path, new (longer)
        content -- not the pre-rename shell.
        """
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_repo(repo)
            shell_content = "# 未命名\n\n" + ("占位" * 90) + "\n"  # 188 chars: a short, title-less shell
            self.assertLess(len(shell_content), 200)
            add_commit, _ = _add_note(
                repo, "日记/untitled.md", when="2026-07-01T09:00:00+00:00", content=shell_content
            )

            _rename(repo, "日记/untitled.md", "日记/真实标题.md")
            filled_in_content = "# 真实标题\n\n" + ("占位" * 90) + "\n" + ("补充内容" * 20) + "\n"  # 270 chars
            self.assertGreaterEqual(len(filled_in_content), 200)
            _write(repo, "日记/真实标题.md", filled_in_content)
            rename_commit, _ = _commit(
                repo, when="2026-07-01T10:00:00+00:00", message="rename and fill in", add=["日记/真实标题.md"]
            )

            # Confirm the fixture actually exercises R<100 (a rename whose
            # content also changed), not R100 (pure rename) or a plain D+A.
            raw = _run_git(
                repo, "-c", "core.quotepath=false", "log", "-1", "--format=", "--raw", "-M", rename_commit
            ).stdout
            status_line = next(line for line in raw.splitlines() if line.startswith(":"))
            self.assertRegex(status_line, r"\bR0\d\d\b")  # R0xx: a rename, similarity < 100%.

            lineages = build_lineage(repo)
            lineage = _only_lineage(lineages, "日记/untitled.md")
            self.assertEqual(lineage.first_add_commit, add_commit)  # first add is still unaffected
            self.assertEqual([v.commit for v in lineage.versions], [add_commit, rename_commit])

            version = creation_version(lineage)
            assert version is not None
            self.assertEqual(version.commit, rename_commit)
            self.assertEqual(version.path, "日记/真实标题.md")
            self.assertEqual(read_blob(repo, version.blob), filled_in_content)


class ReadBlobTests(unittest.TestCase):
    def test_reads_exact_content_of_a_known_blob(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_repo(repo)
            content = "中文内容 and english, line 2\nline 3\n"
            _add_note(repo, "日记/a.md", when="2026-06-01T09:00:00+00:00", content=content)

            lineages = build_lineage(repo)
            lineage = _only_lineage(lineages, "日记/a.md")

            self.assertEqual(read_blob(repo, lineage.versions[0].blob), content)


class NoteKeyFormulaTests(unittest.TestCase):
    """note_key must follow the T02 ID convention:
    "n_" + sha1(first_path + "|" + first_add_commit)[:12]."""

    def test_note_key_matches_the_documented_sha1_formula(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_repo(repo)
            add_commit, _ = _add_note(repo, "日记/a.md", when="2026-06-01T09:00:00+00:00")

            lineages = build_lineage(repo)
            lineage = _only_lineage(lineages, "日记/a.md")

            expected_digest = hashlib.sha1(f"日记/a.md|{add_commit}".encode("utf-8")).hexdigest()[:12]
            self.assertEqual(lineage.note_key, f"n_{expected_digest}")


class PoolEntryShapeTests(unittest.TestCase):
    """PoolEntry round-trips through JSON the way the rest of the module's
    JSONL contracts do (it is written with the shared app.relations.jsonl
    helpers downstream)."""

    def test_round_trips_through_model_dump_json(self) -> None:
        entry = PoolEntry(
            note_key="n_abcdef012345",
            first_add_commit="a" * 40,
            first_add_time=datetime(2026, 1, 1, tzinfo=UTC),
            content_commit="b" * 40,
            path="日记/a.md",
            snapshot_commit="c" * 40,
            split="dev",
        )
        reparsed = PoolEntry.model_validate_json(entry.model_dump_json())
        self.assertEqual(reparsed, entry)


if __name__ == "__main__":
    unittest.main()
