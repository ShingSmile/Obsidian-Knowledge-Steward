"""Tests for T06: backend/app/relations/materials.py.

Builds one throwaway git repo (same style as test_relations_candidates.py)
with a handful of fixture notes, syncs it into a throwaway snapshot db via
``snapshot.sync_index`` with a small deterministic, offline "fake
vectorizer" (task card: "单测一律用假向量器，不联网") -- no test here ever
touches the network. ``build_materials()`` is this module's one public
entry point, so every test here drives it directly rather than reaching
into its private helpers.

The fake vectorizer below is deliberately a tiny *lookup table* keyed by a
unique marker substring in each fixture text (not a generic hash of
arbitrary text): this makes every cosine score in the ranking tests exactly
hand-computable (parallel marker vectors -> cosine 1.0, distinct markers'
basis vectors -> cosine 0.0), which is what the task card's acceptance
bullet asks for ("材料包规则...在夹具上与手算一致").
"""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import os
import subprocess
import tempfile
import unittest
from unittest import mock

from app.relations.contracts import NoteVersion
from app.relations.ledger import Ledger
from app.relations.materials import build_materials
from app.relations.snapshot import (
    CachedEmbedder,
    EmbedCache,
    EmbeddingConfig,
    checkout,
    sync_index,
)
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


# ---------------------------------------------------------------------------
# Marker-based fake vectorizer: four orthogonal basis vectors, picked by
# whichever unique marker substring a text contains. Any text with none of
# the markers (there should be none in these fixtures) falls back to a
# constant, non-zero vector so it never degenerates to an all-zero vector.
# ---------------------------------------------------------------------------

MARK_FAR1 = "远标记AAA"
MARK_SHARED = "共享标记ZZZ"
MARK_FAR2 = "远标记BBB"
MARK_FAR3 = "远标记CCC"

_FAKE_MODEL = "fake-model"
_MARKER_VECTORS = {
    MARK_SHARED: [1.0, 0.0, 0.0, 0.0],
    MARK_FAR1: [0.0, 1.0, 0.0, 0.0],
    MARK_FAR2: [0.0, 0.0, 1.0, 0.0],
    MARK_FAR3: [0.0, 0.0, 0.0, 1.0],
}
_DEFAULT_VECTOR = [1.0, 1.0, 1.0, 1.0]


def _fake_embed_vector(text: str) -> list[float]:
    for marker, vector in _MARKER_VECTORS.items():
        if marker in text:
            return list(vector)
    return list(_DEFAULT_VECTOR)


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


def _now() -> datetime:
    return datetime(2026, 1, 1, tzinfo=UTC)


def _candidate_note_version(*, note_key: str, path: str, content: str, title: str) -> NoteVersion:
    return NoteVersion(
        note_key=note_key,
        path=path,
        title=title,
        commit="c" * 40,
        first_add_time=_now(),
        folder="",
        content=content,
        char_count=len(content),
    )


def _new_note_version(*, content: str, note_key: str = "n_new00000001", path: str = "新笔记.md") -> NoteVersion:
    return NoteVersion(
        note_key=note_key,
        path=path,
        title="新笔记",
        commit="0" * 40,
        first_add_time=_now(),
        folder="",
        content=content,
        char_count=len(content),
    )


# ---------------------------------------------------------------------------
# Fixture repo: four candidate notes exercising every materials.py rule.
# ---------------------------------------------------------------------------

_SEGMENTS_PATH = "Segments.md"
_SEGMENTS_CONTENT = (
    "# 片段候选\n\n"
    "## 子标题一\n\n" + MARK_FAR1 + ("填充文字内容。" * 85) + "\n\n"
    "## 子标题二\n\n" + MARK_SHARED + ("填充文字内容。" * 85) + "\n\n"
    "## 子标题三\n\n" + MARK_FAR2 + ("填充较短内容。" * 45) + "\n\n"
    "## 子标题四\n\n" + MARK_FAR3 + ("另一段内容。" * 45) + "\n"
)
# Hand-computed (see module docstring): chunk texts are
# [子标题一(FAR1,len=618), 子标题二(SHARED,len=611), 子标题三(FAR2,len=330), 子标题四(FAR3,len=285)]
# -- verified empirically while writing this fixture (parse_markdown_note
# against this exact text yields exactly these four chunks, in this order).

