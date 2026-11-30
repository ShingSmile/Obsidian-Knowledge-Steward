"""Tests for T17 stage 1: eval/relations/build_hard_set.py ``recall-table``.

``build_hard_set.py`` is a CLI script (not a package module), loaded with
importlib like ``test_relations_pairs.py`` loads ``build_pairs.py``.

One throwaway vault (made-up text only) is built once per class under a temp
``KS_REPLAY_DIR``: a few library notes from before the window, a bulk import,
a dot-directory note, a too-short note and four eligible new notes (two of
them in a hand-built pool). The frozen main set (``v2/pairs.jsonl``) is
produced by the real ``build_pairs_v2`` over that pool, so the main-set
self-check runs against genuinely frozen pairs. Embeddings come from an
offline fake vectorizer; nothing here touches the network.
"""
from __future__ import annotations

import contextlib
from datetime import datetime, timezone
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from app.relations.contracts import CandidatePair, RecallChannelHit, RecallInfo
from app.relations.jsonl import append_jsonl, read_jsonl
from app.relations.ledger import Ledger
from app.relations.manifest import sha256_file
from app.relations.snapshot import CachedEmbedder, EmbedCache, EmbeddingConfig
from app.relations.timeline import PoolEntry, build_lineage, classify_notes
from app.retrieval.embeddings import EmbeddingBatchResult

UTC = timezone.utc
_ROOT = Path(__file__).resolve().parents[2]
_CLI_PATH = _ROOT / "eval" / "relations" / "build_hard_set.py"
_POOL_CLI_PATH = _ROOT / "eval" / "relations" / "build_pool.py"


def _load(path: Path, name: str):  # noqa: ANN202
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"unable to load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# -- git helpers ------------------------------------------------------------------


def _git(repo: Path, *args: str, when: str | None = None) -> str:
    env = None
    if when is not None:
        env = dict(os.environ)
        env.update(
            GIT_AUTHOR_NAME="test",
            GIT_AUTHOR_EMAIL="test@example.com",
            GIT_COMMITTER_NAME="test",
            GIT_COMMITTER_EMAIL="test@example.com",
            GIT_AUTHOR_DATE=when,
            GIT_COMMITTER_DATE=when,
        )
    return subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, encoding="utf-8", check=True, env=env
    ).stdout


def _write(repo: Path, rel_path: str, content: str) -> None:
    target = repo / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")


def _commit(repo: Path, when: str) -> str:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "c", when=when)
    return _git(repo, "rev-parse", "HEAD").strip()


# -- fake vectorizer (offline) --------------------------------------------------------

_FAKE_MODEL = "fake-model"
_ENV = {
    "KS_RELATION_EMBED_PROVIDER": "fake-provider",
    "KS_RELATION_EMBED_BASE_URL": "https://fake.example/v1",
    "KS_RELATION_EMBED_MODEL": _FAKE_MODEL,
    "KS_RELATION_EMBED_API_KEY": "k",
}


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


# -- made-up vault ----------------------------------------------------------------------


def _filler(tag: str, sentences: int = 40) -> str:
    return "".join(f"{tag}相关的第{index}句话。" for index in range(sentences))


_COPIED_SECTION = "## 复盘\n\n" + _filler("苹果")
_OLD_DIARY_SECTION = "## 流水\n\n" + _filler("流水")

# Strings that must never show up in any output (titles, headings, bodies, paths).
_PRIVATE_STRINGS = (
    "库笔记甲",
    "库笔记乙",
    "新笔记一",
    "新笔记二",
    "新笔记三",
    "旧日记",
    "复盘",
    "第二节",
    "流水",
    "苹果相关",
    "杂记",
    "New1",
    "New2",
    "LibA",
    "20251110",
    "2026-01-06.md",
)


def _new1(extra: str = "") -> str:
    return (
        "# 新笔记一\n\n"
        "## 复盘\n\n" + _filler("复盘") + "\n\n"
        "## 第二节\n\n" + _filler("第二") + "\n\n"
        "## 第三节\n\n" + _filler("第三") + extra + "\n\n"
        "## 短节\n\n很短。\n"
    )


