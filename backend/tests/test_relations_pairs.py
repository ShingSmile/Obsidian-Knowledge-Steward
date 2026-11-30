"""Tests for T06: eval/relations/build_pairs.py (+ backend/app/relations/materials.py
indirectly, through the same ``build_pairs()`` integration path).

``build_pairs.py`` is a CLI script (not an ``app.relations`` package module),
so it is loaded the same way ``test_relations_annotate.py`` loads
``eval/relations/annotate.py``: via ``importlib.util.spec_from_file_location``.

Three independent things are covered, in three test classes:

- ``FrontmatterAndIdHelperTests`` / these are plain unit tests of small pure
  helpers (frontmatter tags/properties extraction, folder-of-path, pair_id).
- ``BuildPairsTests``: ``build_pairs()`` end to end against one throwaway git
  repo (same style as test_relations_candidates.py), with a deterministic,
  offline fake vectorizer (task card: "单测一律用假向量器，不联网") -- no
  test here ever touches the network.
- ``CheckPairsTests``: ``check_pairs()`` against hand-built ``CandidatePair``
  fixtures written straight to a temp directory -- no git repo needed, since
  ``check_pairs()`` only ever reads already-frozen files.
- ``CliTests``: thin wiring coverage of ``main()`` -- the freeze/refuse/
  ``--new-version``/``--check`` behaviour the acceptance bullets ask for.
"""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from app.relations.contracts import (
    CandidatePair,
    Materials,
    NoteVersion,
    RecallChannelHit,
    RecallInfo,
)
from app.relations.jsonl import append_jsonl
from app.relations.ledger import Ledger
from app.relations.manifest import sha256_file
from app.relations.snapshot import EmbedCache, EmbeddingConfig
from app.relations.timeline import PoolEntry, build_lineage
from app.retrieval.embeddings import EmbeddingBatchResult

UTC = timezone.utc

_CLI_ROOT = Path(__file__).resolve().parents[2]
_CLI_PATH = _CLI_ROOT / "eval" / "relations" / "build_pairs.py"


def _load_cli_module() -> object:
    spec = importlib.util.spec_from_file_location("relations_build_pairs_cli", _CLI_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"unable to load CLI module from {_CLI_PATH}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# ---------------------------------------------------------------------------
# git fixture helpers (duplicated from test_relations_candidates.py's own
# pattern; each relation test file keeps its own small throwaway-repo
# helpers rather than importing another test module's private ones).
# ---------------------------------------------------------------------------


def _run_git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )


def _init_repo(repo: Path) -> None:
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


def _commit(repo: Path, *, when: str, message: str = "commit") -> str:
    _run_git(repo, "add", "-A")
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-q", "-m", message],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
        env=_git_env(when),
    )
    return _run_git(repo, "rev-parse", "HEAD").stdout.strip()


# ---------------------------------------------------------------------------
# Fake vectorizer: a per-character bucket hash (same formula as
# test_relations_candidates.py's own), picked deliberately *not* to be a
# marker lookup table here -- this file is testing build_pairs()'s own
# structural rules (cutoffs, snapshot/time invariants, freeze/check), not
# cosine-ranking precision (already pinned down in
# test_relations_materials.py / test_relations_candidates.py), so distinct,
# non-colliding vectors per distinct text are all that's needed here.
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
    return EmbeddingConfig(
        provider="fake-provider", base_url="https://fake.example/v1", api_key="k", model=_FAKE_MODEL
    )


# ---------------------------------------------------------------------------
# FrontmatterAndIdHelperTests
# ---------------------------------------------------------------------------


class FrontmatterAndIdHelperTests(unittest.TestCase):
    def setUp(self) -> None:
        self.module = _load_cli_module()

    def test_inline_list_tags_and_other_keys_become_properties(self) -> None:
        raw = "---\ntags: [a, b]\nstatus: draft\naliases: [x]\ndate: 2026-01-01\n---\n\n# T\n\nbody\n"
        tags, properties = self.module.parse_frontmatter_tags_and_properties(raw)
        self.assertEqual(tags, ["a", "b"])
        self.assertEqual(properties, {"status": "draft", "date": "2026-01-01"})
        self.assertNotIn("aliases", properties)
        self.assertNotIn("tags", properties)

    def test_block_list_tags(self) -> None:
        raw = "---\ntags:\n  - foo\n  - bar\nstatus: active\n---\n\nbody\n"
        tags, properties = self.module.parse_frontmatter_tags_and_properties(raw)
        self.assertEqual(tags, ["foo", "bar"])
        self.assertEqual(properties, {"status": "active"})

    def test_scalar_tag_becomes_single_item_list(self) -> None:
        raw = "---\ntags: solo\n---\n\nbody\n"
        tags, _properties = self.module.parse_frontmatter_tags_and_properties(raw)
        self.assertEqual(tags, ["solo"])

    def test_no_frontmatter_returns_empty(self) -> None:
        tags, properties = self.module.parse_frontmatter_tags_and_properties("no frontmatter\nhere\n")
        self.assertEqual(tags, [])
        self.assertEqual(properties, {})

    def test_folder_of_root_is_empty_string_no_trailing_slash(self) -> None:
        self.assertEqual(self.module._folder_of("Note.md"), "")

    def test_folder_of_nested_path_has_no_trailing_slash(self) -> None:
        self.assertEqual(self.module._folder_of("inbox/sub/Note.md"), "inbox/sub")

    def test_make_pair_id_matches_t02_formula(self) -> None:
        import hashlib

        new_key, cand_key, commit = "n_aaaa", "n_bbbb", "c" * 40
        expected = "p_" + hashlib.sha1(f"{new_key}|{cand_key}|{commit}".encode("utf-8")).hexdigest()[:12]
        self.assertEqual(self.module.make_pair_id(new_key, cand_key, commit), expected)


# ---------------------------------------------------------------------------
# RenderReportTests -- _render_report() must count a pool note that
# recalled zero candidates (no CandidatePair exists for it at all) as "0
# 候选", not silently drop it from every table (a real bug caught and fixed
# while writing this task: counting only over `pairs` can never see a note
# that never produced one).
# ---------------------------------------------------------------------------


class RenderReportTests(unittest.TestCase):
    def setUp(self) -> None:
        self.module = _load_cli_module()

    def test_pool_note_with_zero_candidates_is_counted_in_the_distribution(self) -> None:
        t0 = datetime(2026, 1, 1, tzinfo=UTC)
        t1 = datetime(2026, 1, 2, tzinfo=UTC)
        pool = [
            PoolEntry(
                note_key="n_has_one",
                first_add_commit="a" * 40,
                first_add_time=t0,
                content_commit="a" * 40,
                path="HasOne.md",
                snapshot_commit="s" * 40,
                split="dev",
            ),
            PoolEntry(
                note_key="n_has_zero",
                first_add_commit="b" * 40,
                first_add_time=t1,
                content_commit="b" * 40,
                path="HasZero.md",
                snapshot_commit="t" * 40,
                split="test",
            ),
        ]
        pair = _fixture_pair(
            pair_id="p_1",
            new_note_key="n_has_one",
            candidate_key="n_cand",
            split="dev",
            new_first_add_time=t0,
            candidate_first_add_time=datetime(2025, 12, 1, tzinfo=UTC),
        )
        report = self.module._render_report(run_id="r1", pairs=[pair], pool=pool, k_eval=5)

        self.assertIn("pool 笔记数: 2", report)
        self.assertIn("有候选的笔记数: 1", report)
        self.assertIn("| 0 | 1 |", report)  # one pool note has exactly 0 candidates
        self.assertIn("| 1 | 1 |", report)  # one pool note has exactly 1 candidate
        self.assertIn("| n_has_zero | test | 0 |", report)
        self.assertIn("| n_has_one | dev | 1 |", report)


