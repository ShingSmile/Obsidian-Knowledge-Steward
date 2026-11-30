"""Tests for T05 (second half): backend/app/relations/candidates.py.

Builds one throwaway git repo (~8 notes, same style as
``test_relations_timeline.py`` / ``test_relations_snapshot.py``) and syncs
it into a throwaway snapshot db via ``snapshot.sync_index``, with
``snapshot.embed_texts`` patched to a small deterministic, offline "fake
vectorizer" (task card: "单测一律用假向量器，不联网") -- no test here ever
touches the network. ``recall()`` itself is called with no
``embed_texts``/network mock active at all where possible, which doubles as
proof that it never makes a live call (it has no ledger/run_id to bill one
to in the first place).
"""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import os
import subprocess
import tempfile
import unittest
from unittest import mock

from app.relations.candidates import CandidateHit, recall
from app.relations.contracts import NoteVersion
from app.relations.ledger import Ledger
from app.relations.snapshot import (
    CachedEmbedder,
    EmbedCache,
    EmbeddingConfig,
    checkout,
    commit_time_of,
    path_index_at,
    sync_index,
)
from app.relations.timeline import build_lineage
from app.retrieval.embeddings import EmbeddingBatchResult

UTC = timezone.utc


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


_FAKE_MODEL = "fake-model"


def _fake_embed_vector(text: str) -> list[float]:
    """Deterministic, offline, 4-dim pseudo-embedding (not semantically
    meaningful -- these tests only need it reproducible and non-zero)."""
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


def _write_fixture_notes(repo: Path) -> None:
    """~8 notes exercising alias / dangling-link / shared-outlink recall."""
    _write(
        repo,
        "Alpha.md",
        '---\naliases: ["新笔记甲"]\n---\n# Alpha笔记\n\n'
        "这是 Alpha 笔记的正文内容，用于别名命中测试，内容需要足够长一些。\n",
    )
    _write(
        repo,
        "Beta.md",
        "# Beta笔记\n\n看看 [[新笔记甲]] 这个概念，解释一下它的含义和来源。\n",
    )
    _write(
        repo,
        "Gamma.md",
        "# Gamma笔记\n\n这篇笔记链接到 [[共享一]] 和 [[共享二]]，用于测试共同出链召回路径。\n",
    )
    _write(
        repo,
        "Delta.md",
        "# Delta\n\n这是 Delta 笔记的内容，仅作为新笔记出链目标测试使用，内容无实际意义。\n",
    )
    _write(repo, "Unrelated1.md", "# 无关笔记一\n\n完全不相关的内容，纯粹用于填充测试数据规模。\n")
    _write(repo, "Unrelated2.md", "# 无关笔记二\n\n另一篇不相关内容，同样只是填充测试数据规模。\n")
    _write(repo, "Epsilon.md", "# Epsilon笔记\n\n一些杂项内容，和新笔记没有直接关系，仅作填充。\n")
    _write(repo, "Zeta.md", "# Zeta笔记\n\n再来一些填充内容，凑够约八篇笔记的夹具规模要求。\n")


def _sync_with_fake_embedder(
    db_path: Path, worktree: Path, *, ledger: Ledger, run_id: str, cache: EmbedCache
) -> None:
    embedder = CachedEmbedder(_embedding_config(), cache, ledger, run_id)
    with mock.patch("app.relations.snapshot.embed_texts", side_effect=_fake_embed_texts):
        sync_index(db_path, worktree, exclude_dirs=(), embedder=embedder)


def _new_note(*, note_key: str = "n_new00000001", path: str = "新笔记甲.md") -> NoteVersion:
    content = (
        "# 新笔记甲\n\n"
        "这是一篇全新的笔记，用于测试召回逻辑。它引用了 [[Delta]]，"
        "也引用了 [[共享一]] 和 [[共享二]] 这两个概念。\n\n"
        "下面是更多正文内容，用来保证至少生成一个可向量化的段落，"
        "内容本身并不重要，只是需要有一定长度和若干重复出现的字符串片段用于召回测试。\n"
    )
    return NoteVersion(
        note_key=note_key,
        path=path,
        title="新笔记甲",
        commit="0" * 40,
        first_add_time=datetime(2026, 2, 1, tzinfo=UTC),
        folder="",
        content=content,
        char_count=len(content),
    )


def _warm_new_note_vectors(new_note: NoteVersion, *, cache: EmbedCache, ledger: Ledger, run_id: str) -> None:
    from app.indexing.parser import parse_markdown_note

    with tempfile.TemporaryDirectory() as temp_dir:
        temp_path = Path(temp_dir) / Path(new_note.path).name
        temp_path.write_text(new_note.content, encoding="utf-8")
        parsed = parse_markdown_note(temp_path)

    embedder = CachedEmbedder(_embedding_config(), cache, ledger, run_id)
    texts = [chunk.text for chunk in parsed.chunks_v2]
    with mock.patch("app.relations.snapshot.embed_texts", side_effect=_fake_embed_texts):
        # Mirrors recall_debug.py's own usage: the new note's own segments
        # are attributed to its note_key (task card §6), unlike the
        # library-indexing calls in _sync_with_fake_embedder() above.
        embedder.embed(texts, new_note_key=new_note.note_key)


class RecallFourChannelTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temp_dir_ctx = tempfile.TemporaryDirectory()
        self.temp_dir = Path(self._temp_dir_ctx.name)
        self.addCleanup(self._temp_dir_ctx.cleanup)

        self.repo = self.temp_dir / "vault-clone"
        self.repo.mkdir()
        _init_repo(self.repo)
        _write_fixture_notes(self.repo)
        self.commit = _commit(self.repo, when="2026-02-01T00:00:00+00:00")

        self.db_path = self.temp_dir / "snapshot.sqlite3"
        self.cache = EmbedCache(self.temp_dir / "embed_cache.sqlite3")
        self.addCleanup(self.cache.close)
        self.ledger = Ledger(self.temp_dir / "ledger.jsonl")

        checkout(self.repo, self.commit)
        _sync_with_fake_embedder(
            self.db_path, self.repo, ledger=self.ledger, run_id="index-run-1", cache=self.cache
        )

        self.new_note = _new_note()
        _warm_new_note_vectors(self.new_note, cache=self.cache, ledger=self.ledger, run_id="index-run-1")

        lineages = build_lineage(self.repo)
        commit_time = commit_time_of(self.repo, self.commit)
        self.lineage_index = path_index_at(lineages, commit_time)

    def _recall(self) -> list[CandidateHit]:
        return recall(
            self.db_path,
            self.new_note,
            lineage_index=self.lineage_index,
            k=10,
            embed_cache=self.cache,
            embed_model=_FAKE_MODEL,
        )

    def _hits_by_note_key(self, results: list[CandidateHit]) -> dict[str, CandidateHit]:
        return {hit.note_key: hit for hit in results}

    def _note_key_for_path(self, path: str) -> str:
        for candidate_path, note_key in self.lineage_index.items():
            if candidate_path == path:
                return note_key
        raise AssertionError(f"no note_key resolved for a fixture path (lookup failed)")

    def test_omitted_embed_cache_is_self_constructed_and_closed(self) -> None:
        """When `embed_cache` is omitted, recall() builds its own EmbedCache
        from shared_dir() instead of reusing any cache the caller holds, and
        must close that self-built instance before returning -- including on
        the error path (a caller-supplied cache, by contrast, is never
        closed by recall() itself; see every other test here, which keeps
        reusing self.cache across many recall() calls)."""
        from app.relations import snapshot as snapshot_module

        real_close = snapshot_module.EmbedCache.close
        close_calls: list[object] = []

        def _tracking_close(self_cache: object) -> None:
            close_calls.append(self_cache)
            real_close(self_cache)

        with tempfile.TemporaryDirectory() as replay_root:
            with mock.patch.dict(os.environ, {"KS_REPLAY_DIR": replay_root}, clear=False), mock.patch.object(
                snapshot_module.EmbedCache, "close", _tracking_close
            ):
                # This fresh KS_REPLAY_DIR's cache has never seen the new
                # note's text, so the vector channel must raise (task card:
                # never silently drop a channel) -- which also means this
                # exercises cache cleanup on the *error* path, not just the
                # happy path.
                with self.assertRaises(RuntimeError):
                    recall(
                        self.db_path,
                        self.new_note,
                        lineage_index=self.lineage_index,
                        k=10,
                        embed_model=_FAKE_MODEL,
                    )

        self.assertEqual(len(close_calls), 1)
        # self.cache (this test class's own, caller-owned cache) must stay
        # untouched by recall()'s internal cleanup.
        self.cache.get_many([])  # does not raise -> self.cache is still open

    def test_alias_hit(self) -> None:
        results = self._recall()
        by_key = self._hits_by_note_key(results)
        alpha_key = self._note_key_for_path("Alpha.md")
        self.assertIn(alpha_key, by_key)
        title_hits = [c for c in by_key[alpha_key].recall.channels if c.channel == "title"]
        self.assertEqual(len(title_hits), 1)
        self.assertEqual(title_hits[0].score, 1.0)
        self.assertEqual(title_hits[0].detail.get("match_type"), "equal")

    def test_dangling_link_hit(self) -> None:
        results = self._recall()
        by_key = self._hits_by_note_key(results)
        beta_key = self._note_key_for_path("Beta.md")
        self.assertIn(beta_key, by_key)
        link_hits = [c for c in by_key[beta_key].recall.channels if c.channel == "link"]
        self.assertEqual(len(link_hits), 1)
        self.assertEqual(link_hits[0].score, 1.0)
        self.assertTrue(link_hits[0].detail.get("candidate_to_new"))

    def test_shared_outlink_hit(self) -> None:
        results = self._recall()
        by_key = self._hits_by_note_key(results)
        gamma_key = self._note_key_for_path("Gamma.md")
        self.assertIn(gamma_key, by_key)
        link_hits = [c for c in by_key[gamma_key].recall.channels if c.channel == "link"]
        self.assertEqual(len(link_hits), 1)
        self.assertEqual(link_hits[0].detail.get("shared_outlink_count"), 2)
        self.assertEqual(link_hits[0].score, 0.5)
        self.assertFalse(link_hits[0].detail.get("new_to_candidate"))
        self.assertFalse(link_hits[0].detail.get("candidate_to_new"))

    def test_new_note_own_outlink_resolves_to_candidate(self) -> None:
        results = self._recall()
        by_key = self._hits_by_note_key(results)
        delta_key = self._note_key_for_path("Delta.md")
        self.assertIn(delta_key, by_key)
        link_hits = [c for c in by_key[delta_key].recall.channels if c.channel == "link"]
        self.assertEqual(len(link_hits), 1)
        self.assertTrue(link_hits[0].detail.get("new_to_candidate"))
        self.assertEqual(link_hits[0].score, 1.0)

    def test_new_note_never_appears_as_its_own_candidate(self) -> None:
        results = self._recall()
        self.assertNotIn(self.new_note.note_key, {hit.note_key for hit in results})

    def test_new_note_excluded_even_when_path_collides_with_an_indexed_note(self) -> None:
        colliding_note = _new_note(note_key="n_collide0001", path="Alpha.md")
        _warm_new_note_vectors(colliding_note, cache=self.cache, ledger=self.ledger, run_id="index-run-1")

        results = recall(
            self.db_path,
            colliding_note,
            lineage_index=self.lineage_index,
            k=10,
            embed_cache=self.cache,
            embed_model=_FAKE_MODEL,
        )
        alpha_key = self._note_key_for_path("Alpha.md")
        self.assertNotIn(alpha_key, {hit.note_key for hit in results})

    def test_repeated_recall_is_fully_deterministic_and_makes_no_live_call(self) -> None:
        first = self._recall()
        # No embed_texts patch active here at all: if recall() ever tried a
        # live call it would hit the real (unreachable in CI) network and
        # fail loudly, rather than silently passing.
        second = self._recall()
        self.assertEqual(first, second)

    def test_fused_results_are_ranked_and_capped_at_k(self) -> None:
        results = self._recall()
        self.assertLessEqual(len(results), 10)
        ranks = [hit.recall.fused_rank for hit in results]
        self.assertEqual(ranks, list(range(1, len(results) + 1)))
        scores = [hit.recall.fused_score for hit in results]
        self.assertEqual(scores, sorted(scores, reverse=True))