def _build_vault(clone: Path) -> dict[str, str]:
    clone.mkdir(parents=True)
    _git(clone, "init", "-q", "-b", "trunk")
    commits: dict[str, str] = {}
    # Library, before the window (out_of_window).
    # (The parser folds a note's H1 into its first section, so the shared sections come second.)
    _write(clone, "LibA.md", "# 库笔记甲\n\n## 计划\n\n" + _filler("苹果计划") + "\n\n" + _COPIED_SECTION + "\n")
    _write(clone, "LibB.md", "---\naliases: [乙别名]\n---\n\n# 库笔记乙\n\n## 读书\n\n" + _filler("香蕉") + "\n")
    _write(clone, "20251110.md", "# 旧日记\n\n## 开头\n\n" + _filler("开头") + "\n\n" + _OLD_DIARY_SECTION + "\n")
    commits["lib"] = _commit(clone, "2025-11-15T00:00:00+00:00")
    # Bulk import (>10 notes in one commit).
    for index in range(11):
        _write(clone, f"导入/Bulk{index:02d}.md", f"# 批量{index}\n\n" + _filler(f"批量{index}", 30) + "\n")
    commits["bulk"] = _commit(clone, "2026-01-01T00:00:00+00:00")
    # Dot-directory note.
    _write(clone, ".hidden/Dot.md", "# 隐藏\n\n## 隐藏节\n\n" + _filler("隐藏") + "\n")
    commits["dot"] = _commit(clone, "2026-01-02T00:00:00+00:00")
    # New1: added, then edited within 24h (creation version = the edit).
    _write(clone, "New1.md", _new1())
    commits["new1"] = _commit(clone, "2026-01-03T00:00:00+00:00")
    _write(clone, "New1.md", _new1(extra=_filler("补充", 5)))
    commits["new1_edit"] = _commit(clone, "2026-01-03T06:00:00+00:00")
    # New2: one section copied verbatim from LibA.
    _write(clone, "New2.md", "# 新笔记二\n\n## 杂记\n\n" + _filler("杂记") + "\n\n" + _COPIED_SECTION + "\n")
    commits["new2"] = _commit(clone, "2026-01-04T00:00:00+00:00")
    _write(clone, "New3.md", "# 新笔记三\n\n## 复盘\n\n" + _filler("复盘") + "\n")
    commits["new3"] = _commit(clone, "2026-01-05T00:00:00+00:00")
    # Dated file whose first section contains the old dated note's section.
    _write(
        clone,
        "2026-01-06.md",
        "# 日记\n\n## 起首\n\n" + _filler("起首") + "\n\n" + _OLD_DIARY_SECTION + _filler("新增", 10)
        + "\n\n## 想法\n\n" + _filler("想法") + "\n",
    )
    commits["dated"] = _commit(clone, "2026-01-06T00:00:00+00:00")
    _write(clone, "Short.md", "# 短笔记\n\n太短了。\n")
    commits["short"] = _commit(clone, "2026-01-07T00:00:00+00:00")
    return commits


def _run(module, argv: list[str]) -> tuple[int, str]:  # noqa: ANN001
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        code = module.main(argv)
    return code, buffer.getvalue()