# ---------------------------------------------------------------------------
# BuildPairsTests
# ---------------------------------------------------------------------------

_SHARED_ALIAS = "共享别名一"
_SECOND_ALIAS = "乙的别名"


def _lib_note(letter: str, *, extra_aliases: list[str] | None = None) -> str:
    aliases = [_SHARED_ALIAS, *(extra_aliases or [])]
    aliases_yaml = ", ".join(f'"{a}"' for a in aliases)
    return (
        f"---\naliases: [{aliases_yaml}]\ntags: [lib]\nstatus: kept\n---\n\n"
        f"# Lib{letter}\n\n这是 Lib{letter} 的填充内容。" + (f"填充{letter}。" * 20) + "\n"
    )


class BuildPairsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.module = _load_cli_module()

        self._temp_dir_ctx = tempfile.TemporaryDirectory()
        self.temp_dir = Path(self._temp_dir_ctx.name)
        self.addCleanup(self._temp_dir_ctx.cleanup)

        self.repo = self.temp_dir / "vault-clone"
        self.repo.mkdir()
        _init_repo(self.repo)

        # 6 pre-existing library notes, all sharing _SHARED_ALIAS with New1.
        for letter in "ABCDEF":
            extra = [_SECOND_ALIAS] if letter == "A" else None
            _write(self.repo, f"Lib{letter}.md", _lib_note(letter, extra_aliases=extra))
        self.commit0 = _commit(self.repo, when="2026-01-01T00:00:00+00:00")

        # New1: title matches _SHARED_ALIAS (recalls all 6 Lib notes) and
        # also carries _SECOND_ALIAS (so it can later be recalled *by*
        # New2, alongside LibA).
        _write(
            self.repo,
            "New1.md",
            f'---\naliases: ["{_SECOND_ALIAS}"]\n---\n\n# {_SHARED_ALIAS}\n\n'
            + ("New1 的正文内容。" * 20)
            + "\n",
        )
        self.commit1 = _commit(self.repo, when="2026-01-02T00:00:00+00:00")

        # New2: title matches _SECOND_ALIAS -- recalls LibA and New1 (both
        # carry that alias), not the other Lib notes.
        _write(self.repo, "New2.md", f"# {_SECOND_ALIAS}\n\n" + ("New2 的正文内容。" * 20) + "\n")
        self.commit2 = _commit(self.repo, when="2026-01-03T00:00:00+00:00")

        lineages = build_lineage(self.repo)
        self.note_key_by_path = {lineage.first_path: key for key, lineage in lineages.items()}

        def _snapshot_commit_of(commit: str) -> str:
            return _run_git(self.repo, "rev-parse", f"{commit}^1").stdout.strip()

        self.pool = [
            PoolEntry(
                note_key=self.note_key_by_path["New1.md"],
                first_add_commit=self.commit1,
                first_add_time=datetime(2026, 1, 2, tzinfo=UTC),
                content_commit=self.commit1,
                path="New1.md",
                snapshot_commit=_snapshot_commit_of(self.commit1),
                split="dev",
            ),
            PoolEntry(
                note_key=self.note_key_by_path["New2.md"],
                first_add_commit=self.commit2,
                first_add_time=datetime(2026, 1, 3, tzinfo=UTC),
                content_commit=self.commit2,
                path="New2.md",
                snapshot_commit=_snapshot_commit_of(self.commit2),
                split="test",
            ),
        ]

        self.db_path = self.temp_dir / "snapshot.sqlite3"
        self.cache = EmbedCache(self.temp_dir / "embed_cache.sqlite3")
        self.addCleanup(self.cache.close)
        self.ledger = Ledger(self.temp_dir / "ledger.jsonl")

    def _build_pairs(self, **overrides):
        from app.relations.snapshot import CachedEmbedder

        embedder = CachedEmbedder(_embedding_config(), self.cache, self.ledger, "run-1")
        kwargs = dict(
            clone=self.repo,
            db=self.db_path,
            embedder=embedder,
            embed_cache=self.cache,
            embed_model=_FAKE_MODEL,
            exclude_dirs=(),
            dataset_version="replay-v1",
        )
        kwargs.update(overrides)
        original_head = _run_git(self.repo, "rev-parse", "HEAD").stdout.strip()
        with mock.patch("app.relations.snapshot.embed_texts", side_effect=_fake_embed_texts):
            try:
                return self.module.build_pairs(self.pool, **kwargs)
            finally:
                self.module.checkout(self.repo, original_head)

    def test_candidate_count_capped_at_default_k_eval_of_5(self) -> None:
        pairs = self._build_pairs()
        new1_key = self.note_key_by_path["New1.md"]
        new1_pairs = [pair for pair in pairs if pair.new_note.note_key == new1_key]
        # 6 Lib notes are all available candidates for New1; k_eval defaults
        # to 5, so exactly 5 (not 6, not padded) must be frozen.
        self.assertEqual(len(new1_pairs), 5)

    def test_every_candidate_predates_its_new_note_and_shares_one_snapshot(self) -> None:
        pairs = self._build_pairs()
        by_note: dict[str, list[CandidatePair]] = {}
        for pair in pairs:
            by_note.setdefault(pair.new_note.note_key, []).append(pair)
            self.assertLess(pair.candidate.first_add_time, pair.new_note.first_add_time)
        for group in by_note.values():
            self.assertEqual(len({pair.snapshot_commit for pair in group}), 1)

    def test_pair_id_dataset_version_and_split_match_pool(self) -> None:
        pairs = self._build_pairs()
        new1_key = self.note_key_by_path["New1.md"]
        pool_split = {entry.note_key: entry.split for entry in self.pool}
        for pair in pairs:
            self.assertEqual(pair.dataset_version, "replay-v1")
            self.assertEqual(pair.split, pool_split[pair.new_note.note_key])
            expected_id = self.module.make_pair_id(
                pair.new_note.note_key, pair.candidate.note_key, pair.snapshot_commit
            )
            self.assertEqual(pair.pair_id, expected_id)
            if pair.new_note.note_key == new1_key:
                self.assertEqual(pair.snapshot_commit, self.pool[0].snapshot_commit)

    def test_earlier_new_note_can_be_recalled_as_a_later_new_notes_candidate(self) -> None:
        pairs = self._build_pairs()
        new1_key = self.note_key_by_path["New1.md"]
        new2_key = self.note_key_by_path["New2.md"]
        liba_key = self.note_key_by_path["LibA.md"]

        new2_candidate_keys = {pair.candidate.note_key for pair in pairs if pair.new_note.note_key == new2_key}
        self.assertLessEqual(len(new2_candidate_keys), 5)
        self.assertIn(liba_key, new2_candidate_keys)
        self.assertIn(new1_key, new2_candidate_keys)

    def test_folder_tags_and_properties_populated_on_frozen_notes(self) -> None:
        pairs = self._build_pairs()
        new1_key = self.note_key_by_path["New1.md"]
        new1_pairs = [pair for pair in pairs if pair.new_note.note_key == new1_key]
        self.assertTrue(new1_pairs)
        for pair in new1_pairs:
            self.assertEqual(pair.candidate.folder, "")  # root-level fixture paths
            self.assertIn("lib", pair.candidate.tags)
            self.assertEqual(pair.candidate.properties.get("status"), "kept")

    def test_materials_are_populated_on_every_frozen_pair(self) -> None:
        pairs = self._build_pairs()
        for pair in pairs:
            self.assertTrue(pair.materials.new_note_text)
            self.assertTrue(pair.materials.candidate_summary)

    def test_k_recall_is_applied_before_k_eval_cutoff(self) -> None:
        # k_recall=3 forces recall() itself down to 3 of New1's 6 available
        # candidates; k_eval=2 then cuts that down to 2 -- both cutoffs
        # exercised distinctly in one call.
        pairs = self._build_pairs(k_recall=3, k_eval=2)
        new1_key = self.note_key_by_path["New1.md"]
        new1_pairs = [pair for pair in pairs if pair.new_note.note_key == new1_key]
        self.assertEqual(len(new1_pairs), 2)

    def test_clone_left_checked_out_at_a_pool_notes_snapshot_commit_is_fine_for_next_call(self) -> None:
        # Calling build_pairs() twice in a row (same repo/db/cache) must not
        # error out just because the clone was left checked out somewhere
        # other than its original HEAD by the first call.
        first = self._build_pairs()
        second = self._build_pairs()
        self.assertEqual(len(first), len(second))


