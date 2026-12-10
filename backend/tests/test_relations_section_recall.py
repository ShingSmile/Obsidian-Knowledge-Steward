"""Tests for T12: section-level recall (snapshot.relation_section_fts + candidates.recall_sections).

Same offline style as ``test_relations_candidates.py``: a throwaway git repo
of invented notes, a throwaway snapshot db, and a deterministic fake
vectorizer patched into ``snapshot.embed_texts`` -- nothing touches the network.
"""
from __future__ import annotations

import array
from datetime import datetime, timezone
import hashlib
import math
import os
from pathlib import Path
import random
import shutil
import sqlite3
import tempfile
import unittest
from unittest import mock

import numpy as np

from app.indexing.parser import parse_markdown_note
from app.relations import candidates as candidates_module
from app.relations.candidates import (
    SectionHit,
    SectionRecallContext,
    _LibraryRecallMemory,
    _load_candidate_sections,
    _section_vector_table,
    build_section_recall_context,
    build_section_vector_index,
    count_empty_shell_sections,
    is_empty_shell_section,
    parse_new_note_stable,
    recall_sections,
    section_body_char_count,
    section_ref_from_v2,
)
from app.relations.contracts import NoteVersion, SectionRef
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
from tests.test_relations_candidates import _commit, _init_repo, _write

UTC = timezone.utc
_MODEL = "fake-model"
_MARKERS = "甲乙丙丁"


def _vec(text: str) -> list[float]:
    """Topic vector: how often each marker char appears (+tiny base so never zero)."""
    return [text.count(m) + 0.01 for m in _MARKERS]


def _unit(vector: list[float]) -> list[float]:
    norm = math.sqrt(sum(x * x for x in vector))
    return [x / norm for x in vector]


def _fake_embed_texts(texts, *, settings, provider_targets):  # noqa: ANN001
    texts = list(texts)
    return EmbeddingBatchResult(
        embeddings=[_vec(t) for t in texts],
        provider_key="relation_embed",
        provider_name="fake-provider",
        model_name=_MODEL,
        usage={"prompt_tokens": 1},
    )


def _config() -> EmbeddingConfig:
    return EmbeddingConfig(provider="fake-provider", base_url="https://fake.example/v1", api_key="k", model=_MODEL)


def _body(tag: str, n: int = 330) -> str:
    """>=300 chars so the parser keeps the section on its own."""
    return (f"{tag}内容说明文字，用来填充足够长度。" * 40)[:n]


def _note(title: str, *sections: tuple[str, str]) -> str:
    parts = [f"# {title}\n"]
    for heading, body in sections:
        parts.append(f"## {heading}\n\n{body}\n")
    return "\n".join(parts)


_RANDOM_DIM = 24


def _random_embed_texts(texts, *, settings, provider_targets):  # noqa: ANN001
    """A random vector per text, seeded by the text itself: identical texts get identical vectors."""
    embeddings = []
    for text in texts:
        rng = random.Random(hashlib.sha256(text.encode("utf-8")).digest())
        embeddings.append([rng.gauss(0.0, 1.0) for _ in range(_RANDOM_DIM)])
    return EmbeddingBatchResult(
        embeddings=embeddings,
        provider_key="relation_embed",
        provider_name="fake-provider",
        model_name=_MODEL,
        usage={"prompt_tokens": 1},
    )


def _paras(tag: str, count: int) -> str:
    """``count`` distinct 400-char paragraphs; at that length each one becomes a segment of its own."""
    return "\n\n".join(_body(f"{tag}{i}", 400) for i in range(count))


def _reference_vector_table(db, *, cache, model, query_vectors, eligible) -> dict[str, float]:  # noqa: ANN001
    """The per-segment scan the matrix replaced, in plain Python: Python-float dot products
    (as ``candidates._dot``), max over query vectors and segments per eligible section,
    segments without a cached vector skipped."""
    connection = sqlite3.connect(db)
    try:
        rows = connection.execute("SELECT section_id, text FROM chunk_v2 ORDER BY section_id, chunk_id;").fetchall()
    finally:
        connection.close()
    best: dict[str, float] = {}
    for section_id, text in rows:
        if section_id not in eligible:
            continue
        key = cache_key(model, text)
        vector = cache.get_many([key]).get(key)
        if vector is None:
            continue
        current = best.get(section_id, float("-inf"))
        for query in query_vectors:
            score = sum(x * y for x, y in zip(query, vector))
            if score > current:
                current = score
        best[section_id] = current
    return best


def _ranked(table: dict[str, float]) -> list[str]:
    """The vector channel's order: score high to low, ties by section_id."""
    return sorted(table, key=lambda section_id: (-table[section_id], section_id))