_ONE_CHUNK_PATH = "OneChunk.md"
_ONE_CHUNK_CONTENT = "# 单段候选\n\n" + ("只有一段内容。" * 30) + "\n"

_MANY_HEADINGS_PATH = "ManyHeadings.md"
_MANY_HEADINGS_CONTENT = "# 多标题候选\n\n" + "".join(
    f"## 标题{index:02d}\n\n简短内容{index}。\n\n" for index in range(1, 13)
)

_FM_CANDIDATE_PATH = "FMCandidate.md"
_FM_CANDIDATE_CONTENT = (
    "---\nstatus: draft\ntags: [x]\n---\n\n"
    "# FM候选笔记\n\n"
    "## 子节一\n\n" + ("正文内容一。" * 40) + "\n\n"
    "## 子节二\n\n" + MARK_SHARED + ("正文内容二。" * 40) + "\n"
)


def _sync_with_fake_embedder(db_path: Path, worktree: Path, *, ledger: Ledger, run_id: str, cache: EmbedCache) -> None:
    embedder = CachedEmbedder(_embedding_config(), cache, ledger, run_id)
    with mock.patch("app.relations.snapshot.embed_texts", side_effect=_fake_embed_texts):
        sync_index(db_path, worktree, exclude_dirs=(), embedder=embedder)


class BuildMaterialsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temp_dir_ctx = tempfile.TemporaryDirectory()
        self.temp_dir = Path(self._temp_dir_ctx.name)
        self.addCleanup(self._temp_dir_ctx.cleanup)

        self.repo = self.temp_dir / "vault-clone"
        self.repo.mkdir()
        _init_repo(self.repo)
        _write(self.repo, _SEGMENTS_PATH, _SEGMENTS_CONTENT)
        _write(self.repo, _ONE_CHUNK_PATH, _ONE_CHUNK_CONTENT)
        _write(self.repo, _MANY_HEADINGS_PATH, _MANY_HEADINGS_CONTENT)
        _write(self.repo, _FM_CANDIDATE_PATH, _FM_CANDIDATE_CONTENT)
        self.commit = _commit(self.repo, when="2026-01-01T00:00:00+00:00")

        self.db_path = self.temp_dir / "snapshot.sqlite3"
        self.cache = EmbedCache(self.temp_dir / "embed_cache.sqlite3")
        self.addCleanup(self.cache.close)
        self.ledger = Ledger(self.temp_dir / "ledger.jsonl")

        checkout(self.repo, self.commit)
        _sync_with_fake_embedder(self.db_path, self.repo, ledger=self.ledger, run_id="run-1", cache=self.cache)

        self.embedder = CachedEmbedder(_embedding_config(), self.cache, self.ledger, "run-1")

    def _build(self, new_note: NoteVersion, candidate: NoteVersion):
        with mock.patch("app.relations.snapshot.embed_texts", side_effect=_fake_embed_texts):
            return build_materials(new_note, candidate, db=self.db_path, embedder=self.embedder)

    # -- new_note_text / new_note_truncated --------------------------------

    def test_new_note_text_truncated_over_3000_chars(self) -> None:
        body = "x" * 3500
        new_note = _new_note_version(content=f"# 标题\n\n{body}")
        candidate = _candidate_note_version(
            note_key="n_c1", path=_ONE_CHUNK_PATH, content=_ONE_CHUNK_CONTENT, title="单段候选"
        )
        materials = self._build(new_note, candidate)
        self.assertTrue(materials.new_note_truncated)
        self.assertEqual(len(materials.new_note_text), 3000)
        expected = ("# 标题\n\n" + body).strip()[:3000]
        self.assertEqual(materials.new_note_text, expected)

    def test_new_note_text_not_truncated_when_at_or_under_3000_chars(self) -> None:
        body = "y" * 2990  # "# 标题\n\n" + body is comfortably <= 3000
        new_note = _new_note_version(content=f"# 标题\n\n{body}")
        candidate = _candidate_note_version(
            note_key="n_c1", path=_ONE_CHUNK_PATH, content=_ONE_CHUNK_CONTENT, title="单段候选"
        )
        materials = self._build(new_note, candidate)
        self.assertFalse(materials.new_note_truncated)
        self.assertEqual(materials.new_note_text, ("# 标题\n\n" + body).strip())

    def test_new_note_text_strips_frontmatter(self) -> None:
        new_note = _new_note_version(
            content='---\nfoo: bar\n---\n\n# 标题\n\n' + MARK_SHARED + "正文内容。\n"
        )
        candidate = _candidate_note_version(
            note_key="n_c1", path=_ONE_CHUNK_PATH, content=_ONE_CHUNK_CONTENT, title="单段候选"
        )
        materials = self._build(new_note, candidate)
        self.assertNotIn("foo: bar", materials.new_note_text)
        self.assertNotIn("---", materials.new_note_text)
        self.assertIn(MARK_SHARED, materials.new_note_text)

    # -- candidate_summary ---------------------------------------------------

    def test_candidate_summary_has_title_headings_and_first_200_body_chars(self) -> None:
        new_note = _new_note_version(content="# 新笔记\n\n" + MARK_SHARED + "随便内容。\n")
        candidate = _candidate_note_version(
            note_key="n_seg", path=_SEGMENTS_PATH, content=_SEGMENTS_CONTENT, title="片段候选"
        )
        materials = self._build(new_note, candidate)
        summary = materials.candidate_summary
        self.assertTrue(summary.startswith("片段候选\n"))
        # 5 headings total (H1 + four H2's); H2's indented one level (2 spaces).
        self.assertIn("  子标题一", summary)
        self.assertIn("  子标题二", summary)
        self.assertIn("  子标题三", summary)
        self.assertIn("  子标题四", summary)
        body = _SEGMENTS_CONTENT.strip()
        self.assertIn(body[:200], summary)

    def test_candidate_summary_caps_at_first_10_headings(self) -> None:
        new_note = _new_note_version(content="# 新笔记\n\n" + MARK_SHARED + "随便内容。\n")
        candidate = _candidate_note_version(
            note_key="n_many", path=_MANY_HEADINGS_PATH, content=_MANY_HEADINGS_CONTENT, title="多标题候选"
        )
        materials = self._build(new_note, candidate)
        summary = materials.candidate_summary
        # Checked against the *indented* heading-list form ("  标题NN") --
        # unambiguous, unlike the bare digits, which the body preview's
        # first 200 raw characters can also legitimately contain (that
        # preview is a separate, correct part of the spec, not capped at
        # 10 headings; see test_candidate_summary_has_title_headings_...).
        for index in range(1, 10):  # H1 title + first 9 H2's = first 10 headings overall
            self.assertIn(f"  标题{index:02d}", summary)
        self.assertNotIn("  标题10", summary)
        self.assertNotIn("  标题11", summary)
        self.assertNotIn("  标题12", summary)

    def test_candidate_summary_strips_frontmatter_from_body(self) -> None:
        new_note = _new_note_version(content="# 新笔记\n\n" + MARK_SHARED + "随便内容。\n")
        candidate = _candidate_note_version(
            note_key="n_fm", path=_FM_CANDIDATE_PATH, content=_FM_CANDIDATE_CONTENT, title="FM候选笔记"
        )
        materials = self._build(new_note, candidate)
        summary = materials.candidate_summary
        self.assertNotIn("status: draft", summary)
        self.assertNotIn("---", summary)
        self.assertTrue(summary.startswith("FM候选笔记\n"))

    # -- candidate_segments: ranking, truncation, "take 3" -------------------

    def test_candidate_segments_top3_ranked_by_cosine_and_truncated_to_600(self) -> None:
        # New note's one paragraph contains MARK_SHARED -> cosine 1.0 against
        # Segments.md's 子标题二 (also MARK_SHARED), 0.0 against the other
        # three (orthogonal basis vectors) -- hand-computed, see module
        # docstring. Stable sort keeps 子标题一/三/四 in their original
        # (chunk_ordinal) order after 子标题二, so the excluded 4th is
        # whichever sorts last among the three 0.0-score ties: 子标题四.
        new_note = _new_note_version(content="# 新笔记\n\n" + MARK_SHARED + "这是新笔记自己的段落正文。\n")
        candidate = _candidate_note_version(
            note_key="n_seg", path=_SEGMENTS_PATH, content=_SEGMENTS_CONTENT, title="片段候选"
        )
        materials = self._build(new_note, candidate)
        segments = materials.candidate_segments

        self.assertEqual(len(segments), 3)
        for segment in segments:
            self.assertEqual(segment.source, "candidate")
            self.assertLessEqual(len(segment.text), 600)

        headings_in_order = [segment.heading_path for segment in segments]
        self.assertEqual(
            headings_in_order,
            ["片段候选 > 子标题二", "片段候选 > 子标题一", "片段候选 > 子标题三"],
        )
        # 子标题四 (the lowest-ranked of the four) must not appear at all.
        self.assertNotIn("片段候选 > 子标题四", headings_in_order)

        # 子标题二 (611 chars) and 子标题一 (618 chars) both exceed 600 and
        # must be cut to exactly 600, truncated from the front of the
        # original chunk text; 子标题三 (330 chars) is short enough to be
        # kept whole.
        self.assertEqual(len(segments[0].text), 600)
        self.assertEqual(len(segments[1].text), 600)
        self.assertEqual(len(segments[2].text), 330)

    def test_candidate_segments_uses_max_cosine_across_any_new_paragraph(self) -> None:
        # Two new-note paragraphs (separate H2 sections so they stay two
        # distinct v2 chunks): the first matches none of Segments.md's
        # markers (falls back to the constant default vector, cosine 0.0
        # against every basis-vector candidate chunk); the second contains
        # MARK_SHARED. 子标题二 must still rank first via the *max* over
        # both new paragraphs, not e.g. only the first one.
        new_note = _new_note_version(
            content=(
                "# 新笔记\n\n"
                "## 段落一\n\n" + ("无关内容。" * 60) + "\n\n"
                "## 段落二\n\n" + MARK_SHARED + ("相关内容。" * 60) + "\n"
            )
        )
        candidate = _candidate_note_version(
            note_key="n_seg", path=_SEGMENTS_PATH, content=_SEGMENTS_CONTENT, title="片段候选"
        )
        materials = self._build(new_note, candidate)
        segments = materials.candidate_segments
        self.assertEqual(len(segments), 3)
        self.assertEqual(segments[0].heading_path, "片段候选 > 子标题二")

    def test_candidate_segments_fewer_than_3_when_candidate_has_fewer_chunks(self) -> None:
        new_note = _new_note_version(content="# 新笔记\n\n" + MARK_SHARED + "随便内容。\n")
        candidate = _candidate_note_version(
            note_key="n_one", path=_ONE_CHUNK_PATH, content=_ONE_CHUNK_CONTENT, title="单段候选"
        )
        materials = self._build(new_note, candidate)
        self.assertEqual(len(materials.candidate_segments), 1)
        self.assertEqual(materials.candidate_segments[0].source, "candidate")

    def test_candidate_segments_excludes_frontmatter_only_chunk(self) -> None:
        new_note = _new_note_version(content="# 新笔记\n\n" + MARK_SHARED + "随便内容。\n")
        candidate = _candidate_note_version(
            note_key="n_fm", path=_FM_CANDIDATE_PATH, content=_FM_CANDIDATE_CONTENT, title="FM候选笔记"
        )
        materials = self._build(new_note, candidate)
        for segment in materials.candidate_segments:
            self.assertNotIn("status: draft", segment.text)
            self.assertIsNotNone(segment.heading_path)