# ---------------------------------------------------------------------------
# CheckPairsTests -- no git repo needed; check_pairs() only reads already-
# frozen files.
# ---------------------------------------------------------------------------


def _fixture_pair(
    *,
    pair_id: str,
    new_note_key: str,
    candidate_key: str,
    split: str = "dev",
    snapshot_commit: str = "s" * 40,
    new_first_add_time: datetime,
    candidate_first_add_time: datetime,
    dataset_version: str = "replay-v1",
) -> CandidatePair:
    new_note = NoteVersion(
        note_key=new_note_key,
        path=f"{new_note_key}.md",
        title=new_note_key,
        commit="n" * 40,
        first_add_time=new_first_add_time,
        folder="",
        content="new body",
        char_count=8,
    )
    candidate = NoteVersion(
        note_key=candidate_key,
        path=f"{candidate_key}.md",
        title=candidate_key,
        commit="c" * 40,
        first_add_time=candidate_first_add_time,
        folder="",
        content="candidate body",
        char_count=14,
    )
    return CandidatePair(
        pair_id=pair_id,
        dataset_version=dataset_version,
        split=split,  # type: ignore[arg-type]
        snapshot_commit=snapshot_commit,
        new_note=new_note,
        candidate=candidate,
        recall=RecallInfo(
            fused_rank=1, fused_score=1.0, channels=[RecallChannelHit(channel="title", rank=1, score=1.0)]
        ),
        materials=Materials(
            new_note_text="new body", new_note_truncated=False, candidate_summary="candidate summary"
        ),
    )


class CheckPairsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.module = _load_cli_module()
        self._temp_dir_ctx = tempfile.TemporaryDirectory()
        self.dir = Path(self._temp_dir_ctx.name)
        self.addCleanup(self._temp_dir_ctx.cleanup)
        self.t0 = datetime(2026, 1, 1, tzinfo=UTC)
        self.t1 = datetime(2026, 1, 2, tzinfo=UTC)

    def _freeze(self, pairs: list[CandidatePair]) -> Path:
        pairs_path = self.dir / "pairs.jsonl"
        append_jsonl(pairs_path, pairs)
        digest = sha256_file(pairs_path)
        (self.dir / "pairs.sha256").write_text(f"{digest}  pairs.jsonl\n", encoding="utf-8")
        return pairs_path

    def _write_pool(self, entries: list[PoolEntry]) -> Path:
        pool_path = self.dir / "pool.jsonl"
        append_jsonl(pool_path, entries)
        return pool_path

    def _pool_entry(self, *, note_key: str, first_add_time: datetime, split: str) -> PoolEntry:
        return PoolEntry(
            note_key=note_key,
            first_add_commit="a" * 40,
            first_add_time=first_add_time,
            content_commit="a" * 40,
            path="New.md",
            snapshot_commit="s" * 40,
            split=split,  # type: ignore[arg-type]
        )

    def test_ok_when_everything_consistent(self) -> None:
        pair = _fixture_pair(
            pair_id="p_1",
            new_note_key="n_new",
            candidate_key="n_cand",
            split="dev",
            new_first_add_time=self.t1,
            candidate_first_add_time=self.t0,
        )
        self._freeze([pair])
        pool_path = self._write_pool([self._pool_entry(note_key="n_new", first_add_time=self.t1, split="dev")])
        problems = self.module.check_pairs(self.dir, pool_path=pool_path)
        self.assertEqual(problems, [])

    def test_missing_pairs_file_reports_one_problem(self) -> None:
        problems = self.module.check_pairs(self.dir)
        self.assertEqual(len(problems), 1)

    def test_detects_tampered_pairs_file(self) -> None:
        pair = _fixture_pair(
            pair_id="p_1",
            new_note_key="n_new",
            candidate_key="n_cand",
            new_first_add_time=self.t1,
            candidate_first_add_time=self.t0,
        )
        pairs_path = self._freeze([pair])
        pool_path = self._write_pool([self._pool_entry(note_key="n_new", first_add_time=self.t1, split="dev")])

        # Tamper with pairs.jsonl *after* pairs.sha256 was written.
        with pairs_path.open("a", encoding="utf-8") as handle:
            handle.write(
                pair.model_copy(update={"pair_id": "p_injected"}).model_dump_json() + "\n"
            )

        problems = self.module.check_pairs(self.dir, pool_path=pool_path)
        self.assertTrue(any("哈希" in problem or "sha256" in problem for problem in problems))

    def test_detects_candidate_count_over_k_eval(self) -> None:
        pairs = [
            _fixture_pair(
                pair_id=f"p_{i}",
                new_note_key="n_new",
                candidate_key=f"n_cand{i}",
                new_first_add_time=self.t1,
                candidate_first_add_time=self.t0,
            )
            for i in range(6)
        ]
        self._freeze(pairs)
        pool_path = self._write_pool([self._pool_entry(note_key="n_new", first_add_time=self.t1, split="dev")])
        problems = self.module.check_pairs(self.dir, pool_path=pool_path, k_eval=5)
        self.assertTrue(any("候选数" in problem for problem in problems))

    def test_detects_snapshot_commit_mismatch_within_group(self) -> None:
        pair1 = _fixture_pair(
            pair_id="p_1",
            new_note_key="n_new",
            candidate_key="n_cand1",
            snapshot_commit="s" * 40,
            new_first_add_time=self.t1,
            candidate_first_add_time=self.t0,
        )
        pair2 = _fixture_pair(
            pair_id="p_2",
            new_note_key="n_new",
            candidate_key="n_cand2",
            snapshot_commit="t" * 40,
            new_first_add_time=self.t1,
            candidate_first_add_time=self.t0,
        )
        self._freeze([pair1, pair2])
        pool_path = self._write_pool([self._pool_entry(note_key="n_new", first_add_time=self.t1, split="dev")])
        problems = self.module.check_pairs(self.dir, pool_path=pool_path)
        self.assertTrue(any("快照" in problem for problem in problems))

    def test_detects_split_mismatch_against_pool(self) -> None:
        pair = _fixture_pair(
            pair_id="p_1",
            new_note_key="n_new",
            candidate_key="n_cand",
            split="dev",
            new_first_add_time=self.t1,
            candidate_first_add_time=self.t0,
        )
        self._freeze([pair])
        # Pool says this note_key is "test", but the frozen pair says "dev".
        pool_path = self._write_pool([self._pool_entry(note_key="n_new", first_add_time=self.t1, split="test")])
        problems = self.module.check_pairs(self.dir, pool_path=pool_path)
        self.assertTrue(any("split" in problem for problem in problems))

    def test_detects_candidate_not_earlier_than_new_note(self) -> None:
        pair = _fixture_pair(
            pair_id="p_1",
            new_note_key="n_new",
            candidate_key="n_cand",
            new_first_add_time=self.t0,
            candidate_first_add_time=self.t1,  # candidate is *later* -- invalid
        )
        self._freeze([pair])
        pool_path = self._write_pool([self._pool_entry(note_key="n_new", first_add_time=self.t0, split="dev")])
        problems = self.module.check_pairs(self.dir, pool_path=pool_path)
        self.assertTrue(any("入库时间" in problem for problem in problems))