class _Base(unittest.TestCase):
    notes: dict[str, str] = {}
    fake_embed = staticmethod(_fake_embed_texts)

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        # parse_new_note_stable() writes under shared_dir(); keep that inside
        # this test's own temp dir, never the real data/private/replay.
        env = mock.patch.dict(os.environ, {"KS_REPLAY_DIR": str(self.tmp / "replay")}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        # Each test starts with an empty process memory of recall tables (E1c).
        memory = mock.patch("app.relations.candidates._LIBRARY_RECALL_MEMORY", _LibraryRecallMemory())
        memory.start()
        self.addCleanup(memory.stop)
        self.repo = self.tmp / "clone"
        self.repo.mkdir()
        _init_repo(self.repo)
        for rel, content in self.notes.items():
            _write(self.repo, rel, content)
        self.commit = _commit(self.repo, when="2026-02-01T00:00:00+00:00")
        self.db = self.tmp / "snapshot.sqlite3"
        self.cache = EmbedCache(self.tmp / "cache.sqlite3")
        self.addCleanup(self.cache.close)
        self.ledger = Ledger(self.tmp / "ledger.jsonl")
        self.embedder = CachedEmbedder(_config(), self.cache, self.ledger, "run-1")
        self.sync()

    def sync(self):
        checkout(self.repo, self.commit)
        with mock.patch("app.relations.snapshot.embed_texts", side_effect=self.fake_embed):
            return sync_index(self.db, self.repo, exclude_dirs=(), embedder=self.embedder)

    def lineage_index(self) -> dict[str, str]:
        return path_index_at(build_lineage(self.repo), commit_time_of(self.repo, self.commit))

    def new_note(self, content: str, *, path: str = "New.md", title: str = "新笔记") -> NoteVersion:
        return NoteVersion(
            note_key="n_new000000001",
            path=path,
            title=title,
            commit="0" * 40,
            first_add_time=datetime(2026, 2, 1, tzinfo=UTC),
            folder="",
            content=content,
            char_count=len(content),
        )

    @staticmethod
    def sections_of(note: NoteVersion):
        return parse_new_note_stable(note).sections_v2

    def recall(self, note: NoteVersion, section_id: str, **kwargs) -> list[SectionHit]:
        section = next(s for s in self.sections_of(note) if s.section_id == section_id)
        with mock.patch("app.relations.snapshot.embed_texts", side_effect=self.fake_embed):
            return recall_sections(
                self.db,
                section_ref_from_v2(section),
                note,
                lineage_index=self.lineage_index(),
                embed_cache=self.cache,
                embed_model=_MODEL,
                embedder=self.embedder,
                **kwargs,
            )

    def section_id_by_heading(self, note: NoteVersion, leaf: str) -> str:
        return next(s.section_id for s in self.sections_of(note) if (s.heading_path or "").endswith(leaf))

    @staticmethod
    def channel(hit: SectionHit, name: str):
        return next((c for c in hit.recall.channels if c.channel == name), None)

    def key_of(self, rel: str) -> str:
        return self.lineage_index()[rel]


class TitleTieAndShellTests(_Base):
    notes = {
        "Rev1.md": _note("笔记甲", ("复盘", _body("甲")), ("杂项", _body("丁"))),
        "Rev2.md": _note("笔记乙", ("复盘", _body("甲", 120) + _body("乙", 220))),
        "Rev3.md": _note("笔记丙", ("复盘", _body("丙"))),
        "Shell.md": "# 壳笔记\n\n## 复盘\n",
        "Short.md": "# 短笔记\n\n## 复盘\n\n十二个字的短正文内容在此。\n",
    }

    def setUp(self) -> None:
        super().setUp()
        self.note = self.new_note(_note("新笔记", ("复盘", _body("甲"))))
        self.sid = self.section_id_by_heading(self.note, "复盘")

    def test_title_ties_ranked_by_vector_similarity_and_stable(self) -> None:
        first = self.recall(self.note, self.sid)
        second = self.recall(self.note, self.sid)
        self.assertEqual([h.model_dump() for h in first], [h.model_dump() for h in second])

        title_ranked = sorted(
            (h for h in first if self.channel(h, "title") and h.heading_path.endswith("复盘")),
            key=lambda h: self.channel(h, "title").rank,
        )
        keys = [h.note_key for h in title_ranked]
        k1, k2, k3 = (self.key_of(f"Rev{i}.md") for i in (1, 2, 3))
        self.assertLess(keys.index(k1), keys.index(k2))
        self.assertLess(keys.index(k2), keys.index(k3))
        for hit in title_ranked:
            self.assertEqual(self.channel(hit, "title").score, 1.0)

        # Every title hit also records the candidate's similarity, and that
        # recorded value is what ordered the tie (highest first).
        cosines = [self.channel(hit, "title").detail["max_cosine"] for hit in title_ranked]
        self.assertEqual(cosines, sorted(cosines, reverse=True))
        self.assertGreater(cosines[0], cosines[-1])

    def test_empty_shell_excluded_short_kept(self) -> None:
        hits = self.recall(self.note, self.sid, k=50, max_per_note=50)
        keys = {h.note_key for h in hits}
        self.assertNotIn(self.key_of("Shell.md"), keys)
        self.assertIn(self.key_of("Short.md"), keys)
        self.assertGreaterEqual(count_empty_shell_sections(self.db), 1)
        self.assertEqual(count_empty_shell_sections(self.db, min_candidate_body_chars=0), 0)

    def test_at_most_two_per_note_and_fused_rank_after_filter(self) -> None:
        hits = self.recall(self.note, self.sid, k=50)
        per_note: dict[str, int] = {}
        for h in hits:
            per_note[h.note_key] = per_note.get(h.note_key, 0) + 1
        self.assertTrue(all(n <= 2 for n in per_note.values()))
        self.assertEqual([h.recall.fused_rank for h in hits], list(range(1, len(hits) + 1)))

    def test_vector_channel_is_max_over_segments_per_section(self) -> None:
        hits = self.recall(self.note, self.sid, k=50)
        rev1 = next(h for h in hits if h.note_key == self.key_of("Rev1.md") and h.heading_path.endswith("复盘"))
        vector = self.channel(rev1, "vector")
        self.assertIsNotNone(vector)
        new_vec = _unit(_vec(next(s for s in self.sections_of(self.note) if s.section_id == self.sid).text))
        with sqlite3.connect(self.db) as con:
            texts = [r[0] for r in con.execute("SELECT text FROM chunk_v2 WHERE section_id = ?;", (rev1.section_id,))]
        expected = max(sum(a * b for a, b in zip(new_vec, _unit(_vec(t)))) for t in texts)
        self.assertAlmostEqual(vector.score, expected, places=5)
        self.assertAlmostEqual(vector.detail["max_cosine"], expected, places=5)

    def test_embedding_billed_to_new_note_key(self) -> None:
        # New section's segments are not cached yet -> a real (fake) call, attributed.
        before = self.embedder.cache_miss_count
        self.recall(self.note, self.sid)
        self.assertGreater(self.embedder.cache_miss_count, before)
        ledger_text = (self.tmp / "ledger.jsonl").read_text(encoding="utf-8")
        self.assertIn("n_new000000001", ledger_text)


class StableIdTests(_Base):
    notes = {"A.md": _note("甲笔记", ("节", _body("甲")))}

    def test_new_note_section_ids_stable_across_parses(self) -> None:
        note = self.new_note(_note("新笔记", ("节", _body("甲"))))
        self.assertEqual(
            [s.section_id for s in parse_new_note_stable(note).sections_v2],
            [s.section_id for s in parse_new_note_stable(note).sections_v2],
        )

    def test_new_note_section_ids_do_not_follow_the_system_temp_dir(self) -> None:
        """A frozen dataset's ids must not depend on the shell's TMPDIR."""
        note = self.new_note(_note("新笔记", ("节", _body("甲"))))
        before = [s.section_id for s in parse_new_note_stable(note).sections_v2]
        other_tmp = self.tmp / "another-tmp"
        other_tmp.mkdir()
        with mock.patch("tempfile.gettempdir", return_value=str(other_tmp)):
            after = [s.section_id for s in parse_new_note_stable(note).sections_v2]
        self.assertEqual(before, after)
        self.assertEqual(list(other_tmp.iterdir()), [])

    def test_parsed_note_text_is_not_left_on_disk(self) -> None:
        note = self.new_note(_note("新笔记", ("节", _body("甲"))))
        parse_new_note_stable(note)
        leftovers = [p for p in (self.tmp / "replay").rglob("*") if p.is_file()]
        self.assertEqual(leftovers, [])


class Bm25SectionTests(_Base):
    notes = {
        "Mixed.md": _note(
            "混合笔记",
            ("相关节", "量子纠缠测试短语出现在这里。" * 25),
            ("无关节", "苹果香蕉橙子梨水果清单。" * 25),
        ),
    }

    def test_only_relevant_section_hits_bm25(self) -> None:
        note = self.new_note(_note("新笔记", ("别的", "量子纠缠测试短语也出现在新章节。" * 25)))
        sid = self.section_id_by_heading(note, "别的")
        hits = self.recall(note, sid)
        by_heading = {h.heading_path.split(" > ")[-1]: h for h in hits}
        self.assertIn("相关节", by_heading)
        self.assertIsNotNone(self.channel(by_heading["相关节"], "bm25"))
        self.assertEqual(self.channel(by_heading["相关节"], "bm25").rank, 1)
        if "无关节" in by_heading and self.channel(by_heading["无关节"], "bm25"):
            self.assertGreater(
                self.channel(by_heading["相关节"], "bm25").score,
                self.channel(by_heading["无关节"], "bm25").score,
            )


class LinkSectionTests(_Base):
    notes = {
        "Target.md": _note("目标笔记", ("要点", _body("丁")), ("其他", _body("丙"))),
        "Nearby.md": _note("附近笔记", ("说明一", _body("丙")), ("说明二", _body("甲"))),
        "Backref.md": _note("回链笔记", ("回链", "这里提到 [[新笔记]] 的内容。" * 20)),
        "Shared.md": _note("共享笔记", ("共享", "同时链接 [[共同甲]] 与 [[共同乙]] 两个目标。" * 12)),
    }

    def test_heading_link_note_link_backlink_and_shared(self) -> None:
        body = "链接 [[Target#要点]] 以及 [[Nearby]] 和 [[共同甲]]、[[共同乙]]。" + _body("甲")
        note = self.new_note(_note("新笔记", ("链接节", body)))
        sid = self.section_id_by_heading(note, "链接节")
        hits = self.recall(note, sid, k=50, max_per_note=50)
        by = {(h.note_key, h.heading_path.split(" > ")[-1]): h for h in hits}

        direct = by[(self.key_of("Target.md"), "要点")]
        self.assertEqual(self.channel(direct, "link").score, 1.0)
        self.assertNotIn((self.key_of("Target.md"), "其他"), {k for k, h in by.items() if self.channel(h, "link")})

        nearest = by[(self.key_of("Nearby.md"), "说明二")]
        self.assertEqual(self.channel(nearest, "link").score, 1.0)
        self.assertIsNone(self.channel(by[(self.key_of("Nearby.md"), "说明一")], "link"))

        backref = by[(self.key_of("Backref.md"), "回链")]
        self.assertEqual(self.channel(backref, "link").score, 1.0)

        shared = by[(self.key_of("Shared.md"), "共享")]
        self.assertEqual(self.channel(shared, "link").score, 0.5)


class IdentityAndLifecycleTests(_Base):
    notes = {
        "Same.md": _note("标题甲", ("正文", _body("甲"))),
        "Gone.md": _note("将删除", ("正文", _body("甲"))),
        "New.md": _note("新笔记", ("自身", _body("甲"))),
    }

    def test_headingless_section_uses_note_title(self) -> None:
        content = f"{_body('甲', 60)}\n\n# 标题甲\n\n## 其他\n\n{_body('乙')}\n"
        note = self.new_note(content, path="Elsewhere.md", title="标题甲")
        first = self.sections_of(note)[0]
        self.assertIsNone(first.heading_path)
        hits = self.recall(note, first.section_id, k=50)
        same = [h for h in hits if h.note_key == self.key_of("Same.md")]
        self.assertTrue(same)
        self.assertEqual(self.channel(same[0], "title").score, 1.0)

    def test_new_note_own_sections_never_candidates(self) -> None:
        note = self.new_note(self.notes["New.md"], path="New.md")  # same path as an indexed note
        sid = self.sections_of(note)[-1].section_id
        hits = self.recall(note, sid, k=50, max_per_note=50)
        self.assertNotIn(self.key_of("New.md"), {h.note_key for h in hits})

    def test_deleted_note_gone_from_index_and_results(self) -> None:
        (self.repo / "Gone.md").unlink()
        self.commit = _commit(self.repo, when="2026-02-02T00:00:00+00:00")
        stats = self.sync()
        self.assertEqual(stats.deleted_notes, 1)
        with sqlite3.connect(self.db) as con:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM relation_section_fts WHERE heading LIKE '%将删除%'").fetchone()[0], 0)
            fts_ids = {r[0] for r in con.execute("SELECT note_id FROM relation_section_fts")}
            section_ids = {r[0] for r in con.execute("SELECT note_id FROM section_v2")}
            self.assertEqual(fts_ids, section_ids)
        note = self.new_note(_note("别的", ("节", _body("甲"))), path="Other.md", title="别的")
        sid = self.sections_of(note)[-1].section_id
        hits = self.recall(note, sid, k=50, max_per_note=50)
        self.assertTrue(all(h.heading_path != "将删除 > 正文" for h in hits))

    def test_update_replaces_section_rows(self) -> None:
        _write(self.repo, "Same.md", _note("标题甲", ("改写后", _body("乙"))))
        self.commit = _commit(self.repo, when="2026-02-02T00:00:00+00:00")
        stats = self.sync()
        self.assertEqual(stats.updated_notes, 1)
        with sqlite3.connect(self.db) as con:
            headings = [r[0] for r in con.execute("SELECT heading FROM relation_section_fts WHERE heading LIKE '标题甲%'")]
        self.assertEqual(headings, ["标题甲 > 改写后"])


class BackfillTests(_Base):
    notes = {
        "Old.md": _note("旧笔记", ("旧节", "老笔记独有词汇忒忒忒忒忒忒。" * 25)),
        "Other.md": _note("别笔记", ("别节", _body("乙"))),
    }

    def _bm25_hit(self) -> bool:
        note = self.new_note(_note("新", ("节", "老笔记独有词汇忒忒忒忒忒忒也在这里。" * 25)), path="Q.md", title="新")
        sid = self.sections_of(note)[-1].section_id
        hits = self.recall(note, sid, k=50)
        return any(h.note_key == self.key_of("Old.md") and self.channel(h, "bm25") for h in hits)

    def test_fresh_sync_needs_no_backfill(self) -> None:
        self.assertEqual(self.sync().section_fts_backfilled_rows, 0)
        self.assertTrue(self._bm25_hit())

    def test_old_db_without_table_is_backfilled_for_unchanged_notes(self) -> None:
        with sqlite3.connect(self.db) as con:
            con.execute("DROP TABLE relation_section_fts;")
        stats = self.sync()
        self.assertEqual(stats.skipped_unchanged_notes, 2)
        self.assertEqual(stats.created_notes + stats.updated_notes, 0)
        self.assertGreaterEqual(stats.section_fts_backfilled_rows, 2)
        self.assertTrue(self._bm25_hit())

    def test_note_with_no_rows_is_backfilled(self) -> None:
        with sqlite3.connect(self.db) as con:
            note_id = con.execute("SELECT note_id FROM note WHERE path = 'Old.md'").fetchone()[0]
            con.execute("DELETE FROM relation_section_fts WHERE note_id = ?;", (note_id,))
        self.assertFalse(self._bm25_hit())
        stats = self.sync()
        self.assertGreaterEqual(stats.section_fts_backfilled_rows, 1)
        self.assertTrue(self._bm25_hit())


_DUP = _paras("重", 2)


class SectionVectorMatrixTests(_Base):
    """E1: the vector channel's float32 matrix against the pure-Python per-segment scan it replaced.

    Random unit vectors (24 dims) over 13 eligible sections / 30+ segments; "矩阵一 > 重复" and
    "矩阵二 > 重复" have identical text, hence identical vectors and an exact tie.
    """

    fake_embed = staticmethod(_random_embed_texts)
    notes = {
        "M1.md": _note("矩阵一", ("一节", _paras("甲", 3)), ("二节", _paras("乙", 2)), ("重复", _DUP)),
        "M2.md": _note("矩阵二", ("一节", _paras("丙", 3)), ("重复", _DUP)),
        "M3.md": _note("矩阵三", ("甲节", _paras("丁", 3)), ("乙节", _paras("戊", 2)), ("丙节", _paras("己", 1))),
        "M4.md": _note("矩阵四", ("一", _paras("庚", 3)), ("二", _paras("辛", 2))),
        "M5.md": _note("矩阵五", ("一", _paras("壬", 3)), ("二", _paras("癸", 3)), ("三", _paras("子", 1))),
        "Shell.md": "# 壳笔记\n\n## 空节\n",
    }

    def setUp(self) -> None:
        super().setUp()
        # Same heading as the two identical sections: the title channel ties them exactly too.
        self.note = self.new_note(_note("新笔记", ("重复", _paras("新", 3))))
        self.sid = self.section_id_by_heading(self.note, "重复")
        connection = sqlite3.connect(self.db)
        connection.row_factory = sqlite3.Row
        try:
            self.eligible, _shells = _load_candidate_sections(
                connection, excluded_note_ids=set(), excluded_section_ids=set(), min_body_chars=10
            )
            self.segments = [
                (row["section_id"], row["text"])
                for row in connection.execute("SELECT section_id, text FROM chunk_v2 ORDER BY section_id, chunk_id;")
            ]
        finally:
            connection.close()

    def section(self, heading_path: str) -> str:
        return next(section_id for section_id, row in self.eligible.items() if row.heading_path == heading_path)

    def segment_texts(self, section_id: str) -> list[str]:
        return [text for sid, text in self.segments if sid == section_id]

    def duplicates(self) -> tuple[str, str]:
        first, second = self.section("矩阵一 > 重复"), self.section("矩阵二 > 重复")
        # Same segment texts (chunk_id is a hash, so their row order may differ).
        self.assertEqual(sorted(self.segment_texts(first)), sorted(self.segment_texts(second)))
        return first, second

    def queries(self) -> list["array.array[float]"]:
        """The new section's own segment vectors, as recall_sections gets them."""
        texts = [c.text for c in parse_new_note_stable(self.note).chunks_v2 if c.section_id == self.sid]
        with mock.patch("app.relations.snapshot.embed_texts", side_effect=self.fake_embed):
            return [array.array("f", vector) for vector in self.embedder.embed(texts)]

    def reference(self, queries, eligible=None) -> dict[str, float]:  # noqa: ANN001
        return _reference_vector_table(
            self.db, cache=self.cache, model=_MODEL, query_vectors=queries, eligible=eligible or self.eligible
        )

    def assertSameTable(self, table: dict[str, float], reference: dict[str, float]) -> None:  # noqa: N802
        self.assertEqual(set(table), set(reference))
        for section_id, score in reference.items():
            self.assertLessEqual(abs(table[section_id] - score), 1e-9, section_id)
        self.assertEqual(_ranked(table), _ranked(reference))

    def test_table_matches_the_pure_python_scan_section_by_section(self) -> None:
        index = build_section_vector_index(self.db, cache=self.cache, model=_MODEL)
        self.assertEqual(index.matrix.dtype, np.float32)
        self.assertEqual(index.matrix.shape, (len(self.segments), _RANDOM_DIM))
        self.assertEqual(list(index.section_ids), [section_id for section_id, _text in self.segments])
        self.assertGreaterEqual(len(self.eligible), 12)
        self.assertGreaterEqual(len(self.segments), 30)

        queries = self.queries()
        self.assertGreaterEqual(len(queries), 2)
        table = _section_vector_table(index, query_vectors=queries, eligible=self.eligible)
        reference = self.reference(queries)
        self.assertEqual(len(reference), len(self.eligible))
        self.assertSameTable(table, reference)
        first, second = self.duplicates()
        self.assertEqual(reference[first], reference[second])
        self.assertEqual(table[first], table[second])  # bit-identical: still an exact tie

    def test_recall_is_the_same_with_and_without_a_prebuilt_index(self) -> None:
        index = build_section_vector_index(self.db, cache=self.cache, model=_MODEL)
        without = self.recall(self.note, self.sid, k=50, max_per_note=50)
        prebuilt = self.recall(self.note, self.sid, k=50, max_per_note=50, vector_index=index)
        self.assertEqual([h.model_dump() for h in without], [h.model_dump() for h in prebuilt])

        def channel_order(name: str) -> list[str]:
            hits = [h for h in without if self.channel(h, name)]
            return [h.section_id for h in sorted(hits, key=lambda h: self.channel(h, name).rank)]

        # Both channels that read the cosine table rank as the pure-Python scan would.
        reference = self.reference(self.queries())
        self.assertEqual(channel_order("vector"), _ranked(reference)[:20])
        first, second = self.duplicates()
        self.assertEqual(channel_order("title"), sorted([first, second]))  # cosine tie -> section_id

    def test_segments_without_a_cached_vector_are_skipped(self) -> None:
        several, single = self.section("矩阵一 > 一节"), self.section("矩阵三 > 丙节")
        self.assertGreaterEqual(len(self.segment_texts(several)), 2)
        self.assertEqual(len(self.segment_texts(single)), 1)
        dropped = [self.segment_texts(several)[0], self.segment_texts(single)[0]]
        connection = sqlite3.connect(self.tmp / "cache.sqlite3")
        with connection:
            connection.executemany(
                "DELETE FROM embedding_cache WHERE cache_key = ?;", [(cache_key(_MODEL, text),) for text in dropped]
            )
        connection.close()

        index = build_section_vector_index(self.db, cache=self.cache, model=_MODEL)
        self.assertEqual(index.matrix.shape[0], len(self.segments) - 2)
        queries = self.queries()
        table = _section_vector_table(index, query_vectors=queries, eligible=self.eligible)
        self.assertIn(several, table)  # its other segments still count
        self.assertNotIn(single, table)  # no segment left with a vector
        self.assertSameTable(table, self.reference(queries))

        # Nothing cached for this model at all: an empty matrix and an empty table.
        empty = build_section_vector_index(self.db, cache=self.cache, model="another-model")
        self.assertEqual(empty.matrix.shape[0], 0)
        self.assertEqual(_section_vector_table(empty, query_vectors=queries, eligible=self.eligible), {})

    def test_only_eligible_sections_and_no_table_without_query_vectors(self) -> None:
        index = build_section_vector_index(self.db, cache=self.cache, model=_MODEL)
        queries = self.queries()
        not_eligible = {section_id for section_id in index.section_ids if section_id not in self.eligible}
        self.assertTrue(not_eligible)  # the empty shell has a segment with a vector
        table = _section_vector_table(index, query_vectors=queries, eligible=self.eligible)
        self.assertFalse(not_eligible & set(table))

        subset = {sid: row for sid, row in self.eligible.items() if not row.heading_path.startswith("矩阵一")}
        self.assertLess(len(subset), len(self.eligible))
        table = _section_vector_table(index, query_vectors=queries, eligible=subset)
        self.assertEqual(set(table), set(subset))
        self.assertSameTable(table, self.reference(queries, subset))

        self.assertEqual(_section_vector_table(index, query_vectors=[], eligible=self.eligible), {})


class SectionRecallContextTests(_Base):
    """E1b: the per-new-note part of recall_sections, built once (``context``), gives the same results."""

    fake_embed = staticmethod(_random_embed_texts)
    notes = {
        **SectionVectorMatrixTests.notes,  # including the two identical "重复" sections
        "Back.md": _note("回链笔记", ("回链", "这里提到 [[新笔记]] 的内容。" * 20)),
        "Shared.md": _note("共享笔记", ("共享", "同时链接 [[共同甲]] 与 [[共同乙]] 两个目标。" * 12)),
    }
    new_content = _note(
        "新笔记",
        ("重复", _paras("新", 3)),
        ("一节", _paras("新一", 2)),
        ("链接", "链接 [[矩阵三#甲节]] 以及 [[矩阵四]] 和 [[共同甲]]、[[共同乙]]。\n\n" + _paras("新链", 1)),
    )

    def context(self, note: NoteVersion, db: Path | None = None, **kwargs):  # noqa: ANN003
        return build_section_recall_context(db or self.db, note, cache=self.cache, model=_MODEL, **kwargs)

    @staticmethod
    def dump(hits: list[SectionHit]) -> list[dict]:
        return [hit.model_dump() for hit in hits]

    def recall_ref(self, note: NoteVersion, section: SectionRef, **kwargs) -> list[SectionHit]:
        with mock.patch("app.relations.snapshot.embed_texts", side_effect=self.fake_embed):
            return recall_sections(
                self.db,
                section,
                note,
                lineage_index=self.lineage_index(),
                embed_cache=self.cache,
                embed_model=_MODEL,
                embedder=self.embedder,
                **kwargs,
            )

    def test_same_results_with_and_without_context_for_every_section(self) -> None:
        notes = [
            self.new_note(self.new_content),
            # Same path as an indexed note: its own sections are dropped from the context's table.
            self.new_note(self.new_content, path="M5.md", title="矩阵五"),
        ]
        channels: set[str] = set()
        tie_seen = False
        for note in notes:
            context = self.context(note)
            sections = self.sections_of(note)
            self.assertGreaterEqual(len(sections), 3)
            for section in sections:
                for limits in ({}, {"k": 50, "max_per_note": 50}):
                    without = self.recall(note, section.section_id, **limits)
                    with_context = self.recall(note, section.section_id, context=context, **limits)
                    with_both = self.recall(
                        note, section.section_id, context=context, vector_index=context.vector_index, **limits
                    )
                    self.assertEqual(self.dump(without), self.dump(with_context))
                    self.assertEqual(self.dump(without), self.dump(with_both))
                    channels |= {c.channel for hit in without for c in hit.recall.channels}
                    title_cosines = [
                        self.channel(hit, "title").detail["max_cosine"] for hit in without if self.channel(hit, "title")
                    ]
                    tie_seen |= len(title_cosines) != len(set(title_cosines))
        self.assertEqual(channels, {"title", "bm25", "vector", "link"})
        self.assertTrue(tie_seen)  # the two identical sections tie in the title channel

        # With a context, the candidate-section table is not read again.
        note = notes[0]
        context = self.context(note)
        with mock.patch(
            "app.relations.candidates._load_candidate_sections", wraps=_load_candidate_sections
        ) as load_spy:
            self.recall(note, self.sections_of(note)[0].section_id, context=context)
        self.assertEqual(load_spy.call_count, 0)

    def test_library_section_with_the_new_sections_id_is_dropped_the_same_way(self) -> None:
        note = self.new_note(self.new_content)
        context = self.context(note)
        section = section_ref_from_v2(next(s for s in self.sections_of(note) if (s.heading_path or "").endswith("重复")))
        plain = self.recall_ref(note, section, k=50, max_per_note=50)
        taken = plain[0].section_id
        # recall_sections finds the new section by its lines and text; the id it was given
        # excludes the library section that has it.
        colliding = section.model_copy(update={"section_id": taken})
        without = self.recall_ref(note, colliding, k=50, max_per_note=50)
        with_context = self.recall_ref(note, colliding, k=50, max_per_note=50, context=context)
        self.assertEqual(self.dump(without), self.dump(with_context))
        self.assertNotIn(taken, {hit.section_id for hit in without})
        self.assertTrue(without)
        # The context itself is untouched: the next section still sees that library section.
        self.assertIn(taken, context.eligible)
        self.assertEqual(self.dump(self.recall_ref(note, section, k=50, max_per_note=50, context=context)), self.dump(plain))

    def test_context_built_for_something_else_raises(self) -> None:
        note = self.new_note(self.new_content)
        sid = self.sections_of(note)[-1].section_id
        other_db = self.tmp / "other.sqlite3"
        shutil.copyfile(self.db, other_db)
        cases = {
            "another new note": {"context": self.context(self.new_note(self.new_content, path="Other.md"))},
            "another threshold": {"context": self.context(note, min_candidate_body_chars=0)},
            "another db": {"context": self.context(note, db=other_db)},
            "another matrix": {
                "context": self.context(note),
                "vector_index": build_section_vector_index(self.db, cache=self.cache, model=_MODEL),
            },
        }
        for name, kwargs in cases.items():
            with self.subTest(name), self.assertRaisesRegex(ValueError, "context|vector_index"):
                self.recall(note, sid, **kwargs)
        # The threshold is checked both ways round.
        with self.assertRaisesRegex(ValueError, "min_candidate_body_chars"):
            self.recall(note, sid, context=self.context(note), min_candidate_body_chars=0)


class SectionRecallMemoryTests(_Base):
    """E1c: while the index db is unchanged, build_section_recall_context reuses the library tables it read."""

    fake_embed = staticmethod(_random_embed_texts)
    notes = SectionRecallContextTests.notes
    new_content = SectionRecallContextTests.new_content

    def setUp(self) -> None:
        super().setUp()
        self.load_spy = self.spy("_load_candidate_sections", _load_candidate_sections)
        self.matrix_spy = self.spy("build_section_vector_index", build_section_vector_index)

    def spy(self, name: str, real):  # noqa: ANN001, ANN201
        patcher = mock.patch(f"app.relations.candidates.{name}", wraps=real)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def reads(self) -> tuple[int, int]:
        """How often the candidate-section table was read and the matrix built so far."""
        return self.load_spy.call_count, self.matrix_spy.call_count

    @staticmethod
    def memory() -> _LibraryRecallMemory:
        return candidates_module._LIBRARY_RECALL_MEMORY

    def build(self, note: NoteVersion, **kwargs) -> SectionRecallContext:  # noqa: ANN003
        kwargs = {"cache": self.cache, "model": _MODEL, **kwargs}
        return build_section_recall_context(self.db, note, **kwargs)

    def assertSameContext(self, a: SectionRecallContext, b: SectionRecallContext) -> None:  # noqa: N802
        self.assertEqual(
            (a.db, a.new_note_path, a.min_candidate_body_chars, a.new_note_ids),
            (b.db, b.new_note_path, b.min_candidate_body_chars, b.new_note_ids),
        )
        self.assertEqual(a.note_rows, b.note_rows)
        self.assertEqual(list(a.eligible.items()), list(b.eligible.items()))  # order too
        self.assertEqual(a.identity_by_note, b.identity_by_note)
        self.assertEqual(a.sections_by_note, b.sections_by_note)
        self.assertEqual(a.vector_index.section_ids, b.vector_index.section_ids)
        np.testing.assert_array_equal(a.vector_index.matrix, b.vector_index.matrix)

    def assertSameRecall(self, note: NoteVersion, a: SectionRecallContext, b: SectionRecallContext) -> None:  # noqa: N802
        for section in self.sections_of(note):
            for limits in ({}, {"k": 50, "max_per_note": 50}):
                self.assertEqual(
                    [h.model_dump() for h in self.recall(note, section.section_id, context=a, **limits)],
                    [h.model_dump() for h in self.recall(note, section.section_id, context=b, **limits)],
                )

    def blank_section(self, heading_path: str) -> str:
        """Commit a write to the index db: that section becomes an empty shell (same file size)."""
        context = self.build(self.new_note(self.new_content), reuse=False)
        section_id = next(sid for sid, row in context.eligible.items() if row.heading_path == heading_path)
        connection = sqlite3.connect(self.db)
        with connection:
            connection.execute("UPDATE section_v2 SET text = ? WHERE section_id = ?;", ("## 空\n", section_id))
        connection.close()
        return section_id

    def test_unchanged_db_is_read_once_for_several_new_notes(self) -> None:
        notes = [
            self.new_note(self.new_content),
            # Same path as an indexed note: its own sections are no candidates.
            self.new_note(self.new_content, path="M5.md", title="矩阵五"),
        ]
        first = self.build(notes[0])
        self.assertEqual(self.reads(), (1, 1))
        second = self.build(notes[1])
        self.assertEqual(self.reads(), (1, 1))  # nothing read again
        self.assertIs(second.vector_index, first.vector_index)
        self.assertIs(second.note_rows, first.note_rows)
        self.assertTrue(second.new_note_ids)
        self.assertFalse({row.note_id for row in second.eligible.values()} & second.new_note_ids)
        self.assertLess(len(second.eligible), len(first.eligible))

        for note, context in zip(notes, (first, second)):
            fresh = self.build(note, reuse=False)
            self.assertSameContext(context, fresh)
            self.assertSameRecall(note, context, fresh)
            # ... and the same as recall_sections reading the db itself.
            for section in self.sections_of(note):
                self.assertEqual(
                    [h.model_dump() for h in self.recall(note, section.section_id, context=context)],
                    [h.model_dump() for h in self.recall(note, section.section_id)],
                )

    def test_a_commit_is_noticed_even_with_size_and_mtime_restored(self) -> None:
        note = self.new_note(self.new_content)
        stale = self.build(note)
        before = os.stat(self.db)
        blanked = self.blank_section("矩阵三 > 甲节")
        os.utime(self.db, ns=(before.st_atime_ns, before.st_mtime_ns))
        after = os.stat(self.db)
        # Only the header's change counter tells the two states apart.
        self.assertEqual((after.st_size, after.st_mtime_ns), (before.st_size, before.st_mtime_ns))
        reads = self.reads()
        current = self.build(note)
        self.assertEqual(self.reads()[0], reads[0] + 1)
        self.assertEqual(self.reads()[1], reads[1] + 1)
        self.assertIn(blanked, stale.eligible)
        self.assertNotIn(blanked, current.eligible)
        fresh = self.build(note, reuse=False)
        self.assertSameContext(current, fresh)
        self.assertSameRecall(note, current, fresh)

    def test_a_resync_with_a_changed_note_is_noticed(self) -> None:
        note = self.new_note(self.new_content)
        stale = self.build(note)
        _write(self.repo, "M6.md", _note("矩阵六", ("新加", _paras("丑", 2))))
        self.commit = _commit(self.repo, when="2026-02-02T00:00:00+00:00")
        self.assertEqual(self.sync().created_notes, 1)
        reads = self.reads()
        current = self.build(note)
        self.assertEqual(self.reads(), (reads[0] + 1, reads[1] + 1))
        added = {row.heading_path for row in current.eligible.values()} - {row.heading_path for row in stale.eligible.values()}
        self.assertEqual(added, {"矩阵六 > 新加"})
        fresh = self.build(note, reuse=False)
        self.assertSameContext(current, fresh)
        self.assertSameRecall(note, current, fresh)

    def test_another_model_threshold_or_cache_file_is_not_reused(self) -> None:
        note = self.new_note(self.new_content)
        shutil.copyfile(self.tmp / "cache.sqlite3", self.tmp / "other-cache.sqlite3")  # same vectors, other file
        other_cache = EmbedCache(self.tmp / "other-cache.sqlite3")
        self.addCleanup(other_cache.close)
        self.build(note)
        for change in ({"model": "another-model"}, {"min_candidate_body_chars": 0}, {"cache": other_cache}):
            with self.subTest(**{key: str(value) for key, value in change.items()}):
                self.build(note)  # back to the defaults: remembered again (one slot)
                reads = self.reads()
                self.build(note, **change)
                self.assertEqual(self.reads(), (reads[0] + 1, reads[1] + 1))

    def test_reuse_false_and_recall_without_context_leave_the_memory_alone(self) -> None:
        note = self.new_note(self.new_content)
        sid = self.sections_of(note)[0].section_id
        self.recall(note, sid)
        self.build(note, reuse=False)
        self.assertIsNone(self.memory().tables)
        remembered = self.build(note)
        tables = self.memory().tables
        self.assertIsNotNone(tables)
        self.recall(note, sid)
        reads = self.reads()
        fresh = self.build(note, reuse=False)
        self.assertEqual(self.reads(), (reads[0] + 1, reads[1] + 1))  # reuse=False reads, ...
        self.assertIsNot(fresh.vector_index, remembered.vector_index)
        self.assertIs(self.memory().tables, tables)  # ... and keeps nothing
        self.build(note)
        self.assertEqual(self.reads(), (reads[0] + 1, reads[1] + 1))

    def test_a_write_while_reading_is_returned_but_not_kept(self) -> None:
        note = self.new_note(self.new_content)
        target = next(
            sid for sid, row in self.build(note, reuse=False).eligible.items() if row.heading_path == "矩阵三 > 甲节"
        )
        writes: list[str] = []

        def write_then_read(connection, **kwargs):  # noqa: ANN001, ANN003
            # Between the two fingerprints: another connection commits a write.
            if not writes:
                writer = sqlite3.connect(self.db)
                with writer:
                    writer.execute("UPDATE section_v2 SET text = ? WHERE section_id = ?;", ("## 空\n", target))
                writer.close()
                writes.append(target)
            return _load_candidate_sections(connection, **kwargs)

        with mock.patch("app.relations.candidates._load_candidate_sections", side_effect=write_then_read):
            during = self.build(note)
        self.assertEqual(writes, [target])
        self.assertNotIn(target, during.eligible)  # what it read is returned ...
        self.assertIsNone(self.memory().tables)  # ... but not remembered
        reads = self.reads()
        again = self.build(note)
        self.assertEqual(self.reads(), (reads[0] + 1, reads[1] + 1))
        self.assertSameContext(again, self.build(note, reuse=False))
        reads = self.reads()
        self.build(note)
        self.assertEqual(self.reads(), reads)  # remembered this time


class HelperTests(unittest.TestCase):
    def test_empty_shell_rule(self) -> None:
        self.assertTrue(is_empty_shell_section("## 只有标题\n"))
        self.assertTrue(is_empty_shell_section("# 标题\n\n## 子标题\n  \n"))
        self.assertTrue(is_empty_shell_section("## 标题\n\n九个字正文内容。\n"))  # 8 chars of body
        self.assertFalse(is_empty_shell_section("## 标题\n\n十二个字的短正文内容在此。\n"))
        self.assertEqual(section_body_char_count("## 标题\n\n 正 文 \n"), 2)
        self.assertFalse(is_empty_shell_section("## 标题\n\n五个字正文。", min_body_chars=3))

    def test_section_ref_from_v2_maps_none_heading_to_empty(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "a.md"
            p.write_text("前言一些文字内容。\n\n# 标题\n\n" + _body("甲") + "\n", encoding="utf-8")
            first = parse_markdown_note(p).sections_v2[0]
        self.assertIsNone(first.heading_path)
        ref = section_ref_from_v2(first)
        self.assertIsInstance(ref, SectionRef)
        self.assertEqual(ref.heading_path, "")
        self.assertEqual((ref.section_id, ref.start_line, ref.end_line, ref.text, ref.char_count),
                         (first.section_id, first.start_line, first.end_line, first.text, first.char_count))


if __name__ == "__main__":
    unittest.main()