class RecallDeletionTests(unittest.TestCase):
    def test_deleted_note_does_not_appear_in_later_snapshot_recall(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir_str:
            temp_dir = Path(temp_dir_str)
            repo = temp_dir / "vault-clone"
            repo.mkdir()
            _init_repo(repo)
            _write_fixture_notes(repo)
            _write(
                repo,
                "Gone.md",
                '---\naliases: ["新笔记甲"]\n---\n# Gone笔记\n\n这篇笔记随后会被删除，用于删除同步测试。\n',
            )
            first_commit = _commit(repo, when="2026-02-01T00:00:00+00:00")

            db_path = temp_dir / "snapshot.sqlite3"
            cache = EmbedCache(temp_dir / "embed_cache.sqlite3")
            ledger = Ledger(temp_dir / "ledger.jsonl")

            checkout(repo, first_commit)
            _sync_with_fake_embedder(db_path, repo, ledger=ledger, run_id="index-run-1", cache=cache)

            new_note = _new_note()
            _warm_new_note_vectors(new_note, cache=cache, ledger=ledger, run_id="index-run-1")

            lineages = build_lineage(repo)
            lineage_index_before = path_index_at(lineages, commit_time_of(repo, first_commit))

            results_before = recall(
                db_path, new_note, lineage_index=lineage_index_before, k=10,
                embed_cache=cache, embed_model=_FAKE_MODEL,
            )
            gone_key_before = lineage_index_before["Gone.md"]
            self.assertIn(gone_key_before, {hit.note_key for hit in results_before})

            (repo / "Gone.md").unlink()
            second_commit = _commit(repo, when="2026-02-02T00:00:00+00:00")
            checkout(repo, second_commit)
            _sync_with_fake_embedder(db_path, repo, ledger=ledger, run_id="index-run-2", cache=cache)

            lineages_after = build_lineage(repo)
            lineage_index_after = path_index_at(lineages_after, commit_time_of(repo, second_commit))
            self.assertNotIn("Gone.md", lineage_index_after)

            results_after = recall(
                db_path, new_note, lineage_index=lineage_index_after, k=10,
                embed_cache=cache, embed_model=_FAKE_MODEL,
            )
            self.assertNotIn(gone_key_before, {hit.note_key for hit in results_after})

            cache.close()
            checkout(repo, first_commit)  # leave no dangling state beyond this throwaway repo


if __name__ == "__main__":
    unittest.main()