class _VaultTestCase(unittest.TestCase):
    """Builds the vault, pool and frozen main set once; runs the CLI once into ``full/``."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.module = _load(_CLI_PATH, "relations_build_hard_set_cli")
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.temp_dir = Path(temp.name)
        cls.root = cls.temp_dir / "replay"
        for patcher in (
            mock.patch.dict(os.environ, {"KS_REPLAY_DIR": str(cls.root), **_ENV}, clear=False),
            mock.patch("app.relations.snapshot.embed_texts", side_effect=_fake_embed_texts),
        ):
            patcher.start()
            cls.addClassCleanup(patcher.stop)

        cls.root.mkdir()
        (cls.root / "replay_config.json").write_text(json.dumps({"exclude_dirs": []}), encoding="utf-8")
        cls.clone = cls.root / "shared" / "vault-clone"
        cls.commits = _build_vault(cls.clone)
        cls.head = _git(cls.clone, "rev-parse", "HEAD").strip()
        cls.lineages = build_lineage(cls.clone)
        cls.key = {lineage.first_path: key for key, lineage in cls.lineages.items()}

        def pool_entry(path: str, first: str, content: str, split: str) -> PoolEntry:
            return PoolEntry(
                note_key=cls.key[path],
                first_add_commit=cls.commits[first],
                first_add_time=cls.lineages[cls.key[path]].first_add_time,
                content_commit=cls.commits[content],
                path=path,
                snapshot_commit=_git(cls.clone, "rev-parse", f"{cls.commits[first]}^1").strip(),
                split=split,  # type: ignore[arg-type]
            )

        cls.pool = [
            pool_entry("New1.md", "new1", "new1_edit", "dev"),
            pool_entry("New3.md", "new3", "new3", "test"),
        ]
        v2 = cls.root / "v2"
        append_jsonl(v2 / "pool.jsonl", cls.pool)

        # Frozen main set: the real build_pairs_v2 over the pool.
        shared = cls.root / "shared"
        cache = EmbedCache(shared / "embed_cache.sqlite3")
        try:
            config = EmbeddingConfig(
                provider="fake-provider", base_url="https://fake.example/v1", api_key="k", model=_FAKE_MODEL
            )
            embedder = CachedEmbedder(config, cache, Ledger(cls.temp_dir / "main-ledger.jsonl"), "main")
            result = cls.module._bp.build_pairs_v2(
                cls.pool,
                clone=cls.clone,
                db=shared / "snapshot.sqlite3",
                embedder=embedder,
                embed_cache=cache,
                embed_model=_FAKE_MODEL,
                exclude_dirs=[],
            )
        finally:
            cache.close()
            cls.module._bp.checkout(cls.clone, cls.head)
        append_jsonl(v2 / "pairs.jsonl", result.pairs)
        (v2 / "pairs.sha256").write_text(f"{sha256_file(v2 / 'pairs.jsonl')}  pairs.jsonl\n", encoding="utf-8")
        cls.main_pairs = result.pairs

        cls.full_out = cls.temp_dir / "full"
        cls.full_code, cls.full_stdout = _run(cls.module, ["recall-table", "--out", str(cls.full_out)])
        table = cls.full_out / "recall_table.jsonl"
        cls.full_bytes = table.read_bytes() if table.exists() else b""
        cls.rows = [json.loads(line) for line in cls.full_bytes.decode("utf-8").splitlines()]

    def _preserve(self, path: Path) -> None:
        original = path.read_bytes()
        self.addCleanup(path.write_bytes, original)


class EligibleScopeTests(_VaultTestCase):
    def test_eligible_notes_are_exactly_classify_notes_eligible(self) -> None:
        classified = classify_notes(
            self.lineages,
            self.clone,
            window=self.module.WINDOW,
            exclude_dirs=[],
            min_chars=self.module.MIN_NOTE_CHARS,
        )
        reasons = {item.lineage.first_path: item.reason for item in classified}
        got = self.module.eligible_new_notes(self.lineages, self.clone, exclude_dirs=[])
        self.assertEqual(
            [item.lineage.first_path for item in got], ["New1.md", "New2.md", "New3.md", "2026-01-06.md"]
        )
        self.assertEqual(
            {item.lineage.note_key for item in got},
            {item.lineage.note_key for item in classified if item.reason == "eligible"},
        )
        self.assertEqual(reasons["导入/Bulk00.md"], "bulk_import")
        self.assertEqual(reasons[".hidden/Dot.md"], "dot_dir")
        self.assertEqual(reasons["LibA.md"], "out_of_window")
        self.assertEqual(reasons["Short.md"], "too_short")

    def test_window_and_min_chars_come_from_build_pool(self) -> None:
        build_pool = _load(_POOL_CLI_PATH, "relations_build_pool_for_test")
        self.assertEqual(self.module.WINDOW, (build_pool.DEFAULT_WINDOW_START, build_pool.DEFAULT_WINDOW_END))
        self.assertEqual(self.module.MIN_NOTE_CHARS, build_pool.DEFAULT_MIN_CHARS)
        self.assertEqual(
            (self.module.K_RECALL, self.module.K_EVAL, self.module.MAX_PER_OLD_NOTE),
            (10, 3, 2),
        )
        self.assertEqual((self.module.MIN_CANDIDATE_BODY_CHARS, self.module.MIN_NEW_SECTION_BODY_CHARS), (10, 150))

    def test_table_only_has_eligible_new_notes(self) -> None:
        self.assertEqual(self.full_code, 0, self.full_stdout)
        new_keys = {row["new_note_key"] for row in self.rows}
        eligible = {self.key[path] for path in ("New1.md", "New2.md", "New3.md", "2026-01-06.md")}
        self.assertEqual(new_keys, eligible)
        for excluded in ("导入/Bulk00.md", ".hidden/Dot.md", "LibA.md", "Short.md"):
            self.assertNotIn(self.key[excluded], new_keys)


class PoolConsistencyTests(_VaultTestCase):
    def _entries(self):  # noqa: ANN202
        eligible = self.module.eligible_new_notes(self.lineages, self.clone, exclude_dirs=[])
        return self.module.new_note_entries(eligible, self.clone, cut_time=self.module.split_cut_time(self.pool))

    def test_pool_notes_commits_and_split_match_pool_entries(self) -> None:
        entries = {entry.note_key: entry for entry in self._entries()}
        for pool_entry in self.pool:
            self.assertEqual(entries[pool_entry.note_key], pool_entry)
        self.assertEqual(self.module.check_against_pool(list(entries.values()), self.pool), [])
        new1 = entries[self.key["New1.md"]]
        self.assertEqual(new1.content_commit, self.commits["new1_edit"])  # creation version, not the first add
        self.assertEqual(new1.snapshot_commit, self.commits["dot"])  # first parent of the first add
        # Pool cut = earliest test time (New3): New2 is before it, the dated note after.
        self.assertEqual(entries[self.key["New2.md"]].split, "dev")
        self.assertEqual(entries[self.key["2026-01-06.md"]].split, "test")

    def test_mismatch_is_reported_per_field_without_values(self) -> None:
        entries = self._entries()
        bad_commit = self.pool[0].model_copy(update={"snapshot_commit": "0" * 40})
        bad_split = self.pool[1].model_copy(update={"split": "dev"})
        problems = self.module.check_against_pool(entries, [bad_commit, bad_split])
        self.assertEqual(len(problems), 2)
        self.assertIn(self.pool[0].note_key, problems[0])
        self.assertIn("snapshot_commit", problems[0])
        self.assertIn("split", problems[1])
        missing = self.pool[0].model_copy(update={"note_key": "n_000000000000"})
        self.assertEqual(len(self.module.check_against_pool(entries, [missing])), 1)
        self.assertFalse(any("New1" in problem for problem in problems))

    def test_cli_stops_before_touching_the_clone_when_pool_disagrees(self) -> None:
        pool_path = self.root / "v2" / "pool.jsonl"
        self._preserve(pool_path)
        pool_path.unlink()
        append_jsonl(pool_path, [self.pool[0].model_copy(update={"path": "Elsewhere.md"}), self.pool[1]])
        out = self.temp_dir / "bad-pool"
        code, stdout = _run(self.module, ["recall-table", "--out", str(out)])
        self.assertEqual(code, 1)
        self.assertIn("STOP", stdout)
        self.assertIn("path", stdout)
        self.assertNotIn("Elsewhere", stdout)
        self.assertFalse(out.exists())


class TableTests(_VaultTestCase):
    def test_rows_have_exactly_the_card_fields(self) -> None:
        self.assertEqual(self.full_code, 0, self.full_stdout)
        self.assertTrue(self.rows)
        for row in self.rows:
            self.assertEqual(tuple(row), self.module.ROW_FIELDS)

    def test_in_main_set_in_pool_and_split_flags(self) -> None:
        main_sections = {(pair.new_note.note_key, pair.new_section.section_id) for pair in self.main_pairs}
        for row in self.rows:
            self.assertEqual(row["in_main_set"], (row["new_note_key"], row["new_section_id"]) in main_sections)
        flagged = {(row["new_note_key"], row["new_section_id"]) for row in self.rows if row["in_main_set"]}
        self.assertEqual(flagged, main_sections)
        new1_sections = {row["new_section_id"] for row in self.rows if row["new_note_key"] == self.key["New1.md"]}
        self.assertEqual(len(new1_sections), 3)  # all three eligible sections, main set drew only two
        self.assertEqual(sum(1 for note, _s in main_sections if note == self.key["New1.md"]), 2)
        in_pool = {self.key["New1.md"], self.key["New3.md"]}
        split = {
            self.key["New1.md"]: "dev",
            self.key["New2.md"]: "dev",
            self.key["New3.md"]: "test",
            self.key["2026-01-06.md"]: "test",
        }
        for row in self.rows:
            self.assertEqual(row["in_pool"], row["new_note_key"] in in_pool)
            self.assertEqual(row["split"], split[row["new_note_key"]])

    def test_main_set_top3_equals_frozen_pairs(self) -> None:
        expected: dict[tuple[str, str], list[tuple[str, str, int]]] = {}
        for pair in self.main_pairs:
            expected.setdefault((pair.new_note.note_key, pair.new_section.section_id), []).append(
                (pair.candidate.note_key, pair.candidate_section.section_id, pair.recall.fused_rank)
            )
        got: dict[tuple[str, str], list[tuple[str, str, int]]] = {}
        for row in self.rows:
            if row["in_main_set"]:
                got.setdefault((row["new_note_key"], row["new_section_id"]), []).append(
                    (row["cand_note_key"], row["cand_section_id"], row["fused_rank"])
                )
        self.assertEqual(got, expected)
        report = (self.full_out / "recall_table_report.md").read_text(encoding="utf-8")
        self.assertIn(f"一致 {len(expected)}、不一致 0", report)

    def test_rows_are_in_note_time_then_section_then_rank_order(self) -> None:
        order = list(dict.fromkeys(row["new_note_key"] for row in self.rows))
        self.assertEqual(order, [self.key[p] for p in ("New1.md", "New2.md", "New3.md", "2026-01-06.md")])
        for key in {(row["new_note_key"], row["new_section_id"]) for row in self.rows}:
            ranks = [row["fused_rank"] for row in self.rows if (row["new_note_key"], row["new_section_id"]) == key]
            self.assertEqual(ranks, list(range(1, len(ranks) + 1)))
            self.assertLessEqual(len(ranks), 3)

    def test_copied_and_contained_sections_are_flagged(self) -> None:
        copied = [
            row
            for row in self.rows
            if row["new_note_key"] == self.key["New2.md"] and row["cand_note_key"] == self.key["LibA.md"]
            and row["identical_text"]
        ]
        self.assertEqual(len(copied), 1)
        self.assertTrue(copied[0]["one_contains_other"])
        self.assertTrue(copied[0]["same_leaf_heading"])
        self.assertGreater(copied[0]["max_cosine"], 0.999)
        self.assertEqual(copied[0]["fused_rank"], 1)
        contained = [
            row
            for row in self.rows
            if row["new_note_key"] == self.key["2026-01-06.md"] and row["cand_note_key"] == self.key["20251110.md"]
        ]
        self.assertTrue(contained)
        self.assertTrue(contained[0]["one_contains_other"])
        self.assertFalse(contained[0]["identical_text"])
        self.assertTrue(contained[0]["new_dated_filename"] and contained[0]["cand_dated_filename"])
        self.assertAlmostEqual(contained[0]["days_apart"], 52.0)  # 2025-11-15 -> 2026-01-06

    def test_outputs_carry_no_titles_paths_or_text(self) -> None:
        table_text = self.full_bytes.decode("utf-8")
        self.assertTrue(table_text.isascii())
        report = (self.full_out / "recall_table_report.md").read_text(encoding="utf-8")
        for text in (table_text, report, self.full_stdout):
            for private in _PRIVATE_STRINGS:
                self.assertNotIn(private, text)
        for row in self.rows:
            for field, value in row.items():
                self.assertIsInstance(value, (str, int, float, bool, type(None)), field)
                if isinstance(value, str):
                    self.assertTrue(
                        field in {"new_note_key", "split", "new_section_id", "cand_note_key", "cand_section_id",
                                  "title_match_type", "snapshot_commit"},
                        field,
                    )

    def test_hash_file_and_manifest(self) -> None:
        digest = sha256_file(self.full_out / "recall_table.jsonl")
        self.assertEqual(
            (self.full_out / "recall_table.sha256").read_text(encoding="utf-8"), f"{digest}  recall_table.jsonl\n"
        )
        manifests = [
            json.loads(path.read_text(encoding="utf-8"))
            for path in (self.root / "v2" / "runs").glob("hard-*/manifest.json")
        ]
        ours = [m for m in manifests if m["config"]["out_dir"] == str(self.full_out)]
        self.assertTrue(ours)
        self.assertEqual(
            {Path(path).name for path in ours[0]["outputs"]},
            {"recall_table.jsonl", "recall_table.sha256", "recall_table_report.md"},
        )
        self.assertIn("official", ours[0])


class SignalHelperTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.module = _load(_CLI_PATH, "relations_build_hard_set_cli_helpers")

    def test_identical_text_ignores_all_whitespace_only(self) -> None:
        self.assertTrue(self.module.identical_text("## 标题\n\n甲 乙\t丙", "##标题\n甲乙丙\n"))
        self.assertTrue(self.module.identical_text("甲乙", "甲　乙"))  # full-width space is whitespace
        self.assertFalse(self.module.identical_text("甲乙丙", "甲乙丁"))

    def test_one_contains_other_needs_50_chars_in_the_shorter_text(self) -> None:
        short = "字" * 49
        self.assertFalse(self.module.one_contains_other(short, short + "多出来的"))
        base = "字" * 50
        self.assertTrue(self.module.one_contains_other(base, "前缀" + base + "后缀"))
        self.assertTrue(self.module.one_contains_other("前缀\n" + base + " 后缀", "字" * 25 + "\n" + "字" * 25))
        self.assertTrue(self.module.one_contains_other(base, base))  # identical counts as containing
        self.assertFalse(self.module.one_contains_other(base + "甲", base + "乙"))

    def test_same_leaf_heading(self) -> None:
        self.assertTrue(self.module.same_leaf_heading("总结 > 复盘 Review", "别的 > 复盘review"))
        self.assertTrue(self.module.same_leaf_heading("复盘", "上级 > 复盘！"))
        self.assertFalse(self.module.same_leaf_heading("复盘 > 计划", "计划 > 复盘"))
        self.assertFalse(self.module.same_leaf_heading("", ""))
        self.assertFalse(self.module.same_leaf_heading("！！", "？？"))  # both normalize to empty

    def test_heading_empty_and_days_apart(self) -> None:
        self.assertTrue(self.module.heading_empty(""))
        self.assertTrue(self.module.heading_empty(None))
        self.assertFalse(self.module.heading_empty("标题"))
        self.assertEqual(
            self.module.days_apart(datetime(2026, 1, 3, 12, tzinfo=UTC), datetime(2026, 1, 1, tzinfo=UTC)), 2.5
        )

    def test_channel_fields_and_max_cosine(self) -> None:
        recall = RecallInfo(
            fused_rank=1,
            fused_score=0.03,
            channels=[
                RecallChannelHit(channel="title", rank=2, score=1.0, detail={"match_type": "equal", "max_cosine": 0.7}),
                RecallChannelHit(channel="vector", rank=1, score=0.9, detail={"max_cosine": 0.9}),
            ],
        )
        fields = self.module.channel_fields(recall)
        self.assertEqual(
            fields,
            {
                "title_rank": 2,
                "title_score": 1.0,
                "title_match_type": "equal",
                "bm25_rank": None,
                "bm25_score": None,
                "vector_rank": 1,
                "vector_score": 0.9,
                "link_rank": None,
                "link_score": None,
            },
        )
        self.assertEqual(self.module.recall_max_cosine(recall), 0.9)
        self.assertIsNone(self.module.recall_max_cosine(RecallInfo(fused_rank=1, fused_score=0.0)))


class RunTests(_VaultTestCase):
    def test_two_full_runs_are_byte_identical(self) -> None:
        out = self.temp_dir / "again"
        code, stdout = _run(self.module, ["recall-table", "--out", str(out)])
        self.assertEqual(code, 0, stdout)
        self.assertEqual((out / "recall_table.jsonl").read_bytes(), self.full_bytes)
        self.assertEqual(
            (out / "recall_table.sha256").read_bytes(), (self.full_out / "recall_table.sha256").read_bytes()
        )

    def test_interrupted_run_resumes_to_the_same_bytes(self) -> None:
        out = self.temp_dir / "resumed"
        real = self.module.recall_sections
        calls = {"n": 0}

        def interrupt_at_new3(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
            calls["n"] += 1
            if calls["n"] == 6:  # New1 has 3 eligible sections, New2 has 2 -> 6th call is New3's
                raise RuntimeError("simulated interruption")
            return real(*args, **kwargs)

        with mock.patch.object(self.module, "recall_sections", side_effect=interrupt_at_new3):
            with self.assertRaises(RuntimeError), contextlib.redirect_stdout(io.StringIO()):
                self.module.main(["recall-table", "--out", str(out)])
        self.assertEqual(_git(self.clone, "rev-parse", "HEAD").strip(), self.head)  # clone restored
        parts = sorted(path.name for path in (out / "parts").glob("*.json"))
        self.assertEqual(parts, sorted(f"{self.key[p]}.json" for p in ("New1.md", "New2.md")))
        self.assertFalse((out / "recall_table.jsonl").exists())

        code, stdout = _run(self.module, ["recall-table", "--out", str(out)])
        self.assertEqual(code, 1)  # parts exist: refused without --resume
        self.assertIn("--resume", stdout)

        with mock.patch.object(self.module, "recall_sections", wraps=real) as spy:
            code, stdout = _run(self.module, ["recall-table", "--out", str(out), "--resume"])
        self.assertEqual(code, 0, stdout)
        self.assertEqual(spy.call_count, 4)  # only New3 (1 section) and the dated note (3) were recalled
        for call in spy.call_args_list:
            self.assertEqual(
                (call.kwargs["k"], call.kwargs["max_per_note"], call.kwargs["min_candidate_body_chars"]), (10, 2, 10)
            )
            self.assertIsNotNone(call.kwargs["embedder"])
        self.assertEqual(stdout.count("已完成，跳过"), 2)
        self.assertEqual((out / "recall_table.jsonl").read_bytes(), self.full_bytes)

    def test_limit_takes_the_first_notes_in_time_order(self) -> None:
        out = self.temp_dir / "limited"
        code, stdout = _run(self.module, ["recall-table", "--limit", "2", "--out", str(out)])
        self.assertEqual(code, 0, stdout)
        rows = [json.loads(line) for line in (out / "recall_table.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual({row["new_note_key"] for row in rows}, {self.key["New1.md"], self.key["New2.md"]})
        self.assertEqual(rows, self.rows[: len(rows)])
        report = (out / "recall_table_report.md").read_text(encoding="utf-8")
        self.assertIn("本次处理: 2 篇（--limit 2）", report)
        self.assertIn("本次处理到的 2 个", report)  # only New1's two main-set sections are covered

    def test_main_set_mismatch_exits_nonzero_without_a_table(self) -> None:
        v2 = self.root / "v2"
        self._preserve(v2 / "pairs.jsonl")
        self._preserve(v2 / "pairs.sha256")
        pairs = [pair for pair in read_jsonl(v2 / "pairs.jsonl", CandidatePair)]
        first = pairs[0]
        pairs[0] = first.model_copy(
            update={"candidate_section": first.candidate_section.model_copy(update={"section_id": "s_not_recalled"})}
        )
        (v2 / "pairs.jsonl").unlink()
        append_jsonl(v2 / "pairs.jsonl", pairs)

        out = self.temp_dir / "mismatch"
        code, stdout = _run(self.module, ["recall-table", "--out", str(out)])
        self.assertEqual(code, 1)  # stale sha256 -> refuses to use the main set at all
        self.assertIn("pairs.sha256", stdout)

        (v2 / "pairs.sha256").write_text(f"{sha256_file(v2 / 'pairs.jsonl')}  pairs.jsonl\n", encoding="utf-8")
        code, stdout = _run(self.module, ["recall-table", "--out", str(out)])
        self.assertEqual(code, 1)
        self.assertIn("STOP", stdout)
        self.assertIn(f"不一致: {first.new_note.note_key} {first.new_section.section_id}", stdout)
        self.assertFalse((out / "recall_table.jsonl").exists())
        report = (out / "recall_table_report.md").read_text(encoding="utf-8")
        self.assertIn("不通过", report)
        self.assertIn("不一致 1", report)

    def test_select_stage_is_not_implemented(self) -> None:
        code, stdout = _run(self.module, ["select"])
        self.assertEqual(code, 2)
        self.assertIn("尚未实现", stdout)


if __name__ == "__main__":
    unittest.main()
