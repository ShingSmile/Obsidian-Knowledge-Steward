"""Tests for T05 (first half): backend/app/relations/snapshot.py.

Every test builds its own throwaway git repository under
``tempfile.TemporaryDirectory()`` (same style as
``tests/test_relations_timeline.py``: explicit ``GIT_AUTHOR_*`` /
``GIT_COMMITTER_*`` env vars so timestamps are controlled precisely) and its
own throwaway sqlite db / embed cache file -- never the real project repo,
the real replay clone, or any network call. ``CachedEmbedder`` tests always
patch ``app.relations.snapshot.embed_texts`` with a fake, deterministic
in-memory "vectorizer" (task card: "单测一律用假向量器，不联网").
"""
from __future__ import annotations

import array
from dataclasses import replace
from pathlib import Path
import os
import subprocess
import tempfile
from typing import Sequence
import unittest
from unittest import mock

from app.relations.ledger import Ledger
from app.relations.snapshot import (
    CachedEmbedder,
    EmbedCache,
    EmbeddingConfig,
    cache_key,
    checkout,
    commit_time_of,
    path_index_at,
    sync_index,
)
from app.relations.timeline import build_lineage
from app.retrieval.embeddings import EmbeddingBatchResult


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


def _fake_embedder_settings(**overrides: str) -> EmbeddingConfig:
    defaults: dict[str, str] = {
        "provider": "fake-provider",
        "base_url": "https://fake.example/v1",
        "api_key": "fake-key",
        "model": "fake-model",
    }
    defaults.update(overrides)
    return EmbeddingConfig(**defaults)  # type: ignore[arg-type]


def _ok_result(embeddings: list[list[float]], *, prompt_tokens: int = 10) -> EmbeddingBatchResult:
    return EmbeddingBatchResult(
        embeddings=embeddings,
        provider_key="relation_embed",
        provider_name="fake-provider",
        model_name="fake-model",
        usage={"prompt_tokens": prompt_tokens, "total_tokens": prompt_tokens},
    )


def _disabled_result(reason: str = "all_embedding_providers_failed") -> EmbeddingBatchResult:
    return EmbeddingBatchResult(
        embeddings=[],
        provider_key="relation_embed",
        provider_name="fake-provider",
        model_name="fake-model",
        disabled=True,
        disabled_reason=reason,
    )