# ---------------------------------------------------------------------------
# CliTests -- thin wiring coverage of main(): freeze / refuse / --new-version
# / --check.
# ---------------------------------------------------------------------------


def _write_cli_fixture(root: Path) -> dict:
    """``root`` becomes KS_REPLAY_DIR: root/replay_config.json +
    root/shared/vault-clone (T11: shared across versions) + root/v1/pool.jsonl."""
    root.mkdir(parents=True, exist_ok=True)
    (root / "replay_config.json").write_text(json.dumps({"exclude_dirs": []}), encoding="utf-8")

    v1 = root / "v1"
    v1.mkdir(parents=True, exist_ok=True)
    shared = root / "shared"
    shared.mkdir(parents=True, exist_ok=True)
    clone = shared / "vault-clone"
    clone.mkdir()
    _init_repo(clone)
    _write(clone, "Lib.md", '---\naliases: ["共享别名"]\n---\n\n# Lib\n\n' + ("填充内容。" * 20) + "\n")
    commit0 = _commit(clone, when="2026-01-01T00:00:00+00:00")
    _write(clone, "New1.md", "# 共享别名\n\n" + ("正文内容。" * 20) + "\n")
    commit1 = _commit(clone, when="2026-01-02T00:00:00+00:00")

    lineages = build_lineage(clone)
    note_key = next(key for key, lineage in lineages.items() if lineage.first_path == "New1.md")
    snapshot_commit = _run_git(clone, "rev-parse", f"{commit1}^1").stdout.strip()

    pool_entry = PoolEntry(
        note_key=note_key,
        first_add_commit=commit1,
        first_add_time=datetime(2026, 1, 2, tzinfo=UTC),
        content_commit=commit1,
        path="New1.md",
        snapshot_commit=snapshot_commit,
        split="dev",
    )
    append_jsonl(v1 / "pool.jsonl", [pool_entry])

    return {"root": root, "clone": clone, "commit0": commit0, "commit1": commit1, "note_key": note_key}


_CLI_ENV_EXTRA = {
    "KS_RELATION_EMBED_PROVIDER": "fake-provider",
    "KS_RELATION_EMBED_BASE_URL": "https://fake.example/v1",
    "KS_RELATION_EMBED_MODEL": _FAKE_MODEL,
    "KS_RELATION_EMBED_API_KEY": "k",
}


class CliTests(unittest.TestCase):
    def setUp(self) -> None:
        self.module = _load_cli_module()
        self._temp_dir_ctx = tempfile.TemporaryDirectory()
        self.temp_dir = Path(self._temp_dir_ctx.name)
        self.addCleanup(self._temp_dir_ctx.cleanup)
        self.root = self.temp_dir / "replay"
        _write_cli_fixture(self.root)
        self._env_patch = mock.patch.dict(
            os.environ, {"KS_REPLAY_DIR": str(self.root), **_CLI_ENV_EXTRA}, clear=False
        )
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)
        self._embed_patch = mock.patch("app.relations.snapshot.embed_texts", side_effect=_fake_embed_texts)
        self._embed_patch.start()
        self.addCleanup(self._embed_patch.stop)

    def test_first_run_succeeds_and_writes_frozen_files(self) -> None:
        exit_code = self.module.main([])
        self.assertEqual(exit_code, 0)
        v1 = self.root / "v1"
        self.assertTrue((v1 / "pairs.jsonl").exists())
        self.assertTrue((v1 / "pairs.sha256").exists())
        self.assertTrue((v1 / "pairs_report.md").exists())

    def test_rerun_without_new_version_is_refused_nonzero(self) -> None:
        first_exit = self.module.main([])
        self.assertEqual(first_exit, 0)
        second_exit = self.module.main([])
        self.assertEqual(second_exit, 1)
        # Must not have touched the already-frozen file.
        pairs_text_after_first = (self.root / "v1" / "pairs.jsonl").read_text(encoding="utf-8")
        third_exit = self.module.main([])
        self.assertEqual(third_exit, 1)
        self.assertEqual((self.root / "v1" / "pairs.jsonl").read_text(encoding="utf-8"), pairs_text_after_first)

    def test_new_version_writes_a_fresh_directory_after_freeze(self) -> None:
        first_exit = self.module.main([])
        self.assertEqual(first_exit, 0)
        second_exit = self.module.main(["--new-version", "v2"])
        self.assertEqual(second_exit, 0)
        self.assertTrue((self.root / "v1" / "v2" / "pairs.jsonl").exists())
        # The original v1/pairs.jsonl must be untouched by the v2 run.
        self.assertTrue((self.root / "v1" / "pairs.jsonl").exists())

    def test_check_prints_ok_and_exits_zero_on_a_fresh_freeze(self) -> None:
        import contextlib
        import io

        exit_code = self.module.main([])
        self.assertEqual(exit_code, 0)

        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            check_exit_code = self.module.main(["--check"])
        self.assertEqual(check_exit_code, 0)
        self.assertEqual(buffer.getvalue().strip(), "OK")

    def test_check_detects_a_tampered_pairs_file_and_exits_nonzero(self) -> None:
        exit_code = self.module.main([])
        self.assertEqual(exit_code, 0)

        pairs_path = self.root / "v1" / "pairs.jsonl"
        with pairs_path.open("a", encoding="utf-8") as handle:
            handle.write("not valid json\n")

        check_exit_code = self.module.main(["--check"])
        self.assertEqual(check_exit_code, 1)

    def test_clone_is_restored_to_its_original_head_after_a_run(self) -> None:
        clone = self.root / "shared" / "vault-clone"
        original_head = _run_git(clone, "rev-parse", "HEAD").stdout.strip()
        exit_code = self.module.main([])
        self.assertEqual(exit_code, 0)
        head_after = _run_git(clone, "rev-parse", "HEAD").stdout.strip()
        self.assertEqual(head_after, original_head)


# ===========================================================================
# T13: v2 section pairs
# ===========================================================================


def _section_v2(text: str, *, section_id: str):
    from app.indexing.models import SectionV2

    return SectionV2(section_id=section_id, start_line=1, end_line=2, text=text, char_count=len(text))


