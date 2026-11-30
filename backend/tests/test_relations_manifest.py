"""Tests for T02: run-manifest tooling (backend/app/relations/manifest.py)
and the private replay-directory convention (backend/app/relations/paths.py).

Every test that needs a git repository creates its own throwaway one under
``tempfile.TemporaryDirectory()`` (this machine has no global git identity,
so commits pass a local ``user.name``/``user.email`` explicitly) and never
touches the real project repository's working tree.
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest
from unittest import mock

from app.relations import manifest as manifest_module
from app.relations import paths as paths_module
from app.relations.contracts import RunManifest
from app.relations.manifest import (
    finish_manifest,
    git_state,
    new_run_id,
    sha256_file,
    start_manifest,
)
from app.relations.paths import PROJECT_ROOT, replay_dir, shared_dir


def _run_git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    )


def _init_repo(repo: Path) -> str:
    """Init a git repo with one committed file; returns the HEAD sha.

    Uses a throwaway local identity via ``-c`` so the commit succeeds even
    though this machine has no global ``user.name``/``user.email``.
    """
    _run_git(repo, "init")
    (repo / "note.txt").write_text("hello\n", encoding="utf-8")
    _run_git(repo, "add", "note.txt")
    _run_git(
        repo,
        "-c",
        "user.name=test",
        "-c",
        "user.email=test@example.com",
        "commit",
        "-m",
        "init",
    )
    return _run_git(repo, "rev-parse", "HEAD").stdout.strip()


class GitStateTests(unittest.TestCase):
    """git_state() dirty/clean detection (acceptance point 4, base layer)."""

    def test_clean_repo_is_not_dirty_and_has_no_diff_hash(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            head = _init_repo(repo)

            commit, dirty, diff_sha256 = git_state(repo)

            self.assertEqual(commit, head)
            self.assertFalse(dirty)
            self.assertIsNone(diff_sha256)

    def test_modified_tracked_file_is_dirty_with_a_diff_hash(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_repo(repo)
            (repo / "note.txt").write_text("hello, modified\n", encoding="utf-8")

            commit, dirty, diff_sha256 = git_state(repo)

            self.assertTrue(dirty)
            self.assertIsNotNone(diff_sha256)
            expected = hashlib.sha256(
                _run_git(repo, "diff", "HEAD").stdout.encode("utf-8")
            ).hexdigest()
            self.assertEqual(diff_sha256, expected)

    def test_untracked_file_counts_as_dirty(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_repo(repo)
            (repo / "scratch.txt").write_text("untracked\n", encoding="utf-8")

            _commit, dirty, _diff_sha256 = git_state(repo)

            self.assertTrue(dirty)

    def test_ignored_untracked_file_does_not_count_as_dirty(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_repo(repo)
            (repo / ".gitignore").write_text("ignored.txt\n", encoding="utf-8")
            _run_git(repo, "add", ".gitignore")
            _run_git(
                repo,
                "-c",
                "user.name=test",
                "-c",
                "user.email=test@example.com",
                "commit",
                "-m",
                "add gitignore",
            )
            (repo / "ignored.txt").write_text("should not count\n", encoding="utf-8")

            _commit, dirty, _diff_sha256 = git_state(repo)

            self.assertFalse(dirty)

    def test_commit_reflects_head_after_a_second_commit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            first_head = _init_repo(repo)
            (repo / "note2.txt").write_text("second\n", encoding="utf-8")
            _run_git(repo, "add", "note2.txt")
            _run_git(
                repo,
                "-c",
                "user.name=test",
                "-c",
                "user.email=test@example.com",
                "commit",
                "-m",
                "second",
            )

            commit, dirty, _diff_sha256 = git_state(repo)

            self.assertNotEqual(commit, first_head)
            self.assertFalse(dirty)


class Sha256FileTests(unittest.TestCase):
    """sha256_file() stability (acceptance point 5)."""

    def test_same_file_hashes_stably_across_calls(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "f.txt"
            path.write_text("stable content\n", encoding="utf-8")

            first = sha256_file(path)
            second = sha256_file(path)

            self.assertEqual(first, second)

    def test_matches_a_plain_hashlib_reference(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "f.txt"
            content = b"some bytes to hash\n" * 1000  # multi-chunk
            path.write_bytes(content)

            self.assertEqual(sha256_file(path), hashlib.sha256(content).hexdigest())

    def test_different_content_hashes_differently(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path_a = Path(tmp) / "a.txt"
            path_b = Path(tmp) / "b.txt"
            path_a.write_text("a", encoding="utf-8")
            path_b.write_text("b", encoding="utf-8")

            self.assertNotEqual(sha256_file(path_a), sha256_file(path_b))


class NewRunIdTests(unittest.TestCase):
    def test_format_is_system_timestamp_short_sha(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            head = _init_repo(repo)

            with mock.patch.object(manifest_module, "PROJECT_ROOT", repo):
                run_id = new_run_id("B")

            self.assertRegex(run_id, r"^B-\d{8}-\d{6}-[0-9a-f]{7}$")
            self.assertTrue(run_id.endswith(head[:7]))

    def test_system_name_is_carried_through_verbatim(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_repo(repo)

            with mock.patch.object(manifest_module, "PROJECT_ROOT", repo):
                run_id = new_run_id("A2")

            self.assertTrue(run_id.startswith("A2-"))


class StartManifestTests(unittest.TestCase):
    def test_clean_repo_yields_official_true(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            head = _init_repo(repo)

            with mock.patch.object(manifest_module, "PROJECT_ROOT", repo):
                result = start_manifest("r1", ["cmd", "--flag"], [], {"model": "x"})

            self.assertEqual(result.git_commit, head)
            self.assertFalse(result.git_dirty)
            self.assertIsNone(result.git_diff_sha256)
            self.assertTrue(result.official)

    def test_dirty_repo_yields_official_false(self) -> None:
        """Acceptance point 4: dirty working tree -> official=False."""
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_repo(repo)
            (repo / "note.txt").write_text("dirtied\n", encoding="utf-8")

            with mock.patch.object(manifest_module, "PROJECT_ROOT", repo):
                result = start_manifest("r1", ["cmd"], [], {})

            self.assertTrue(result.git_dirty)
            self.assertFalse(result.official)

    def test_clean_vs_dirty_official_pair(self) -> None:
        """Acceptance point 4, stated as the clean/dirty pair in one place."""
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_repo(repo)

            with mock.patch.object(manifest_module, "PROJECT_ROOT", repo):
                clean_result = start_manifest("r_clean", [], [], {})

            (repo / "note.txt").write_text("now dirty\n", encoding="utf-8")

            with mock.patch.object(manifest_module, "PROJECT_ROOT", repo):
                dirty_result = start_manifest("r_dirty", [], [], {})

            self.assertTrue(clean_result.official)
            self.assertFalse(dirty_result.official)

    def test_hashes_each_input_file_by_its_given_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_repo(repo)
            input_path = repo / "pairs.jsonl"
            input_path.write_text('{"pair_id": "p_1"}\n', encoding="utf-8")

            with mock.patch.object(manifest_module, "PROJECT_ROOT", repo):
                result = start_manifest("r1", [], [input_path], {})

            self.assertEqual(result.inputs, {str(input_path): sha256_file(input_path)})

    def test_argv_and_config_are_copied_not_aliased(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_repo(repo)
            argv = ["cmd", "--k", "5"]
            config = {"model": "x", "seed": 1}

            with mock.patch.object(manifest_module, "PROJECT_ROOT", repo):
                result = start_manifest("r1", argv, [], config)

            argv.append("--mutated")
            config["seed"] = 999

            self.assertEqual(result.argv, ["cmd", "--k", "5"])
            self.assertEqual(result.config, {"model": "x", "seed": 1})

    def test_finished_at_starts_unset(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_repo(repo)

            with mock.patch.object(manifest_module, "PROJECT_ROOT", repo):
                result = start_manifest("r1", [], [], {})

            self.assertIsNone(result.finished_at)
            self.assertEqual(result.outputs, {})


class FinishManifestTests(unittest.TestCase):
    def _base_manifest(self) -> RunManifest:
        return RunManifest(
            run_id="r1",
            argv=["cmd"],
            started_at=datetime.now(timezone.utc),
            git_commit="c" * 40,
            git_dirty=False,
            inputs={},
            config={"model": "x"},
        )

    def test_sets_finished_at_and_output_hashes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            output_path = Path(tmp) / "summary.json"
            output_path.write_text("{}", encoding="utf-8")
            write_to = Path(tmp) / "runs" / "r1" / "manifest.json"

            updated = finish_manifest(self._base_manifest(), [output_path], write_to)

            self.assertIsNotNone(updated.finished_at)
            self.assertEqual(updated.outputs, {str(output_path): sha256_file(output_path)})

    def test_does_not_mutate_the_input_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            output_path = Path(tmp) / "summary.json"
            output_path.write_text("{}", encoding="utf-8")
            write_to = Path(tmp) / "manifest.json"
            original = self._base_manifest()

            finish_manifest(original, [output_path], write_to)

            self.assertIsNone(original.finished_at)
            self.assertEqual(original.outputs, {})

    def test_writes_valid_json_that_round_trips(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            output_path = Path(tmp) / "summary.json"
            output_path.write_text("{}", encoding="utf-8")
            write_to = Path(tmp) / "runs" / "r1" / "manifest.json"

            updated = finish_manifest(self._base_manifest(), [output_path], write_to)

            self.assertTrue(write_to.exists())
            reparsed = RunManifest.model_validate_json(write_to.read_text(encoding="utf-8"))
            self.assertEqual(reparsed.run_id, updated.run_id)
            self.assertEqual(reparsed.official, updated.official)
            self.assertEqual(reparsed.outputs, updated.outputs)

    def test_creates_missing_parent_directories_for_write_to(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            write_to = Path(tmp) / "runs" / "new_run_dir" / "manifest.json"

            finish_manifest(self._base_manifest(), [], write_to)

            self.assertTrue(write_to.exists())


class ReplayDirTests(unittest.TestCase):
    def test_default_is_repo_data_private_replay_v1(self) -> None:
        self.assertEqual(
            replay_dir(),
            PROJECT_ROOT / "data" / "private" / "replay" / "v1",
        )

    def test_version_argument_selects_the_sub_directory(self) -> None:
        self.assertEqual(
            replay_dir("v2"),
            PROJECT_ROOT / "data" / "private" / "replay" / "v2",
        )

    def test_env_var_overrides_root_but_keeps_version_segment(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {"KS_REPLAY_DIR": tmp}, clear=False):
                self.assertEqual(replay_dir("v1"), Path(tmp) / "v1")
                self.assertEqual(replay_dir("v9"), Path(tmp) / "v9")

    def test_env_var_absent_falls_back_to_default_root(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("KS_REPLAY_DIR", None)
            self.assertEqual(
                replay_dir("v1"),
                paths_module._DEFAULT_REPLAY_ROOT / "v1",  # noqa: SLF001  (own module's helper, test-only)
            )


class SharedDirTests(unittest.TestCase):
    """shared_dir() (T11): the one vault-clone/snapshot-db/vector-cache
    location every dataset version (v1, v2, ...) reads, resolved the same
    way replay_dir() resolves its root."""

    def test_default_is_repo_data_private_replay_shared(self) -> None:
        self.assertEqual(
            shared_dir(),
            PROJECT_ROOT / "data" / "private" / "replay" / "shared",
        )

    def test_env_var_overrides_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {"KS_REPLAY_DIR": tmp}, clear=False):
                self.assertEqual(shared_dir(), Path(tmp) / "shared")

    def test_env_var_absent_falls_back_to_default_root(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("KS_REPLAY_DIR", None)
            self.assertEqual(
                shared_dir(),
                paths_module._DEFAULT_REPLAY_ROOT / "shared",  # noqa: SLF001  (own module's helper, test-only)
            )

    def test_shares_the_same_root_as_replay_dir(self) -> None:
        """shared_dir() and replay_dir(version) must be siblings under the
        same root -- this is the whole point (one clone/db/cache reused by
        every version), not two independently-redirectable locations."""
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {"KS_REPLAY_DIR": tmp}, clear=False):
                self.assertEqual(shared_dir().parent, replay_dir("v1").parent)
                self.assertEqual(shared_dir().parent, replay_dir("v2").parent)


if __name__ == "__main__":
    unittest.main()
