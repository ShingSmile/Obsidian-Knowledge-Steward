"""Tests for M4a: backend/app/relations/teacher_pairs.py, eval/relations/build_teacher_pairs.py,
eval/relations/teacher_labels.py, m3_ladder.py without labels, and C not seeing the new note.

Everything here is made up. The vault is a throwaway git repository with fixed commit times:

  2026-01-01  库/甲 (two near-identical sections), 库/乙, 库/丙, 模板/模 (structure folder), .插件/生 (dot folder)
  2026-01-03  回放/丁, 回放/戊旧                      (both replayed new notes: on the exclusion list)
  2026-01-05  回放/戊旧 -> 回放/戊 (renamed: listed by key only), 库/己 (five eligible sections)   <- snapshot
  2026-01-10  后来/庚                                  (the replay's first test note: after the snapshot)

Vectors come from an offline fake (hashed character trigrams); nothing touches the network.
``KS_REPLAY_DIR`` points at a temporary root, so nothing under data/private is read or written.
"""
from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import random
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
import zlib

from app.relations import teacher_pairs as tp
from app.relations.contracts import (
    CandidatePair,
    Materials,
    NoteVersion,
    PairJudgment,
    RecallInfo,
    Relation,
    RunManifest,
)
from app.relations.jsonl import read_jsonl
from app.relations.ledger import Ledger
from app.relations.live_inputs import eligible_sections
from app.relations.snapshot import CachedEmbedder, EmbedCache, EmbeddingConfig
from app.relations.timeline import build_lineage
from app.relations.verify import Verifier
from app.relations.verify_tools import VaultSnapshot
from app.retrieval.embeddings import EmbeddingBatchResult
from tests.test_relations_bplus import _guide
from tests.test_relations_hard_scoring import make_pair, write_jsonl
from tests.test_relations_m3_ladder import FakeLaunch, ladder, write_fake_run

UTC = timezone.utc
_EVAL = Path(__file__).resolve().parents[2] / "eval" / "relations"
M, S, L, N = Relation.MERGE, Relation.SUPERSEDE, Relation.LINK, Relation.NONE


def _load(name: str):  # noqa: ANN202
    spec = importlib.util.spec_from_file_location(f"{name}_under_m4a_test", _EVAL / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


CLI = _load("build_teacher_pairs")
LABELS = _load("teacher_labels")
RUN_VERIFY = _load("run_verify")

# ---------------------------------------------------------------------------
# Fake vectors, git helpers, the made-up vault
# ---------------------------------------------------------------------------

_MODEL = "fake-trigram"
_DIM = 64
_EMBED_ENV = {
    "KS_RELATION_EMBED_PROVIDER": "fake-provider",
    "KS_RELATION_EMBED_BASE_URL": "https://fake.example/v1",
    "KS_RELATION_EMBED_MODEL": _MODEL,
    "KS_RELATION_EMBED_API_KEY": "k",
}


def _vector(text: str) -> list[float]:
    vector = [0.0] * _DIM
    vector[0] = 1e-3
    for index in range(len(text) - 2):
        vector[zlib.crc32(text[index : index + 3].encode("utf-8")) % _DIM] += 1.0
    return vector


def _fake_embed_texts(texts, *, settings, provider_targets):  # noqa: ANN001 - test double
    texts = list(texts)
    return EmbeddingBatchResult(
        embeddings=[_vector(text) for text in texts],
        provider_key="relation_embed",
        provider_name="fake-provider",
        model_name=_MODEL,
        usage={"prompt_tokens": sum(len(text) for text in texts) or 1},
    )


def _git(repo: Path, *args: str, when: str | None = None) -> str:
    env = dict(os.environ)
    if when is not None:
        env.update(GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com", GIT_COMMITTER_NAME="t",
                   GIT_COMMITTER_EMAIL="t@example.com", GIT_AUTHOR_DATE=when, GIT_COMMITTER_DATE=when)
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, encoding="utf-8",
                          check=True, env=env).stdout


def _commit(repo: Path, when: str) -> str:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "c", when=when)
    return _git(repo, "rev-parse", "HEAD").strip()


def _filler(tag: str, sentences: int = 30) -> str:
    return "".join(f"{tag}的第{index}条编造的记录。" for index in range(sentences))