# ---------------------------------------------------------------------------
# T13: v2 (section-pair) materials -- pure function of the two notes and the
# two sections, no db / vectors needed.
# ---------------------------------------------------------------------------


def _section_ref(text: str, *, section_id: str = "section_x", heading_path: str = "H", start: int = 3, end: int = 9):
    from app.relations.contracts import SectionRef

    return SectionRef(
        section_id=section_id,
        heading_path=heading_path,
        start_line=start,
        end_line=end,
        text=text,
        char_count=len(text),
    )


_V2_NEW_CONTENT = "# 新笔记标题\n\n" + "".join(f"## 小节{index:02d}\n\n内容{index}。\n\n" for index in range(1, 26))
_V2_CANDIDATE_CONTENT = (
    "# 候选笔记\n\n## 第一部分\n\n### 细节甲\n\n甲的内容。\n\n## 第二部分\n\n乙的内容。\n"
)


class BuildMaterialsV2Tests(unittest.TestCase):
    def _build(self, *, new_text: str = "## 小节01\n\n内容1。", candidate_text: str = "## 第二部分\n\n乙的内容。",
               candidate_heading_path: str = "候选笔记 > 第二部分"):
        from app.relations.materials import build_materials_v2

        new_note = _new_note_version(content=_V2_NEW_CONTENT)
        candidate = _candidate_note_version(
            note_key="n_cand", path="候选笔记.md", content=_V2_CANDIDATE_CONTENT, title="候选笔记"
        )
        return build_materials_v2(
            new_note,
            _section_ref(new_text, section_id="section_new"),
            candidate,
            _section_ref(candidate_text, section_id="section_cand", heading_path=candidate_heading_path, start=11, end=13),
        )

    def test_new_note_text_is_the_new_section_text(self) -> None:
        materials = self._build(new_text="## 小节01\n\n内容1。")
        self.assertEqual(materials.new_note_text, "## 小节01\n\n内容1。")
        self.assertFalse(materials.new_note_truncated)

    def test_new_section_exactly_1500_chars_is_not_truncated(self) -> None:
        text = "z" * 1500
        materials = self._build(new_text=text)
        self.assertEqual(materials.new_note_text, text)
        self.assertFalse(materials.new_note_truncated)

    def test_new_section_over_1500_chars_is_cut_and_flagged(self) -> None:
        text = "a" * 1400 + "b" * 200
        materials = self._build(new_text=text)
        self.assertTrue(materials.new_note_truncated)
        self.assertEqual(materials.new_note_text, text[:1500])
        self.assertEqual(len(materials.new_note_text), 1500)

    def test_new_outline_is_title_plus_first_20_headings(self) -> None:
        materials = self._build()
        lines = materials.new_outline.split("\n")
        # Title, then H1 + 19 H2's = the first 20 headings (H2 indented 2 spaces).
        self.assertEqual(lines[0], "新笔记")
        self.assertEqual(lines[1], "新笔记标题")
        self.assertEqual(lines[2:], [f"  小节{index:02d}" for index in range(1, 20)])
        self.assertEqual(len(lines), 21)
        self.assertNotIn("  小节20", lines)

    def test_candidate_summary_is_title_plus_headings_without_body_preview(self) -> None:
        materials = self._build()
        self.assertEqual(
            materials.candidate_summary,
            "候选笔记\n候选笔记\n  第一部分\n    细节甲\n  第二部分",
        )
        self.assertNotIn("内容", materials.candidate_summary)

    def test_candidate_segments_is_exactly_the_candidate_section(self) -> None:
        materials = self._build(candidate_text="## 第二部分\n\n乙的内容。")
        self.assertEqual(len(materials.candidate_segments), 1)
        segment = materials.candidate_segments[0]
        self.assertEqual(segment.source, "candidate")
        self.assertEqual(segment.text, "## 第二部分\n\n乙的内容。")
        self.assertEqual(segment.heading_path, "候选笔记 > 第二部分")
        self.assertEqual((segment.start_line, segment.end_line), (11, 13))

    def test_candidate_section_over_1500_chars_is_cut_to_1500(self) -> None:
        text = "c" * 1600
        materials = self._build(candidate_text=text)
        self.assertEqual(materials.candidate_segments[0].text, text[:1500])
        # The new side's flag is about the new section only.
        self.assertFalse(materials.new_note_truncated)

    def test_headless_candidate_section_gets_no_heading_path(self) -> None:
        materials = self._build(candidate_text="开头的正文。", candidate_heading_path="")
        self.assertIsNone(materials.candidate_segments[0].heading_path)


if __name__ == "__main__":
    unittest.main()