def _body(n_chars: int) -> str:
    """Exactly ``n_chars`` non-whitespace body characters, wrapped over lines."""
    raw = ("甲乙丙丁戊己庚辛壬癸" * (n_chars // 10 + 1))[:n_chars]
    return "\n".join(raw[i : i + 40] for i in range(0, len(raw), 40))


class SectionSamplingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.module = _load_cli_module()

    def test_body_chars_drop_heading_lines_and_whitespace(self) -> None:
        text = "## 小节标题\n\n" + _body(150)
        self.assertEqual(self.module.new_section_body_chars(text), 150)

    def test_threshold_is_150_inclusive(self) -> None:
        sections = [
            _section_v2("## 一\n\n" + _body(149), section_id="s149"),
            _section_v2("## 二\n\n" + _body(150), section_id="s150"),
        ]
        eligible = self.module.eligible_sections(sections)
        self.assertEqual([section.section_id for section in eligible], ["s150"])

    def test_section_that_only_reaches_150_with_frontmatter_is_not_eligible(self) -> None:
        frontmatter = "---\n" + "\n".join(f"key{index}: 一个相当长的属性值用来凑字数" for index in range(12)) + "\n---\n"
        text = frontmatter + "\n" + _body(100)
        # Counted naively (frontmatter included) it clears 150 easily ...
        self.assertGreaterEqual(self.module.section_body_char_count(text), 150)
        # ... but the T13 body count strips the frontmatter first.
        self.assertEqual(self.module.new_section_body_chars(text), 100)
        self.assertEqual(self.module.eligible_sections([_section_v2(text, section_id="fm")]), [])
        # A section that is nothing but a frontmatter block counts 0.
        self.assertEqual(self.module.new_section_body_chars(frontmatter.rstrip()), 0)

    def test_only_eligible_sections_are_drawn_at_most_two_in_document_order(self) -> None:
        sections = []
        for index in range(8):
            chars = 200 if index % 2 == 0 else 50  # even positions eligible
            sections.append(_section_v2(f"## 节{index}\n\n" + _body(chars), section_id=f"s{index}"))
        eligible_ids = ["s0", "s2", "s4", "s6"]
        for note_key in ("n_a", "n_b", "n_c", "n_d", "n_e"):
            picked = self.module.sample_sections(sections, note_key=note_key)
            ids = [section.section_id for section in picked]
            self.assertEqual(len(ids), 2)
            self.assertTrue(set(ids) <= set(eligible_ids))
            self.assertEqual(ids, sorted(ids, key=eligible_ids.index))  # document order

    def test_draw_matches_the_seeded_formula_and_is_reproducible(self) -> None:
        import random

        sections = [_section_v2(f"## 节{i}\n\n" + _body(200), section_id=f"s{i}") for i in range(10)]
        note_key = "n_0123456789ab"
        expected_positions = sorted(random.Random(f"20261129:{note_key}").sample(range(10), 2))
        first = self.module.sample_sections(sections, note_key=note_key)
        second = self.module.sample_sections(sections, note_key=note_key, seed=20261129)
        self.assertEqual([s.section_id for s in first], [f"s{i}" for i in expected_positions])
        self.assertEqual(first, second)

    def test_changing_the_seed_changes_the_draw(self) -> None:
        sections = [_section_v2(f"## 节{i}\n\n" + _body(200), section_id=f"s{i}") for i in range(10)]
        draws = {
            tuple(s.section_id for s in self.module.sample_sections(sections, note_key="n_x", seed=seed))
            for seed in (20261129, 1, 2, 3, 4, 5)
        }
        self.assertGreater(len(draws), 1)

    def test_fewer_eligible_than_two_takes_what_there_is_and_zero_stays_zero(self) -> None:
        one = [
            _section_v2("## 长\n\n" + _body(300), section_id="long"),
            _section_v2("## 短\n\n" + _body(20), section_id="short"),
        ]
        self.assertEqual([s.section_id for s in self.module.sample_sections(one, note_key="n_x")], ["long"])
        none = [_section_v2("## 短\n\n" + _body(20), section_id="short")]
        self.assertEqual(self.module.sample_sections(none, note_key="n_x"), [])

    def test_make_pair_id_v2_matches_the_card_formula(self) -> None:
        import hashlib

        parts = ("n_new", "section_aaa", "n_cand", "section_bbb", "c" * 40)
        expected = "p_" + hashlib.sha1("|".join(parts).encode("utf-8")).hexdigest()[:12]
        self.assertEqual(self.module.make_pair_id_v2(*parts), expected)
        # Section ids are part of the identity.
        self.assertNotEqual(self.module.make_pair_id_v2("n_new", "section_zzz", *parts[2:]), expected)

    def test_dated_filename_detection(self) -> None:
        self.assertTrue(self.module.is_dated_filename("日记/2026-07-16.md"))
        self.assertTrue(self.module.is_dated_filename("周报 20260716 草稿.md"))
        self.assertFalse(self.module.is_dated_filename("2026-07-16/普通笔记.md"))  # folder only
        self.assertFalse(self.module.is_dated_filename("编号123456789.md"))
        self.assertFalse(self.module.is_dated_filename("普通笔记.md"))


def _filler(tag: str, sentences: int = 40) -> str:
    return "".join(f"{tag}相关的第{index}句话。" for index in range(sentences))


def _v2_new_note_one() -> str:
    return (
        "# 新笔记一\n\n"
        "## 复盘\n\n" + _filler("复盘") + "\n\n"
        "## 第二节\n\n" + _filler("第二") + "\n\n"
        "## 第三节\n\n" + _filler("第三") + "\n\n"
        "## 短节\n\n很短。\n"
    )


class BuildPairsV2Tests(unittest.TestCase):
    def setUp(self) -> None:
        self.module = _load_cli_module()
        self._temp_dir_ctx = tempfile.TemporaryDirectory()
        self.temp_dir = Path(self._temp_dir_ctx.name)
        self.addCleanup(self._temp_dir_ctx.cleanup)
        # parse_new_note_stable() writes under shared_dir(): keep it in the temp dir.
        env_patch = mock.patch.dict(os.environ, {"KS_REPLAY_DIR": str(self.temp_dir / "replay")}, clear=False)
        env_patch.start()
        self.addCleanup(env_patch.stop)

        self.repo = self.temp_dir / "vault-clone"
        self.repo.mkdir()
        _init_repo(self.repo)
        for letter, tag in zip("ABCD", ("苹果", "香蕉", "樱桃", "葡萄")):
            _write(
                self.repo,
                f"Lib{letter}.md",
                f"# 库笔记{letter}\n\n## 复盘\n\n" + _filler(tag) + "\n\n## 计划\n\n" + _filler(tag + "计划") + "\n",
            )
        _commit(self.repo, when="2026-01-01T00:00:00+00:00")
        _write(self.repo, "New1.md", _v2_new_note_one())
        commit1 = _commit(self.repo, when="2026-01-02T00:00:00+00:00")
        _write(self.repo, "New2.md", "# 新笔记二\n\n只有很短的一段。\n")
        commit2 = _commit(self.repo, when="2026-01-03T00:00:00+00:00")
        _write(self.repo, "New3.md", "# 新笔记三\n\n## 复盘\n\n" + _filler("复盘") + "\n")
        commit3 = _commit(self.repo, when="2026-01-04T00:00:00+00:00")

        lineages = build_lineage(self.repo)
        self.key = {lineage.first_path: key for key, lineage in lineages.items()}

        def entry(path: str, commit: str, day: int, split: str) -> PoolEntry:
            return PoolEntry(
                note_key=self.key[path],
                first_add_commit=commit,
                first_add_time=datetime(2026, 1, day, tzinfo=UTC),
                content_commit=commit,
                path=path,
                snapshot_commit=_run_git(self.repo, "rev-parse", f"{commit}^1").stdout.strip(),
                split=split,  # type: ignore[arg-type]
            )

        # Deliberately not in time order: build_pairs_v2 must sort.
        self.pool = [
            entry("New3.md", commit3, 4, "test"),
            entry("New1.md", commit1, 2, "dev"),
            entry("New2.md", commit2, 3, "dev"),
        ]
        self.db_path = self.temp_dir / "snapshot.sqlite3"
        self.cache = EmbedCache(self.temp_dir / "embed_cache.sqlite3")
        self.addCleanup(self.cache.close)
        self.ledger = Ledger(self.temp_dir / "ledger.jsonl")

    def _build(self, **overrides):
        from app.relations.snapshot import CachedEmbedder

        embedder = CachedEmbedder(_embedding_config(), self.cache, self.ledger, "run-v2")
        kwargs = dict(
            clone=self.repo,
            db=self.db_path,
            embedder=embedder,
            embed_cache=self.cache,
            embed_model=_FAKE_MODEL,
            exclude_dirs=(),
        )
        kwargs.update(overrides)
        original_head = _run_git(self.repo, "rev-parse", "HEAD").stdout.strip()
        with mock.patch("app.relations.snapshot.embed_texts", side_effect=_fake_embed_texts):
            try:
                return self.module.build_pairs_v2(self.pool, **kwargs)
            finally:
                self.module.checkout(self.repo, original_head)

    def test_structure_ids_and_limits(self) -> None:
        result = self._build()
        pairs = result.pairs
        self.assertTrue(pairs)
        pool_split = {entry.note_key: entry.split for entry in self.pool}
        by_section: dict[tuple[str, str], list[CandidatePair]] = {}
        sections_by_note: dict[str, set[str]] = {}
        for pair in pairs:
            self.assertIsNotNone(pair.new_section)
            self.assertIsNotNone(pair.candidate_section)
            self.assertEqual(pair.dataset_version, "replay-v2")
            self.assertEqual(pair.split, pool_split[pair.new_note.note_key])
            self.assertNotEqual(pair.candidate.note_key, pair.new_note.note_key)
            self.assertLess(pair.candidate.first_add_time, pair.new_note.first_add_time)
            self.assertEqual(
                pair.pair_id,
                self.module.make_pair_id_v2(
                    pair.new_note.note_key,
                    pair.new_section.section_id,
                    pair.candidate.note_key,
                    pair.candidate_section.section_id,
                    pair.snapshot_commit,
                ),
            )
            self.assertGreaterEqual(self.module.new_section_body_chars(pair.new_section.text), 150)
            # Candidate section is a real piece of the candidate's frozen text.
            self.assertIn(pair.candidate_section.text.split("\n")[0], pair.candidate.content)
            self.assertEqual(len(pair.materials.candidate_segments), 1)
            self.assertEqual(pair.materials.candidate_segments[0].text, pair.candidate_section.text[:1500])
            by_section.setdefault((pair.new_note.note_key, pair.new_section.section_id), []).append(pair)
            sections_by_note.setdefault(pair.new_note.note_key, set()).add(pair.new_section.section_id)
        for group in by_section.values():
            self.assertLessEqual(len(group), 3)
            self.assertLessEqual(max(Counter(p.candidate.note_key for p in group).values()), 2)
            self.assertEqual([p.recall.fused_rank for p in group], sorted(p.recall.fused_rank for p in group))
        for section_ids in sections_by_note.values():
            self.assertLessEqual(len(section_ids), 2)
        self.assertEqual(len(set(p.pair_id for p in pairs)), len(pairs))

    def test_order_is_note_time_then_section_document_order_then_rank(self) -> None:
        result = self._build()
        note_order = [p.new_note.note_key for p in result.pairs]
        first_seen = list(dict.fromkeys(note_order))
        self.assertEqual(first_seen, [self.key["New1.md"], self.key["New3.md"]])  # New2 has no eligible section
        sampled_order = [s.section_id for s in result.sections if s.note_key == self.key["New1.md"]]
        pair_section_order = list(
            dict.fromkeys(p.new_section.section_id for p in result.pairs if p.new_note.note_key == self.key["New1.md"])
        )
        self.assertEqual(pair_section_order, sampled_order)

    def test_new_note_with_no_eligible_section_records_zero(self) -> None:
        result = self._build()
        stats = {note.note_key: note for note in result.notes}
        self.assertEqual(len(result.notes), 3)
        new2 = stats[self.key["New2.md"]]
        self.assertEqual((new2.n_eligible, new2.n_sampled), (0, 0))
        new1 = stats[self.key["New1.md"]]
        self.assertEqual((new1.n_sections, new1.n_eligible, new1.n_sampled), (4, 3, 2))
        self.assertFalse(any(p.new_note.note_key == self.key["New2.md"] for p in result.pairs))
        payload = self.module.pairs_stats_v2(result)
        self.assertEqual(payload["n_pool_notes"], 3)
        self.assertAlmostEqual(payload["sections_per_note"], (4 + 1 + 1) / 3)
        self.assertAlmostEqual(payload["eligible_sections_per_note"], (3 + 0 + 1) / 3)
        self.assertEqual(payload["n_pairs"], len(result.pairs))

    def test_recall_sections_called_with_k10_and_two_per_old_note(self) -> None:
        with mock.patch.object(self.module, "recall_sections", wraps=self.module.recall_sections) as spy:
            self._build()
        self.assertTrue(spy.call_args_list)
        for call in spy.call_args_list:
            self.assertEqual(call.kwargs["k"], 10)
            self.assertEqual(call.kwargs["max_per_note"], 2)
            self.assertIsNotNone(call.kwargs["embedder"])

    def test_earlier_new_note_can_be_a_later_ones_candidate(self) -> None:
        result = self._build()
        new3_candidates = {p.candidate.note_key for p in result.pairs if p.new_note.note_key == self.key["New3.md"]}
        self.assertIn(self.key["New1.md"], new3_candidates)

    def test_two_runs_give_byte_identical_pairs(self) -> None:
        first = [pair.model_dump_json() for pair in self._build().pairs]
        second = [pair.model_dump_json() for pair in self._build().pairs]
        self.assertEqual(first, second)

    def test_frozen_output_passes_check_v2(self) -> None:
        result = self._build()
        out = self.temp_dir / "out"
        out.mkdir()
        append_jsonl(out / "pairs.jsonl", result.pairs)
        (out / "pairs.sha256").write_text(f"{sha256_file(out / 'pairs.jsonl')}  pairs.jsonl\n", encoding="utf-8")
        pool_path = self.temp_dir / "pool.jsonl"
        append_jsonl(pool_path, self.pool)
        self.assertEqual(self.module.check_pairs_v2(out, pool_path=pool_path), [])
        report = self.module._render_report_v2(
            run_id="r", result=result, k_eval=3, seed=20261129, elapsed_s=1.0, ledger_rows=0, ledger_new_note_rows=0
        )
        self.assertIn(f"- 总对数: {len(result.pairs)}", report)
        self.assertIn("- 贡献 0 / 1 / 2 个章节的新笔记: 1 / 1 / 1 篇", report)


# -- check_pairs_v2: one "bad data is stopped" case per invariant ---------------

_T0 = datetime(2026, 1, 1, tzinfo=UTC)
_T1 = datetime(2026, 1, 2, tzinfo=UTC)
_NEW_SECTION_TEXT = "## 新节\n\n" + _body(200)
_CAND_SECTION_TEXT = "## 旧节\n\n旧的正文内容足够长了。"


def _v2_pair(
    module,  # noqa: ANN001
    *,
    new_key: str = "n_new",
    cand_key: str = "n_cand",
    new_section_id: str = "section_new1",
    cand_section_id: str = "section_c1",
    split: str = "dev",
    snapshot_commit: str = "s" * 40,
    new_time: datetime = _T1,
    cand_time: datetime = _T0,
    new_text: str = _NEW_SECTION_TEXT,
    cand_text: str = _CAND_SECTION_TEXT,
    new_content: str | None = None,
    cand_content: str | None = None,
    dataset_version: str = "replay-v2",
    pair_id: str | None = None,
    **updates,
) -> CandidatePair:
    from app.relations.contracts import SectionRef, Segment

    def note(key: str, when: datetime, content: str) -> NoteVersion:
        return NoteVersion(
            note_key=key, path=f"{key}.md", title=key, commit="c" * 40, first_add_time=when, folder="",
            content=content, char_count=len(content),
        )

    def section(section_id: str, text: str) -> SectionRef:
        return SectionRef(section_id=section_id, heading_path="H", start_line=3, end_line=9, text=text, char_count=len(text))

    pair = CandidatePair(
        pair_id=pair_id or module.make_pair_id_v2(new_key, new_section_id, cand_key, cand_section_id, snapshot_commit),
        dataset_version=dataset_version,
        split=split,  # type: ignore[arg-type]
        snapshot_commit=snapshot_commit,
        new_note=note(new_key, new_time, new_content if new_content is not None else "# 新\n\n" + new_text + "\n"),
        candidate=note(cand_key, cand_time, cand_content if cand_content is not None else "# 旧\n\n" + cand_text + "\n"),
        new_section=section(new_section_id, new_text),
        candidate_section=section(cand_section_id, cand_text),
        recall=RecallInfo(fused_rank=1, fused_score=0.03, channels=[RecallChannelHit(channel="bm25", rank=1, score=1.0)]),
        materials=Materials(
            new_note_text=new_text,
            new_note_truncated=False,
            new_outline="新",
            candidate_summary="旧",
            candidate_segments=[Segment(source="candidate", heading_path="H", start_line=3, end_line=9, text=cand_text)],
        ),
    )
    return pair.model_copy(update=updates) if updates else pair


class CheckPairsV2Tests(unittest.TestCase):
    def setUp(self) -> None:
        self.module = _load_cli_module()
        self._temp_dir_ctx = tempfile.TemporaryDirectory()
        self.dir = Path(self._temp_dir_ctx.name)
        self.addCleanup(self._temp_dir_ctx.cleanup)

    def _pair(self, **kwargs) -> CandidatePair:
        return _v2_pair(self.module, **kwargs)

    def _check(self, pairs: list[CandidatePair], *, pool: list[tuple[str, str]] | None = None) -> list[str]:
        pairs_path = self.dir / "pairs.jsonl"
        append_jsonl(pairs_path, pairs)
        (self.dir / "pairs.sha256").write_text(f"{sha256_file(pairs_path)}  pairs.jsonl\n", encoding="utf-8")
        pool_path = self.dir / "pool.jsonl"
        entries = [
            PoolEntry(
                note_key=key, first_add_commit="a" * 40, first_add_time=_T1, content_commit="a" * 40,
                path=f"{key}.md", snapshot_commit="s" * 40, split=split,  # type: ignore[arg-type]
            )
            for key, split in (pool if pool is not None else [("n_new", "dev")])
        ]
        append_jsonl(pool_path, entries)
        return self.module.check_pairs_v2(self.dir, pool_path=pool_path)

    def _assert_stopped(self, problems: list[str], rule_fragment: str, *, n_pairs: int | None = None) -> None:
        matching = [problem for problem in problems if rule_fragment in problem]
        self.assertTrue(matching, f"expected a problem mentioning {rule_fragment!r}, got {problems!r}")
        if n_pairs is not None:
            self.assertIn(f"{n_pairs} 对", matching[0])

    def _valid_set(self) -> list[CandidatePair]:
        return [
            self._pair(cand_section_id="section_c1"),
            self._pair(cand_section_id="section_c2"),
            self._pair(cand_key="n_cand2", cand_section_id="section_c3"),
            self._pair(new_section_id="section_new2", cand_section_id="section_c1"),
        ]

    def test_ok_when_everything_consistent(self) -> None:
        self.assertEqual(self._check(self._valid_set()), [])

    def test_missing_pairs_file(self) -> None:
        self.assertEqual(len(self.module.check_pairs_v2(self.dir, pool_path=self.dir / "pool.jsonl")), 1)

    def test_tampered_file_hash(self) -> None:
        pairs = self._valid_set()
        self._check(pairs)
        with (self.dir / "pairs.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(self._pair(cand_section_id="section_c9").model_dump_json() + "\n")
        pool_path = self.dir / "pool.jsonl"
        problems = self.module.check_pairs_v2(self.dir, pool_path=pool_path)
        self.assertTrue(any("哈希" in problem for problem in problems))

    def test_pair_without_sections(self) -> None:
        problems = self._check([self._pair(new_section=None), self._pair(cand_section_id="x2", candidate_section=None)])
        self._assert_stopped(problems, "每对都有两个章节", n_pairs=2)

    def test_wrong_dataset_version(self) -> None:
        self._assert_stopped(self._check([self._pair(dataset_version="replay-v1")]), "dataset_version", n_pairs=1)

    def test_candidate_is_the_new_note_itself(self) -> None:
        self._assert_stopped(self._check([self._pair(cand_key="n_new")]), "不是新笔记本身", n_pairs=1)

    def test_candidate_not_added_earlier(self) -> None:
        problems = self._check([self._pair(cand_time=_T1)])
        self._assert_stopped(problems, "首次入库早于新笔记", n_pairs=1)

    def test_more_than_three_candidates_for_one_new_section(self) -> None:
        pairs = [self._pair(cand_key=f"n_c{i}", cand_section_id=f"section_c{i}") for i in range(4)]
        self._assert_stopped(self._check(pairs), "候选数不超过上限", n_pairs=4)

    def test_three_candidates_from_one_old_note(self) -> None:
        pairs = [self._pair(cand_section_id=f"section_c{i}") for i in range(3)]
        self._assert_stopped(self._check(pairs), "同一篇旧笔记", n_pairs=3)

    def test_more_than_two_new_sections_per_new_note(self) -> None:
        pairs = [self._pair(new_section_id=f"section_new{i}") for i in range(3)]
        self._assert_stopped(self._check(pairs), "每篇新笔记 ≤2 个新章节", n_pairs=3)

    def test_split_disagrees_with_pool(self) -> None:
        self._assert_stopped(self._check([self._pair(split="test")]), "split 与 pool 一致", n_pairs=1)

    def test_new_note_missing_from_pool(self) -> None:
        self._assert_stopped(self._check([self._pair()], pool=[("n_other", "dev")]), "pool.jsonl 里", n_pairs=1)

    def test_snapshot_commit_disagrees_with_pool(self) -> None:
        problems = self._check([self._pair(snapshot_commit="t" * 40)])
        self._assert_stopped(problems, "snapshot_commit 与 pool 一致", n_pairs=1)

    def test_duplicate_pair_id(self) -> None:
        self._assert_stopped(self._check([self._pair(), self._pair()]), "pair_id 不重复", n_pairs=2)

    def test_pair_id_not_recomputable(self) -> None:
        self._assert_stopped(self._check([self._pair(pair_id="p_000000000000")]), "pair_id 能由字段重算", n_pairs=1)

    def test_new_section_first_line_not_in_new_note(self) -> None:
        problems = self._check([self._pair(new_content="# 新\n\n完全不同的全文。\n")])
        self._assert_stopped(problems, "新章节第一个非空行", n_pairs=1)

    def test_candidate_section_first_line_not_in_candidate_note(self) -> None:
        problems = self._check([self._pair(cand_content="# 旧\n\n另一个版本的全文。\n")])
        self._assert_stopped(problems, "候选章节第一个非空行", n_pairs=1)

    def test_candidate_section_starting_with_yaml_is_not_locatable_in_stripped_content(self) -> None:
        # NoteVersion.content has its frontmatter removed, so a library section
        # that still opens with the YAML block cannot be located by its first line.
        yaml_text = "---\ntags: [x]\n---\n\n旧的正文内容足够长了。"
        problems = self._check([self._pair(cand_text=yaml_text, cand_content="旧的正文内容足够长了。\n")])
        self._assert_stopped(problems, "候选章节第一个非空行", n_pairs=1)

    def test_new_section_body_under_150(self) -> None:
        short = "## 新节\n\n" + _body(149)
        self._assert_stopped(self._check([self._pair(new_text=short)]), "新章节正文", n_pairs=1)

    def test_new_section_only_long_enough_with_frontmatter(self) -> None:
        text = "---\n" + "\n".join(f"key{index}: 一个相当长的属性值用来凑字数" for index in range(12)) + "\n---\n\n" + _body(100)
        self._assert_stopped(self._check([self._pair(new_text=text)]), "新章节正文", n_pairs=1)

    def test_candidate_section_is_an_empty_shell(self) -> None:
        self._assert_stopped(self._check([self._pair(cand_text="## 空壳\n\n九个字九个字九个")]), "空壳", n_pairs=1)

    def test_materials_missing_v2_outline(self) -> None:
        pair = self._pair()
        broken = pair.model_copy(update={"materials": pair.materials.model_copy(update={"new_outline": None})})
        self._assert_stopped(self._check([broken]), "材料包", n_pairs=1)

    def test_empty_recall_reason(self) -> None:
        pair = self._pair()
        broken = pair.model_copy(update={"recall": RecallInfo(fused_rank=1, fused_score=0.0, channels=[])})
        self._assert_stopped(self._check([broken]), "召回原因", n_pairs=1)

    def test_messages_never_contain_note_text(self) -> None:
        problems = self._check([self._pair(new_content="# 新\n\n完全不同的全文。\n", cand_time=_T1)])
        self.assertTrue(problems)
        for problem in problems:
            self.assertNotIn("甲乙丙", problem)
            self.assertNotIn("完全不同", problem)


# -- CLI (v2) ---------------------------------------------------------------------


def _write_cli_v2_fixture(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / "replay_config.json").write_text(json.dumps({"exclude_dirs": []}), encoding="utf-8")
    clone = root / "shared" / "vault-clone"
    clone.mkdir(parents=True)
    _init_repo(clone)
    _write(clone, "Lib.md", "# 库笔记\n\n## 复盘\n\n" + _filler("苹果") + "\n\n## 计划\n\n" + _filler("香蕉") + "\n")
    _commit(clone, when="2026-01-01T00:00:00+00:00")
    _write(clone, "New1.md", _v2_new_note_one())
    commit1 = _commit(clone, when="2026-01-02T00:00:00+00:00")
    note_key = next(k for k, lineage in build_lineage(clone).items() if lineage.first_path == "New1.md")
    v2 = root / "v2"
    v2.mkdir()
    append_jsonl(
        v2 / "pool.jsonl",
        [
            PoolEntry(
                note_key=note_key,
                first_add_commit=commit1,
                first_add_time=datetime(2026, 1, 2, tzinfo=UTC),
                content_commit=commit1,
                path="New1.md",
                snapshot_commit=_run_git(clone, "rev-parse", f"{commit1}^1").stdout.strip(),
                split="dev",
            )
        ],
    )


class CliV2Tests(unittest.TestCase):
    def setUp(self) -> None:
        self.module = _load_cli_module()
        self._temp_dir_ctx = tempfile.TemporaryDirectory()
        self.temp_dir = Path(self._temp_dir_ctx.name)
        self.addCleanup(self._temp_dir_ctx.cleanup)
        self.root = self.temp_dir / "replay"
        _write_cli_v2_fixture(self.root)
        for patcher in (
            mock.patch.dict(os.environ, {"KS_REPLAY_DIR": str(self.root), **_CLI_ENV_EXTRA}, clear=False),
            mock.patch("app.relations.snapshot.embed_texts", side_effect=_fake_embed_texts),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def _quiet_main(self, argv: list[str]) -> tuple[int, str]:
        import contextlib
        import io

        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = self.module.main(argv)
        return code, buffer.getvalue()

    def test_v2_run_writes_all_outputs_and_manifest_lists_them(self) -> None:
        code, _out = self._quiet_main(["--version", "v2"])
        self.assertEqual(code, 0)
        v2 = self.root / "v2"
        for name in ("pairs.jsonl", "pairs.sha256", "pairs_report.md", "pairs_stats.json"):
            self.assertTrue((v2 / name).exists(), name)
        stats = json.loads((v2 / "pairs_stats.json").read_text(encoding="utf-8"))
        self.assertEqual(
            set(stats), {"sections_per_note", "eligible_sections_per_note", "n_pool_notes", "n_new_sections", "n_pairs"}
        )
        self.assertTrue(all(isinstance(value, (int, float)) for value in stats.values()))
        self.assertEqual(stats["n_pool_notes"], 1)
        self.assertEqual(stats["sections_per_note"], 4)
        manifests = list((v2 / "runs").glob("pairs-*/manifest.json"))
        self.assertEqual(len(manifests), 1)
        manifest = json.loads(manifests[0].read_text(encoding="utf-8"))
        self.assertEqual(
            {Path(path).name for path in manifest["outputs"]},
            {"pairs.jsonl", "pairs.sha256", "pairs_report.md", "pairs_stats.json"},
        )
        self.assertEqual(manifest["config"]["k_eval"], 3)
        self.assertEqual(manifest["config"]["seed"], 20261129)
        self.assertEqual(manifest["config"]["dataset_version"], "replay-v2")
        for line in (v2 / "pairs.jsonl").read_text(encoding="utf-8").splitlines():
            self.assertEqual(json.loads(line)["dataset_version"], "replay-v2")

    def test_check_v2_ok_then_tamper_is_stopped(self) -> None:
        self.assertEqual(self._quiet_main(["--version", "v2"])[0], 0)
        code, out = self._quiet_main(["--check", "--version", "v2"])
        self.assertEqual((code, out.strip()), (0, "OK"))
        with (self.root / "v2" / "pairs.jsonl").open("a", encoding="utf-8") as handle:
            handle.write("not valid json\n")
        code, out = self._quiet_main(["--check", "--version", "v2"])
        self.assertEqual(code, 1)
        self.assertIn("STOP", out)

    def test_v2_rerun_is_refused_and_out_redirects(self) -> None:
        self.assertEqual(self._quiet_main(["--version", "v2"])[0], 0)
        frozen = (self.root / "v2" / "pairs.jsonl").read_bytes()
        self.assertEqual(self._quiet_main(["--version", "v2"])[0], 1)
        self.assertEqual((self.root / "v2" / "pairs.jsonl").read_bytes(), frozen)
        trial = self.root / "v2" / "trial"
        self.assertEqual(self._quiet_main(["--version", "v2", "--out", str(trial)])[0], 0)
        self.assertEqual((trial / "pairs.jsonl").read_bytes(), frozen)  # same inputs -> same bytes
        self.assertEqual(self._quiet_main(["--check", "--version", "v2", "--out", str(trial)]), (0, "OK\n"))

    def test_v1_default_k_eval_is_still_5(self) -> None:
        parser = self.module._build_arg_parser()
        self.assertIsNone(parser.parse_args([]).k_eval)
        self.assertEqual(self.module.DEFAULT_K_EVAL, 5)
        self.assertEqual(self.module.DEFAULT_K_EVAL_V2, 3)


if __name__ == "__main__":
    unittest.main()