def _note(title: str, *tags: str) -> str:
    return f"# {title}\n\n" + "".join(f"## {tag}\n\n{_filler(tag)}\n\n" for tag in tags)


def _write(repo: Path, path: str, text: str) -> None:
    target = repo / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")


def _replay_pair(pair_id: str, *, key: str, path: str, added: datetime, split: str, snapshot: str) -> CandidatePair:
    """A made-up replay pair: only the new note's key, path, add time, the split and the snapshot matter."""

    def note(note_key: str, note_path: str) -> NoteVersion:
        return NoteVersion(note_key=note_key, path=note_path, title="编造", commit="c" * 40, first_add_time=added,
                           folder="", content="编造", char_count=2)

    return CandidatePair(
        pair_id=pair_id, dataset_version="replay-v2", split=split, snapshot_commit=snapshot,  # type: ignore[arg-type]
        new_note=note(key, path), candidate=note("n_other", "别处.md"),
        recall=RecallInfo(fused_rank=1, fused_score=1.0),
        materials=Materials(new_note_text="编造", new_note_truncated=False, candidate_summary="编造"),
    )


class VaultCase(unittest.TestCase):
    """The made-up vault, the replay pairs that name its excluded notes, and the CLI's paths."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        patches = [
            mock.patch.dict(os.environ, {"KS_REPLAY_DIR": str(self.root / "replay"), **_EMBED_ENV}),
            mock.patch("app.relations.snapshot.embed_texts", side_effect=_fake_embed_texts),
            # selection.json records the code version; pin it (another process may be editing the repository).
            mock.patch.object(CLI, "git_state", return_value=("f" * 40, True, "d" * 64)),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

        repo = self.repo = self.root / "clone"
        repo.mkdir()
        _git(repo, "init", "-q", "-b", "main")
        _write(repo, "库/甲.md", _note("甲", "苹果栽培", "苹果栽培"))  # the same section twice
        _write(repo, "库/乙.md", _note("乙", "香蕉运输", "香蕉储存"))
        _write(repo, "库/丙.md", _note("丙", "苹果栽培要点", "樱桃采摘"))
        _write(repo, "模板/模.md", _note("模", "苹果栽培模板"))
        _write(repo, ".插件/生.md", _note("生", "香蕉运输记录"))
        _commit(repo, "2026-01-01T00:00:00+00:00")
        _write(repo, "回放/丁.md", _note("丁", "苹果栽培心得", "香蕉运输心得"))
        _write(repo, "回放/戊旧.md", _note("戊", "樱桃采摘心得"))
        _commit(repo, "2026-01-03T00:00:00+00:00")
        _git(repo, "mv", "回放/戊旧.md", "回放/戊.md")
        _write(repo, "库/己.md", _note("己", "葡萄一", "葡萄二", "葡萄三", "葡萄四", "葡萄五"))
        self.snapshot = _commit(repo, "2026-01-05T00:00:00+00:00")
        _write(repo, "后来/庚.md", _note("庚", "苹果栽培新得", "香蕉运输新得"))
        _commit(repo, "2026-01-10T00:00:00+00:00")

        lineages = build_lineage(repo)
        self.key = {lineage.first_path: key for key, lineage in lineages.items()}
        self.excluded_keys = {self.key["回放/丁.md"], self.key["回放/戊旧.md"]}
        self.later_key = self.key["后来/庚.md"]
        self.exclude_pairs = self.root / "replay-pairs.jsonl"
        write_jsonl(self.exclude_pairs, [
            _replay_pair("r1", key=self.key["回放/丁.md"], path="回放/丁.md", added=datetime(2026, 1, 3, tzinfo=UTC),
                         split="dev", snapshot="a" * 40),
            # Listed under its path before the rename: only the key still matches.
            _replay_pair("r2", key=self.key["回放/戊旧.md"], path="回放/戊旧.md",
                         added=datetime(2026, 1, 3, tzinfo=UTC), split="dev", snapshot="a" * 40),
            _replay_pair("r3", key=self.later_key, path="后来/庚.md", added=datetime(2026, 1, 10, tzinfo=UTC),
                         split="test", snapshot=self.snapshot),
        ])
        self.config = self.root / "replay_config.json"
        self.config.write_text(json.dumps({"exclude_dirs": ["模板"]}, ensure_ascii=False), encoding="utf-8")
        self.cache_path = self.root / "embed_cache.sqlite3"
        self.work = self.root / "work"

    def cli(self, *extra: str, out: Path | None = None) -> tuple[int, str]:
        argv = ["--clone-dir", str(self.repo), "--config", str(self.config), "--embed-cache-path", str(self.cache_path),
                "--work-dir", str(self.work), "--exclude-pairs", str(self.exclude_pairs), *extra]
        if out is not None:
            argv += ["--out", str(out)]
        stdout = io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(io.StringIO()):
            code = CLI.main(argv)
        return code, stdout.getvalue()

    def pairs(self, out: Path) -> list[CandidatePair]:
        return [pair for pair in read_jsonl(out / "pairs.jsonl", CandidatePair) if isinstance(pair, CandidatePair)]

    def build(self, *, k_sections: int, seed: int) -> list[CandidatePair]:
        """The module directly: pairs collected in memory."""
        selection = tp.select(self.repo, self.snapshot, mode=tp.EARLY, exclude_dirs=["模板"],
                              exclusion=tp.load_exclusion(self.exclude_pairs))
        cache = EmbedCache(self.cache_path)
        self.addCleanup(cache.close)
        settings = EmbeddingConfig(provider="fake-provider", base_url="https://fake.example/v1", api_key="k", model=_MODEL)
        pairs: list[CandidatePair] = []
        tp.build_teacher_pairs(
            selection, clone=self.repo, worktree=self.work / "vault", db=self.work / "snapshot.sqlite3",
            embedder=CachedEmbedder(settings, cache, Ledger(self.root / "ledger.jsonl"), "run"), embed_cache=cache,
            embed_model=_MODEL, exclude_dirs=["模板"], k_sections=k_sections, seed=seed,
            sample_sections=CLI.sample_sections, make_pair_id=CLI.make_pair_id_v2, write=pairs.append,
        )
        return pairs


# ---------------------------------------------------------------------------
# Building the pairs
# ---------------------------------------------------------------------------


class BuildTests(VaultCase):
    def test_same_inputs_same_bytes_and_check_finds_a_changed_file(self) -> None:
        out1, out2 = self.root / "out1", self.root / "out2"
        code, stdout = self.cli(out=out1)
        self.assertEqual(code, 0, stdout)
        self.assertEqual(self.cli(out=out2)[0], 0)
        for name in ("pairs.jsonl", "pairs.sha256", "selection.json"):
            self.assertEqual((out1 / name).read_bytes(), (out2 / name).read_bytes(), name)
        self.assertTrue(self.pairs(out1))
        self.assertTrue((out1 / "pairs_report.md").is_file())
        self.assertFalse(list(out1.glob("*.partial")))
        # A second build into the same --out is refused.
        self.assertEqual(self.cli(out=out1)[0], 1)

        code, stdout = self.cli("--check", out=out1)
        self.assertEqual(code, 0, stdout)
        self.assertIn("OK", stdout)
        text = (out1 / "pairs.jsonl").read_text(encoding="utf-8")
        (out1 / "pairs.jsonl").write_text(text.replace("苹果", "梨子", 1), encoding="utf-8")
        code, stdout = self.cli("--check", out=out1)
        self.assertEqual(code, 1)
        self.assertIn("哈希", stdout)

    def test_pairs_follow_the_v2_contract_and_record_the_selection(self) -> None:
        out = self.root / "out"
        self.assertEqual(self.cli(out=out)[0], 0)
        pairs = self.pairs(out)
        selection = json.loads((out / "selection.json").read_text(encoding="utf-8"))
        self.assertEqual(selection["snapshot_commit"], self.snapshot)  # the replay's first test note's snapshot
        counts = selection["counts"]
        self.assertEqual((counts["excluded_notes"], counts["excluded_by_path"], counts["excluded_by_key_only"]), (2, 1, 1))
        self.assertEqual((counts["exclusion_list"], counts["exclusion_not_in_snapshot"]), (3, 1))
        self.assertEqual((counts["out_of_scope_excluded_dir"], counts["out_of_scope_dot_dir"]), (1, 1))
        self.assertEqual(counts["new_note_pool"], 4)  # 甲 乙 丙 己
        self.assertEqual(counts["pairs"], len(pairs))
        for pair in pairs:
            self.assertEqual((pair.dataset_version, pair.split, pair.source), ("teacher-early-v1", "dev", "replay"))
            self.assertEqual(pair.snapshot_commit, self.snapshot)
            self.assertEqual(pair.pair_id, CLI.make_pair_id_v2(
                pair.new_note.note_key, pair.new_section.section_id, pair.candidate.note_key,
                pair.candidate_section.section_id, self.snapshot))
        per_section: dict[tuple[str, str], int] = {}
        for pair in pairs:
            key = (pair.new_note.note_key, pair.new_section.section_id)
            per_section[key] = per_section.get(key, 0) + 1
        self.assertTrue(all(n <= 3 for n in per_section.values()))
        self.assertIn(3, per_section.values())  # the excluded notes are gone before recall, not after

    def test_a_note_added_after_the_snapshot_is_on_no_side(self) -> None:
        out = self.root / "out"
        self.assertEqual(self.cli(out=out)[0], 0)
        sides = {key for pair in self.pairs(out) for key in (pair.new_note.note_key, pair.candidate.note_key)}
        self.assertNotIn(self.later_key, sides)
        self.assertFalse((self.work / "vault" / "后来").exists())

    def test_excluded_notes_are_on_no_side_and_never_indexed(self) -> None:
        out = self.root / "out"
        self.assertEqual(self.cli(out=out)[0], 0)
        sides = {key for pair in self.pairs(out) for key in (pair.new_note.note_key, pair.candidate.note_key)}
        self.assertFalse(sides & self.excluded_keys)
        self.assertFalse((self.work / "vault" / "回放").exists())
        connection = sqlite3.connect(self.work / "snapshot.sqlite3")
        self.addCleanup(connection.close)
        indexed = {row[0] for row in connection.execute("SELECT path FROM note")}
        self.assertFalse({path for path in indexed if path.startswith("回放/")})
        self.assertIn(".插件/生.md", indexed)  # dot folders stay in the library, as in the v2 replay
        self.assertNotIn("模板/模.md", indexed)
        # The structure and dot folders' notes are never new notes.
        new_keys = {pair.new_note.note_key for pair in self.pairs(out)}
        self.assertFalse(new_keys & {self.key["模板/模.md"], self.key[".插件/生.md"]})

    def test_a_new_notes_own_sections_are_never_its_candidates(self) -> None:
        pairs = self.build(k_sections=tp.NO_LIMIT, seed=1)
        jia = self.key["库/甲.md"]
        self.assertIn(jia, {pair.new_note.note_key for pair in pairs})
        for pair in pairs:
            self.assertNotEqual(pair.candidate.note_key, pair.new_note.note_key)
            self.assertNotEqual(pair.candidate.path, pair.new_note.path)

    def test_k_and_the_seed_decide_which_sections(self) -> None:
        ji = self.key["库/己.md"]

        def drawn(pairs: list[CandidatePair]) -> list[str]:
            return sorted({pair.new_section.section_id for pair in pairs if pair.new_note.note_key == ji})

        selection = tp.select(self.repo, self.snapshot, mode=tp.EARLY, exclude_dirs=["模板"])
        eligible = eligible_sections(tp.parse_new_note_stable(tp.note_version(self.repo, selection, ji)).sections_v2)
        self.assertEqual(len(eligible), 5)
        for seed in (7, 8):
            expected = sorted(random.Random(f"{seed}:{ji}").sample(range(5), 2))
            self.assertEqual(drawn(self.build(k_sections=2, seed=seed)), sorted(eligible[i].section_id for i in expected))
        self.assertNotEqual(drawn(self.build(k_sections=2, seed=7)), drawn(self.build(k_sections=2, seed=8)))
        self.assertEqual(len(drawn(self.build(k_sections=tp.NO_LIMIT, seed=7))), 5)
        for pair_list in (self.build(k_sections=1, seed=3),):
            per_note: dict[str, set[str]] = {}
            for pair in pair_list:
                per_note.setdefault(pair.new_note.note_key, set()).add(pair.new_section.section_id)
            self.assertTrue(all(len(sections) == 1 for sections in per_note.values()))

    def test_a_failed_build_leaves_no_pairs_file(self) -> None:
        out = self.root / "out"
        with mock.patch.object(tp, "recall_sections", side_effect=RuntimeError("boom")):
            code, stdout = self.cli(out=out)
        self.assertEqual(code, 1)
        self.assertIn("没有写 pairs.jsonl", stdout)
        self.assertFalse((out / "pairs.jsonl").exists())
        self.assertFalse(list(out.glob("*.partial")))

    def test_scale_only_counts_sections_per_k_and_writes_nothing(self) -> None:
        code, stdout = self.cli("--scale-only")
        self.assertEqual(code, 0, stdout)
        # 甲 2 + 乙 2 + 丙 2 + 己 5 eligible sections.
        for row in ("| 2 | 8 |", "| 4 | 10 |", "| 6 | 11 |", "| 不限 | 11 |"):
            self.assertIn(row, stdout)
        self.assertFalse(self.work.exists())

    def test_holdout_keeps_every_note_added_since_the_given_time(self) -> None:
        later = _git(self.repo, "rev-parse", "HEAD").strip()
        selection = tp.select(self.repo, later, mode=tp.HOLDOUT, exclude_dirs=["模板"],
                              added_since=datetime(2026, 1, 3, tzinfo=UTC))
        self.assertEqual(
            set(selection.new_notes),
            {self.key["回放/丁.md"], self.key["回放/戊旧.md"], self.key["库/己.md"], self.later_key},
        )
        self.assertEqual(len(selection.library_paths), len(selection.tree))  # nothing excluded


# ---------------------------------------------------------------------------
# m3_ladder.py without labels
# ---------------------------------------------------------------------------


class LadderWithoutLabelsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.pairs = root / "pairs.jsonl"
        write_jsonl(self.pairs, [make_pair(pid, split="dev", note=note, section="s1", version="teacher-early-v1")
                                 for pid, note in (("p1", "N1"), ("p2", "N1"), ("p3", "N2"))])
        self.guide = root / "guide.json"
        self.guide.write_text(json.dumps(_guide(), ensure_ascii=False), encoding="utf-8")
        self.config = root / "replay_config.json"
        self.config.write_text(json.dumps({"exclude_dirs": []}), encoding="utf-8")
        self.repo = root / "vault"
        self.repo.mkdir()
        self.out = root / "batch"
        self.labels = root / "labels.jsonl"
        self.labels.write_text("", encoding="utf-8")

    def run_ladder(self, *extra: str) -> tuple[int, str, str, FakeLaunch]:
        launch = FakeLaunch()
        launch.dataset_version = "teacher-early-v1"
        argv = ["--pairs", str(self.pairs), "--guide", str(self.guide), "--repo", str(self.repo), "--split", "all",
                "--out", str(self.out), "--trial", *extra]
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = ladder.main(argv, launch=launch, is_dirty=lambda: True, sleep=lambda _s: None)
        return code, stdout.getvalue(), stderr.getvalue(), launch

    def test_judges_only_and_writes_a_summary_without_scores(self) -> None:
        code, stdout, stderr, launch = self.run_ladder(
            "--systems", "Bplus,C", "--config", str(self.config), "--first-pass-thinking", "off", "--request-format", "v3"
        )
        self.assertEqual(code, 0, stderr)
        self.assertEqual(list(launch.run_commands), ["Bplus", "C"])
        self.assertEqual(launch.run_commands["Bplus"]["--prompt-version"], "bplus_v2")
        self.assertEqual(launch.run_commands["Bplus"]["--thinking"], "off")
        self.assertEqual(launch.run_commands["C"]["--config"], str(self.config.resolve()))
        self.assertFalse([event for event in launch.events if event[0] == "script"])  # no scoring or comparison
        self.assertFalse((self.out / "scores").exists())
        summary = json.loads((self.out / "ladder_summary.json").read_text(encoding="utf-8"))
        self.assertEqual((summary["results"], summary["comparisons"], summary["link_rules"]), ({}, {}, None))
        self.assertIsNone(summary["inputs"]["labels_sha256"])
        self.assertEqual(summary["dataset_version"], "teacher-early-v1")
        self.assertEqual(set(summary["runs"]), {"Bplus", "C"})
        self.assertIn("C", summary["verify"])
        self.assertIn("没有标注：只判断，不评分", stdout)

    def test_the_teacher_set_refuses_labels_and_c_needs_the_config(self) -> None:
        code, _stdout, stderr, _launch = self.run_ladder("--systems", "Bplus,C", "--config", str(self.config),
                                                         "--labels", str(self.labels))
        self.assertEqual(code, 1)
        self.assertIn("不要给 --labels", stderr)
        code, _stdout, stderr, _launch = self.run_ladder("--systems", "Bplus,C")
        self.assertEqual(code, 1)
        self.assertIn("--config", stderr)


# ---------------------------------------------------------------------------
# teacher_labels.py
# ---------------------------------------------------------------------------


def _judgment(pid: str, relation: Relation, *, system: str, run_id: str, confidence: float | None = None,
              status: str = "ok", flags: tuple[str, ...] = (), escalated: bool | None = None) -> PairJudgment:
    return PairJudgment(run_id=run_id, system=system, pair_id=pid, new_note_key="N", relation=relation,  # type: ignore[arg-type]
                        confidence=confidence, status=status, flags=list(flags), escalated=escalated)  # type: ignore[arg-type]


def _write_run(run_dir: Path, run_id: str, judgments: list[PairJudgment], pairs_path: Path, config: dict) -> None:
    run_dir.mkdir(parents=True)
    write_jsonl(run_dir / "judgments.jsonl", judgments)
    sha = lambda path: hashlib.sha256(path.read_bytes()).hexdigest()  # noqa: E731
    manifest = RunManifest(
        run_id=run_id, argv=["fake"], started_at=datetime(2026, 12, 14, tzinfo=UTC), git_commit="f" * 40,
        git_dirty=True, inputs={str(pairs_path): sha(pairs_path)},
        outputs={str(run_dir / "judgments.jsonl"): sha(run_dir / "judgments.jsonl")}, config=config,
    )
    (run_dir / "manifest.json").write_text(manifest.model_dump_json(), encoding="utf-8")


class TeacherLabelsTests(unittest.TestCase):
    # pair: B+ (relation, confidence, status/flags) -> C
    #   s1  p1 merge 0.9 -> checked: none     p2 link 0.8 -> kept      p3 supersede 0.7 -> checked: supersede
    #   s2  p4 none 0.3 -> checking gave no result   p5 failed   p6 left out by the model
    #   s3  p7 no judgment   p8 merge 0.95 -> checked: merge   p9 none 0.9 -> kept
    #   s4  p10 merge 0.8 -> checked: link   p11 link 0.3 -> checked: link   p12 none 0.4 -> checked: merge
    # class3 = handover when the first pass or the final conclusion is merge / supersede, else the final one.
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = self.root = Path(self.tmp.name)
        self.pairs = root / "pairs.jsonl"
        write_jsonl(self.pairs, [make_pair(f"p{i}", split="dev", note="N", section=f"s{(i - 1) // 3 + 1}",
                                           version="teacher-early-v1") for i in range(1, 13)])
        b, c = "Bplus-1", "C-1"
        first = [
            _judgment("p1", M, system="Bplus", run_id=b, confidence=0.9),
            _judgment("p2", L, system="Bplus", run_id=b, confidence=0.8),
            _judgment("p3", S, system="Bplus", run_id=b, confidence=0.7),
            _judgment("p4", N, system="Bplus", run_id=b, confidence=0.3),
            _judgment("p5", N, system="Bplus", run_id=b, status="failed"),
            _judgment("p6", N, system="Bplus", run_id=b, flags=("missing_in_output",)),
            _judgment("p8", M, system="Bplus", run_id=b, confidence=0.95),
            _judgment("p9", N, system="Bplus", run_id=b, confidence=0.9),
            _judgment("p10", M, system="Bplus", run_id=b, confidence=0.8),
            _judgment("p11", L, system="Bplus", run_id=b, confidence=0.3),
            _judgment("p12", N, system="Bplus", run_id=b, confidence=0.4),
        ]
        final = [
            _judgment("p1", N, system="C", run_id=c, confidence=0.8, escalated=True),
            _judgment("p2", L, system="C", run_id=c, confidence=0.8, escalated=False),
            _judgment("p3", S, system="C", run_id=c, confidence=0.9, escalated=True),
            _judgment("p4", N, system="C", run_id=c, confidence=0.3, flags=("verify_incomplete",), escalated=True),
            _judgment("p5", N, system="C", run_id=c, status="failed", escalated=False),
            _judgment("p6", N, system="C", run_id=c, flags=("missing_in_output",), escalated=False),
            _judgment("p8", M, system="C", run_id=c, confidence=0.9, escalated=True),
            _judgment("p9", N, system="C", run_id=c, confidence=0.9, escalated=False),
            _judgment("p10", L, system="C", run_id=c, confidence=0.7, escalated=True),
            _judgment("p11", L, system="C", run_id=c, confidence=0.8, escalated=True),
            _judgment("p12", M, system="C", run_id=c, confidence=0.8, escalated=True),
        ]
        self.bplus, self.c = root / "Bplus", root / "C"
        _write_run(self.bplus, b, first, self.pairs, {"system": "Bplus"})
        _write_run(self.c, c, final, self.pairs, {"system": "C", "upstream_run_id": b})

    def run_labels(self, *argv: str) -> tuple[int, str, str]:
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = LABELS.main(["--pairs", str(self.pairs), *argv])
        return code, stdout.getvalue(), stderr.getvalue()

    def test_four_relations_map_to_three_classes_and_checked_pairs_take_the_checkers_conclusion(self) -> None:
        out = self.root / "teacher_labels.jsonl"
        code, stdout, stderr = self.run_labels("--run", str(self.c), "--first-pass-run", str(self.bplus), "--out", str(out))
        self.assertEqual(code, 0, stderr)
        rows = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines()]
        self.assertEqual([row["pair_id"] for row in rows], ["p1", "p2", "p3", "p8", "p9", "p10", "p11", "p12"])
        self.assertEqual(list(rows[0]), ["pair_id", "relation", "class3", "first_pass_relation", "first_pass_confidence",
                                         "verified", "run_id"])
        by_id = {row["pair_id"]: row for row in rows}
        # relation is the checker's conclusion; class3 stays handover because the first pass said merge.
        self.assertEqual(by_id["p1"], {"pair_id": "p1", "relation": "none", "class3": "handover",
                                       "first_pass_relation": "merge", "first_pass_confidence": 0.9, "verified": True,
                                       "run_id": "C-1"})
        self.assertEqual((by_id["p2"]["class3"], by_id["p2"]["verified"]), ("link", False))
        self.assertEqual((by_id["p3"]["relation"], by_id["p3"]["class3"]), ("supersede", "handover"))
        self.assertEqual((by_id["p8"]["relation"], by_id["p8"]["class3"]), ("merge", "handover"))
        self.assertEqual(by_id["p9"]["class3"], "none")
        # First pass merge, checking says link -> handover.
        self.assertEqual(
            {k: by_id["p10"][k] for k in ("relation", "class3", "first_pass_relation", "verified")},
            {"relation": "link", "class3": "handover", "first_pass_relation": "merge", "verified": True},
        )
        # First pass link with low confidence, checked, still link -> link.
        self.assertEqual(
            {k: by_id["p11"][k] for k in ("relation", "class3", "first_pass_relation", "verified")},
            {"relation": "link", "class3": "link", "first_pass_relation": "link", "verified": True},
        )
        # First pass none, checking says merge -> handover.
        self.assertEqual(
            {k: by_id["p12"][k] for k in ("relation", "class3", "first_pass_relation", "verified")},
            {"relation": "merge", "class3": "handover", "first_pass_relation": "none", "verified": True},
        )
        self.assertIn("没判成、不写的 4：没有判断 1、判断失败 1、模型漏判或给了不认识的关系 1、查证没交结果 1", stdout)
        self.assertIn("三类：none 1，link 2，handover 5", stdout)
        self.assertIn("进过查证的 6，其中被查证改判的 3", stdout)
        self.assertIn("初判提了合并或取代、最后结论不是合并或取代、仍记 handover 的 2 对", stdout)
        self.assertIn("新章节 4，候选全部判成的 2（其中正好 3 个候选的 2）", stdout)

    def test_class3_rule(self) -> None:
        for first in Relation:
            for final in Relation:
                expected = "handover" if {first, final} & {M, S} else final.value
                self.assertEqual(LABELS.class3(first, final), expected, (first, final))

    def test_a_bplus_run_alone_is_the_first_pass_and_nothing_is_verified(self) -> None:
        out = self.root / "bplus_labels.jsonl"
        code, _stdout, stderr = self.run_labels("--run", str(self.bplus), "--out", str(out))
        self.assertEqual(code, 0, stderr)
        rows = {row["pair_id"]: row for row in map(json.loads, out.read_text(encoding="utf-8").splitlines())}
        self.assertEqual(set(rows), {"p1", "p2", "p3", "p4", "p8", "p9", "p10", "p11", "p12"})
        self.assertFalse(any(row["verified"] for row in rows.values()))
        self.assertEqual((rows["p1"]["relation"], rows["p1"]["class3"]), ("merge", "handover"))
        self.assertEqual((rows["p12"]["relation"], rows["p12"]["class3"]), ("none", "none"))
        self.assertIn("仍记 handover 的 0 对", _stdout)

    def test_mismatched_runs_or_pairs_are_refused(self) -> None:
        out = self.root / "x.jsonl"
        code, _stdout, stderr = self.run_labels("--run", str(self.c), "--out", str(out))
        self.assertEqual(code, 1)
        self.assertIn("--first-pass-run", stderr)
        other = self.root / "OtherB"
        _write_run(other, "Bplus-2", [], self.pairs, {"system": "Bplus"})
        code, _stdout, stderr = self.run_labels("--run", str(self.c), "--first-pass-run", str(other), "--out", str(out))
        self.assertEqual(code, 1)
        self.assertIn("运行编号对不上", stderr)
        self.pairs.write_text(self.pairs.read_text(encoding="utf-8") + "\n", encoding="utf-8")
        code, _stdout, stderr = self.run_labels("--run", str(self.bplus), "--out", str(out))
        self.assertEqual(code, 1)
        self.assertIn("不是同一份文件", stderr)
        self.assertFalse(out.exists())


# ---------------------------------------------------------------------------
# C does not see the new note on the teacher's datasets
# ---------------------------------------------------------------------------


class HiddenNewNoteTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.repo = self.root / "vault"
        self.repo.mkdir()
        _git(self.repo, "init", "-q", "-b", "main")
        _write(self.repo, "新.md", "# 新\n\n共同的编造词。\n")
        _write(self.repo, "旧.md", "# 旧\n\n共同的编造词。\n")
        self.head = _commit(self.repo, "2026-01-01T00:00:00+00:00")

    def test_the_snapshot_view_leaves_hidden_paths_out_of_everything(self) -> None:
        self.assertEqual(set(VaultSnapshot(self.repo, self.head).blobs()), {"新.md", "旧.md"})
        hidden = VaultSnapshot(self.repo, self.head, hidden_paths=["新.md"])
        self.assertEqual(set(hidden.blobs()), {"旧.md"})
        self.assertEqual([hit[0] for hit in hidden.grep("共同")], ["旧.md"])
        self.assertIsNone(hidden.resolve("新.md")[0])
        verifier = Verifier("C", _guide(), repo=self.repo, hide_new_note=True)
        self.assertEqual(set(verifier._snapshot(self.head, ("新.md",)).blobs()), {"旧.md"})
        self.assertEqual(set(Verifier("C", _guide(), repo=self.repo)._snapshot(self.head).blobs()), {"新.md", "旧.md"})
        with self.assertRaises(ValueError):
            Verifier("C0", _guide(), hide_new_note=True)

    def test_run_verify_hides_the_new_note_on_the_teacher_sets_only(self) -> None:
        guide = self.root / "guide.json"
        guide.write_text(json.dumps(_guide(), ensure_ascii=False), encoding="utf-8")
        for version, expected in (("teacher-early-v1", True), ("planted-v1", None)):
            pairs = self.root / f"{version}.jsonl"
            write_jsonl(pairs, [make_pair("p1", split="dev", note="N1", section="s1", version=version)])
            bplus = self.root / f"{version}-Bplus"
            # Every B+ judgment is a confident none or link: nothing is escalated, no model is called.
            write_fake_run(bplus, "Bplus", pairs, guide=guide, predictions={"p1": L}, dataset_version=version)
            out = self.root / f"{version}-C"
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                code = RUN_VERIFY.main(["--system", "C", "--pairs", str(pairs), "--from-run", str(bplus), "--guide",
                                        str(guide), "--repo", str(self.repo), "--out", str(out)])
            self.assertEqual(code, 0, version)
            config = json.loads((out / "manifest.json").read_text(encoding="utf-8"))["config"]
            self.assertEqual(config.get("hide_new_note"), expected, version)


if __name__ == "__main__":
    unittest.main()