class CheckoutTests(unittest.TestCase):
    def test_checkout_moves_detached_head_to_requested_commit(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            repo = Path(temp_dir)
            _init_repo(repo)
            _write(repo, "a.md", "first")
            first_commit = _commit(repo, when="2026-01-01T00:00:00+00:00")
            _write(repo, "a.md", "second")
            second_commit = _commit(repo, when="2026-01-02T00:00:00+00:00")

            checkout(repo, first_commit)
            self.assertEqual(_run_git(repo, "rev-parse", "HEAD").stdout.strip(), first_commit)
            self.assertEqual((repo / "a.md").read_text(encoding="utf-8"), "first")

            checkout(repo, second_commit)
            self.assertEqual(_run_git(repo, "rev-parse", "HEAD").stdout.strip(), second_commit)
            self.assertEqual((repo / "a.md").read_text(encoding="utf-8"), "second")

            # Detached, not on a branch (task card: only this exact command
            # is allowed against the real clone -- confirms it never leaves
            # a branch checked out behind).
            symbolic = subprocess.run(
                ["git", "-C", str(repo), "symbolic-ref", "-q", "HEAD"],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(symbolic.returncode, 0)


class _FakeEmbedder:
    """A minimal duck-typed embedder (not CachedEmbedder) for sync_index tests
    that only care about *what gets indexed*, not caching/ledger mechanics
    (those are covered separately by CachedEmbedderTests)."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        self.calls.append(list(texts))
        return [[float(len(text) % 7), 1.0, 0.0] for text in texts]


class SyncIndexTests(unittest.TestCase):
    def test_sync_index_creates_note_section_chunk_and_fts_rows(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            worktree = Path(temp_dir) / "worktree"
            worktree.mkdir()
            _write(
                worktree,
                "Alpha.md",
                "---\naliases: [\"A1\", \"A2\"]\n---\n# Alpha\n\nAlpha body text for testing.\n",
            )
            db_path = Path(temp_dir) / "snapshot.sqlite3"
            embedder = _FakeEmbedder()

            stats = sync_index(db_path, worktree, exclude_dirs=(), embedder=embedder)

            self.assertEqual(stats.scanned_notes, 1)
            self.assertEqual(stats.created_notes, 1)
            self.assertEqual(stats.updated_notes, 0)
            self.assertEqual(stats.skipped_unchanged_notes, 0)
            self.assertEqual(stats.deleted_notes, 0)
            self.assertTrue(embedder.calls, "chunk texts should have been handed to the embedder")

            import sqlite3

            connection = sqlite3.connect(db_path)
            connection.row_factory = sqlite3.Row
            try:
                note_row = connection.execute(
                    "SELECT note_id, path, title, aliases_json FROM note;"
                ).fetchone()
                self.assertEqual(note_row["path"], "Alpha.md")
                self.assertIn("A1", note_row["aliases_json"])
                self.assertIn("A2", note_row["aliases_json"])

                chunk_v2_count = connection.execute(
                    "SELECT count(*) FROM chunk_v2 WHERE note_id = ?;", (note_row["note_id"],)
                ).fetchone()[0]
                self.assertGreater(chunk_v2_count, 0)

                fts_row = connection.execute(
                    "SELECT note_id, title, body FROM relation_note_fts WHERE note_id = ?;",
                    (note_row["note_id"],),
                ).fetchone()
                self.assertIsNotNone(fts_row)
                self.assertEqual(fts_row["title"], "Alpha")
                self.assertIn("Alpha body text", fts_row["body"])
                self.assertNotIn("aliases", fts_row["body"])  # frontmatter stripped
            finally:
                connection.close()

    def test_sync_index_skips_unchanged_note_on_second_run(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            worktree = Path(temp_dir) / "worktree"
            worktree.mkdir()
            _write(worktree, "Alpha.md", "# Alpha\n\nunchanged body.\n")
            db_path = Path(temp_dir) / "snapshot.sqlite3"
            embedder = _FakeEmbedder()

            first = sync_index(db_path, worktree, exclude_dirs=(), embedder=embedder)
            self.assertEqual(first.created_notes, 1)
            first_call_count = len(embedder.calls)

            second = sync_index(db_path, worktree, exclude_dirs=(), embedder=embedder)
            self.assertEqual(second.created_notes, 0)
            self.assertEqual(second.updated_notes, 0)
            self.assertEqual(second.skipped_unchanged_notes, 1)
            # Nothing new handed to the embedder: unchanged notes are
            # skipped before any text ever reaches it.
            self.assertEqual(len(embedder.calls), first_call_count)

    def test_sync_index_replaces_changed_note_rows(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            worktree = Path(temp_dir) / "worktree"
            worktree.mkdir()
            _write(worktree, "Alpha.md", "# Alpha\n\noriginal body.\n")
            db_path = Path(temp_dir) / "snapshot.sqlite3"
            embedder = _FakeEmbedder()
            sync_index(db_path, worktree, exclude_dirs=(), embedder=embedder)

            _write(worktree, "Alpha.md", "# Alpha\n\nrevised body text now.\n")
            second = sync_index(db_path, worktree, exclude_dirs=(), embedder=embedder)
            self.assertEqual(second.updated_notes, 1)
            self.assertEqual(second.skipped_unchanged_notes, 0)

            import sqlite3

            connection = sqlite3.connect(db_path)
            connection.row_factory = sqlite3.Row
            try:
                fts_row = connection.execute(
                    "SELECT body FROM relation_note_fts;"
                ).fetchone()
                self.assertIn("revised body text now", fts_row["body"])
                self.assertNotIn("original body", fts_row["body"])
                note_count = connection.execute("SELECT count(*) FROM note;").fetchone()[0]
                self.assertEqual(note_count, 1)
            finally:
                connection.close()

    def test_sync_index_deletes_note_removed_from_worktree(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            worktree = Path(temp_dir) / "worktree"
            worktree.mkdir()
            _write(worktree, "Alpha.md", "# Alpha\n\nkeep me.\n")
            _write(worktree, "Beta.md", "# Beta\n\nremove me.\n")
            db_path = Path(temp_dir) / "snapshot.sqlite3"
            embedder = _FakeEmbedder()
            first = sync_index(db_path, worktree, exclude_dirs=(), embedder=embedder)
            self.assertEqual(first.created_notes, 2)

            (worktree / "Beta.md").unlink()
            second = sync_index(db_path, worktree, exclude_dirs=(), embedder=embedder)
            self.assertEqual(second.deleted_notes, 1)

            import sqlite3

            connection = sqlite3.connect(db_path)
            connection.row_factory = sqlite3.Row
            try:
                paths = {row[0] for row in connection.execute("SELECT path FROM note;")}
                self.assertEqual(paths, {"Alpha.md"})
                fts_titles = {row[0] for row in connection.execute("SELECT title FROM relation_note_fts;")}
                self.assertEqual(fts_titles, {"Alpha"})
            finally:
                connection.close()

    def test_sync_index_skips_excluded_directory(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            worktree = Path(temp_dir) / "worktree"
            worktree.mkdir()
            _write(worktree, "Alpha.md", "# Alpha\n\nindexed.\n")
            _write(worktree, "模板/Template.md", "# Template\n\nnever indexed.\n")
            db_path = Path(temp_dir) / "snapshot.sqlite3"
            embedder = _FakeEmbedder()

            stats = sync_index(
                db_path, worktree, exclude_dirs=("模板/",), embedder=embedder
            )
            self.assertEqual(stats.scanned_notes, 1)

            import sqlite3

            connection = sqlite3.connect(db_path)
            try:
                paths = {row[0] for row in connection.execute("SELECT path FROM note;")}
                self.assertEqual(paths, {"Alpha.md"})
            finally:
                connection.close()

    def test_sync_index_clamps_but_keeps_malformed_chunk_line_numbers(self) -> None:
        """Task card §6 (2026-11-27 审查补充): a v2 chunk with end_line <
        start_line (app.indexing.parser's pre-existing merge/line-number
        bug, see _clamp_malformed_chunk_records' docstring) must be kept --
        not dropped -- with end_line clamped to start_line, and counted in
        SyncStats.clamped_chunk_count. Rather than reproducing the exact
        non-contiguous-section-merge scenario that triggers the upstream
        bug, this directly corrupts one real chunk record's end_line
        (task card: "可以直接构造记录") by patching build_chunk_v2_records.
        """
        with tempfile.TemporaryDirectory() as temp_dir:
            worktree = Path(temp_dir) / "worktree"
            worktree.mkdir()
            _write(
                worktree,
                "Alpha.md",
                "# Alpha\n\n"
                "first paragraph text here with enough content to form its own chunk.\n\n"
                "## Detail\n\n"
                "second paragraph with more detail text, also long enough on its own.\n\n"
                "## More\n\n"
                "a third distinctive paragraph under another heading for the clamp test.\n",
            )
            db_path = Path(temp_dir) / "snapshot.sqlite3"
            embedder = _FakeEmbedder()

            from app.relations import snapshot as snapshot_module

            real_build_chunk_v2_records = snapshot_module.build_chunk_v2_records
            corrupted_chunk_ids: list[str] = []

            def _corrupting_build_chunk_v2_records(note_id: str, parsed_note: object) -> list:
                records = real_build_chunk_v2_records(note_id, parsed_note)
                self.assertGreaterEqual(len(records), 1)
                last = records[-1]
                # end_line=1 is guaranteed "inverted" as long as the target
                # chunk does not itself start on line 1 (true here: it is
                # the chunk under the note's *last* heading).
                self.assertGreater(last.start_line, 1)
                corrupted_chunk_ids.append(last.chunk_id)
                return [*records[:-1], replace(last, end_line=1)]

            with mock.patch(
                "app.relations.snapshot.build_chunk_v2_records",
                side_effect=_corrupting_build_chunk_v2_records,
            ):
                stats = sync_index(db_path, worktree, exclude_dirs=(), embedder=embedder)

            self.assertEqual(stats.clamped_chunk_count, 1)
            self.assertEqual(len(corrupted_chunk_ids), 1)

            import sqlite3

            connection = sqlite3.connect(db_path)
            connection.row_factory = sqlite3.Row
            try:
                row = connection.execute(
                    "SELECT start_line, end_line, text FROM chunk_v2 WHERE chunk_id = ?;",
                    (corrupted_chunk_ids[0],),
                ).fetchone()
                self.assertIsNotNone(row, "the clamped chunk must still be in chunk_v2, not dropped")
                self.assertEqual(row["end_line"], row["start_line"])  # clamped -> valid range
                self.assertIn("third distinctive paragraph", row["text"])  # text preserved
            finally:
                connection.close()


class EmbedCacheTests(unittest.TestCase):
    def test_put_many_then_get_many_roundtrips_unit_normalized_vectors(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            cache_path = Path(temp_dir) / "embed_cache.sqlite3"
            with EmbedCache(cache_path) as cache:
                key = cache_key("fake-model", "hello world")
                cache.put_many({key: [3.0, 4.0]})  # magnitude 5 -> unit vector (0.6, 0.8)

                found = cache.get_many([key, "missing-key"])
                self.assertEqual(set(found.keys()), {key})
                vector = found[key]
                self.assertIsInstance(vector, array.array)
                self.assertAlmostEqual(vector[0], 0.6, places=5)
                self.assertAlmostEqual(vector[1], 0.8, places=5)
                magnitude_sq = sum(component * component for component in vector)
                self.assertAlmostEqual(magnitude_sq, 1.0, places=4)

    def test_get_many_omits_uncached_keys_without_erroring(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            cache_path = Path(temp_dir) / "embed_cache.sqlite3"
            with EmbedCache(cache_path) as cache:
                found = cache.get_many(["not-there-1", "not-there-2"])
                self.assertEqual(found, {})

    def test_cache_persists_across_separate_instances(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            cache_path = Path(temp_dir) / "embed_cache.sqlite3"
            key = cache_key("fake-model", "persisted text")
            with EmbedCache(cache_path) as cache:
                cache.put_many({key: [1.0, 0.0, 0.0]})
            with EmbedCache(cache_path) as cache:
                found = cache.get_many([key])
                self.assertIn(key, found)


class CachedEmbedderTests(unittest.TestCase):
    def test_cache_miss_calls_fake_embedder_and_records_ok_ledger_row(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            cache = EmbedCache(Path(temp_dir) / "embed_cache.sqlite3")
            ledger = Ledger(Path(temp_dir) / "ledger.jsonl")
            embedder = CachedEmbedder(_fake_embedder_settings(), cache, ledger, "index-run-1")

            fake = mock.Mock(return_value=_ok_result([[1.0, 2.0, 2.0]], prompt_tokens=42))
            with mock.patch("app.relations.snapshot.embed_texts", fake):
                vectors = embedder.embed(["hello"])

            self.assertEqual(fake.call_count, 1)
            self.assertEqual(len(vectors), 1)
            # Returned vector is unit-normalized: (1,2,2) has magnitude 3.
            self.assertAlmostEqual(vectors[0][0], 1 / 3, places=5)

            records = ledger.records()
            self.assertEqual(len(records), 1)
            self.assertEqual(records[0].status, "ok")
            self.assertEqual(records[0].kind, "embedding")
            self.assertEqual(records[0].system, "index")
            self.assertEqual(records[0].run_id, "index-run-1")
            self.assertEqual(records[0].input_tokens, 42)
            self.assertIsNone(records[0].new_note_key)
            cache.close()

    def test_real_call_with_new_note_key_records_it_on_the_ledger_row(self) -> None:
        """Task card §6 (2026-11-27 审查补充): vectorising a new note's own
        segments must attribute that real call's cost to the note (so
        per-note cost metrics like cost_100 do not silently lose it)."""
        with tempfile.TemporaryDirectory() as temp_dir:
            cache = EmbedCache(Path(temp_dir) / "embed_cache.sqlite3")
            ledger = Ledger(Path(temp_dir) / "ledger.jsonl")
            embedder = CachedEmbedder(_fake_embedder_settings(), cache, ledger, "index-run-1")

            fake = mock.Mock(return_value=_ok_result([[1.0, 2.0]], prompt_tokens=9))
            with mock.patch("app.relations.snapshot.embed_texts", fake):
                embedder.embed(["new note text"], new_note_key="n_abc123")

            self.assertEqual(fake.call_count, 1)
            records = ledger.records()
            self.assertEqual(len(records), 1)
            self.assertEqual(records[0].new_note_key, "n_abc123")
            self.assertEqual(records[0].input_tokens, 9)
            cache.close()

    def test_cache_hit_with_new_note_key_still_records_nothing(self) -> None:
        """Task card §6: "缓存命中不记账" -- new_note_key must not resurrect
        a ledger row for a cache hit (there is no real call to attribute)."""
        with tempfile.TemporaryDirectory() as temp_dir:
            cache = EmbedCache(Path(temp_dir) / "embed_cache.sqlite3")
            ledger = Ledger(Path(temp_dir) / "ledger.jsonl")
            embedder = CachedEmbedder(_fake_embedder_settings(), cache, ledger, "index-run-1")

            fake = mock.Mock(return_value=_ok_result([[1.0, 0.0]], prompt_tokens=3))
            with mock.patch("app.relations.snapshot.embed_texts", fake):
                # First call: no new_note_key (library-style warm-up of the cache).
                embedder.embed(["warm me up"])
                self.assertEqual(fake.call_count, 1)

                # Second call: identical text (cache hit) but *with* a
                # new_note_key this time -- since nothing real happens, no
                # ledger row should appear for it at all.
                embedder.embed(["warm me up"], new_note_key="n_should_not_appear")
                self.assertEqual(fake.call_count, 1)

            records = ledger.records()
            self.assertEqual(len(records), 1)  # only the first, real call
            self.assertIsNone(records[0].new_note_key)
            cache.close()

    def test_second_call_with_same_text_hits_cache_and_does_not_call_fake_embedder_again(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            cache = EmbedCache(Path(temp_dir) / "embed_cache.sqlite3")
            ledger = Ledger(Path(temp_dir) / "ledger.jsonl")
            embedder = CachedEmbedder(_fake_embedder_settings(), cache, ledger, "index-run-1")

            fake = mock.Mock(return_value=_ok_result([[1.0, 0.0]], prompt_tokens=5))
            with mock.patch("app.relations.snapshot.embed_texts", fake):
                embedder.embed(["same text"])
                self.assertEqual(fake.call_count, 1)

                embedder.embed(["same text"])
                # Task card acceptance point: 假向量器调用次数不增加。
                self.assertEqual(fake.call_count, 1)

            self.assertEqual(len(ledger.records()), 1)
            self.assertEqual(embedder.cache_hit_count, 1)
            self.assertEqual(embedder.cache_miss_count, 1)
            cache.close()

    def test_mixed_batch_only_fetches_missing_texts(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            cache = EmbedCache(Path(temp_dir) / "embed_cache.sqlite3")
            ledger = Ledger(Path(temp_dir) / "ledger.jsonl")
            embedder = CachedEmbedder(_fake_embedder_settings(), cache, ledger, "index-run-1")

            fake = mock.Mock(return_value=_ok_result([[1.0, 0.0]], prompt_tokens=1))
            with mock.patch("app.relations.snapshot.embed_texts", fake):
                embedder.embed(["already cached"])
            fake.reset_mock()

            fake2 = mock.Mock(
                side_effect=[_ok_result([[0.0, 1.0]], prompt_tokens=1)]
            )
            with mock.patch("app.relations.snapshot.embed_texts", fake2):
                embedder.embed(["already cached", "brand new"])

            self.assertEqual(fake2.call_count, 1)
            sent_texts = fake2.call_args[0][0]
            self.assertEqual(list(sent_texts), ["brand new"])
            cache.close()

    def test_retries_on_failure_then_succeeds_and_records_both_attempts(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            cache = EmbedCache(Path(temp_dir) / "embed_cache.sqlite3")
            ledger = Ledger(Path(temp_dir) / "ledger.jsonl")
            embedder = CachedEmbedder(_fake_embedder_settings(), cache, ledger, "index-run-1")

            fake = mock.Mock(
                side_effect=[_disabled_result("http_503"), _ok_result([[1.0, 1.0]], prompt_tokens=7)]
            )
            with mock.patch("app.relations.snapshot.embed_texts", fake), mock.patch(
                "app.relations.snapshot.time.sleep"
            ) as mock_sleep:
                vectors = embedder.embed(["retry me"])

            self.assertEqual(fake.call_count, 2)
            self.assertEqual(mock_sleep.call_count, 1)
            self.assertEqual(len(vectors), 1)

            records = ledger.records()
            self.assertEqual([record.status for record in records], ["failed", "ok"])
            cache.close()

    def test_retry_exhaustion_raises_and_records_every_failed_attempt(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            cache = EmbedCache(Path(temp_dir) / "embed_cache.sqlite3")
            ledger = Ledger(Path(temp_dir) / "ledger.jsonl")
            embedder = CachedEmbedder(_fake_embedder_settings(), cache, ledger, "index-run-1")

            fake = mock.Mock(return_value=_disabled_result("still_down"))
            with mock.patch("app.relations.snapshot.embed_texts", fake), mock.patch(
                "app.relations.snapshot.time.sleep"
            ):
                with self.assertRaises(RuntimeError):
                    embedder.embed(["never works"])

            self.assertEqual(fake.call_count, 4)
            records = ledger.records()
            self.assertEqual(len(records), 4)
            self.assertTrue(all(record.status == "failed" for record in records))
            cache.close()

    def test_unconfigured_provider_raises_without_calling_fake_embedder(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            cache = EmbedCache(Path(temp_dir) / "embed_cache.sqlite3")
            ledger = Ledger(Path(temp_dir) / "ledger.jsonl")
            embedder = CachedEmbedder(
                _fake_embedder_settings(base_url="", model=""), cache, ledger, "index-run-1"
            )

            fake = mock.Mock(return_value=_ok_result([[1.0]]))
            with mock.patch("app.relations.snapshot.embed_texts", fake):
                with self.assertRaises(RuntimeError):
                    embedder.embed(["anything"])

            self.assertEqual(fake.call_count, 0)
            self.assertEqual(ledger.records(), [])
            cache.close()


class CommitTimeAndLineageIndexTests(unittest.TestCase):
    def test_commit_time_of_matches_committer_date(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            repo = Path(temp_dir)
            _init_repo(repo)
            _write(repo, "a.md", "content")
            commit = _commit(repo, when="2026-03-04T05:06:07+00:00")

            resolved = commit_time_of(repo, commit)
            self.assertEqual(resolved.isoformat(), "2026-03-04T05:06:07+00:00")

    def test_path_index_at_tracks_rename_and_excludes_deleted_note(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            repo = Path(temp_dir)
            _init_repo(repo)

            _write(repo, "Alpha.md", "alpha body long enough")
            _write(repo, "Beta.md", "beta body long enough")
            _commit(repo, when="2026-01-01T00:00:00+00:00")

            _run_git(repo, "mv", "Alpha.md", "Renamed.md")
            _write(repo, "Renamed.md", "alpha body renamed")
            rename_commit = _commit(repo, when="2026-01-02T00:00:00+00:00")

            (repo / "Beta.md").unlink()
            _run_git(repo, "add", "-A")
            delete_commit = _commit(repo, when="2026-01-03T00:00:00+00:00")

            lineages = build_lineage(repo)

            index_after_rename = path_index_at(lineages, commit_time_of(repo, rename_commit))
            self.assertEqual(index_after_rename.get("Renamed.md"), index_after_rename.get("Renamed.md"))
            self.assertNotIn("Alpha.md", index_after_rename)
            self.assertIn("Renamed.md", index_after_rename)
            self.assertIn("Beta.md", index_after_rename)

            index_after_delete = path_index_at(lineages, commit_time_of(repo, delete_commit))
            self.assertNotIn("Beta.md", index_after_delete)
            self.assertIn("Renamed.md", index_after_delete)
            # The renamed note keeps the SAME note_key across the rename.
            self.assertEqual(
                index_after_rename["Renamed.md"], index_after_delete["Renamed.md"]
            )


if __name__ == "__main__":
    unittest.main()
