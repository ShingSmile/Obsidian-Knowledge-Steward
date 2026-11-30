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


if __name__ == "__main__":
    unittest.main()
