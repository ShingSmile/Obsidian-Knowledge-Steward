"""Tests for T18: paired comparison of two runs
(backend/app/relations/hard_scoring.py::compare_two_runs,
eval/relations/compare_runs.py).

Self-contained, made-up fixtures (no other test module is imported). The
hand calculation is in each TestCase's docstring.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import sys
import tempfile
import unittest

from app.relations.contracts import (
    CandidatePair,
    LabelRecord,
    Materials,
    NoteVersion,
    PairJudgment,
    RecallInfo,
    Relation,
    RunManifest,
    SectionRef,
)
from app.relations.hard_scoring import (
    BOOTSTRAP_SEED,
    compare_two_runs,
    gold_labels,
    section_outcomes,
    summarize_outcomes,
)
from app.relations.scoring import score_run
from app.relations.stats import bootstrap_diff_ci

M, S, L, N = Relation.MERGE, Relation.SUPERSEDE, Relation.LINK, Relation.NONE
FAILED = "failed"  # marker in the prediction tables: a status=failed judgment
_AT = datetime(2026, 12, 5, tzinfo=timezone.utc)


def _note(key: str) -> NoteVersion:
    return NoteVersion(note_key=key, path=f"made-up/{key}.md", title=f"编造{key}", commit="c" * 40,
                       first_add_time=_AT, folder="made-up", content="编造", char_count=2)


def _section(section_id: str) -> SectionRef:
    return SectionRef(section_id=section_id, heading_path="编造", start_line=1, end_line=2, text="编造", char_count=2)


def _pairs(rows: list[tuple[str, str, str, str]], version: str) -> list[CandidatePair]:
    """rows: (pair_id, split, note_key, section_id)."""
    return [
        CandidatePair(
            pair_id=pid, dataset_version=version, split=split,  # type: ignore[arg-type]
            snapshot_commit="c" * 40, new_note=_note(note), candidate=_note(f"{pid}-cand"),
            new_section=_section(sec), candidate_section=_section(f"{pid}-cs"),
            recall=RecallInfo(fused_rank=1, fused_score=1.0),
            materials=Materials(new_note_text="编造", new_note_truncated=False, candidate_summary="编造"),
        )
        for pid, split, note, sec in rows
    ]


def _label(pair_id: str, label: Relation, accepted: list[Relation] | None = None,
           annotator: str = "program") -> LabelRecord:
    return LabelRecord(pair_id=pair_id, annotator=annotator, label=label, sure=True,  # type: ignore[arg-type]
                       guideline_version="g", tool_version="t", labeled_at=_AT, accepted=accepted)


def _judgments(pairs: list[CandidatePair], preds: dict[str, object], *, run_id: str,
               system: str) -> list[PairJudgment]:
    """One judgment per pair in ``preds``; FAILED -> status=failed (relation merge)."""
    note_of = {p.pair_id: p.new_note.note_key for p in pairs}
    return [
        PairJudgment(run_id=run_id, system=system, pair_id=pid, new_note_key=note_of[pid],  # type: ignore[arg-type]
                     relation=M if pred == FAILED else pred,  # type: ignore[arg-type]
                     status="failed" if pred == FAILED else "ok")
        for pid, pred in preds.items()
    ]


class RealSetMatchesScoringTests(unittest.TestCase):
    """On replay-v2 (gold = primary, no ``accepted``) harmful / missed per new
    section must equal scoring.py's by_new_section / l3_section_miss.

      split section pair gold(primary)  run X        run Y
      dev   A/s1    p1   merge          supersede    merge
                    p2   none           merge        none
                    p3   none           none         none
      dev   A/s2    p4   merge          none         supersede
      dev   B/s1    p5   link           link         none
      dev   C/s1    p6   supersede      supersede    merge
                    p7   merge          none         none
      dev   E/s1    p9   (only a *second* label)  merge  none
      test  D/s1    p10  none           merge        none
                    p11  link           FAILED       link
      test  F/s1    p12  supersede      (missing)    supersede

    X: harmful A/s1, D/s1; missed (gold-L3 sections A/s1, A/s2, C/s1, F/s1) A/s1, A/s2, F/s1
       all harmful 2/6, miss 3/4; dev 1/4, 2/3; test 1/2, 1/1
    Y: harmful A/s2, C/s1; missed A/s2, C/s1
       all 2/6, 2/4; dev 2/4, 2/3; test 0/2, 0/1
    """

    def setUp(self) -> None:
        self.pairs = _pairs(
            [("p1", "dev", "A", "s1"), ("p2", "dev", "A", "s1"), ("p3", "dev", "A", "s1"),
             ("p4", "dev", "A", "s2"), ("p5", "dev", "B", "s1"), ("p6", "dev", "C", "s1"),
             ("p7", "dev", "C", "s1"), ("p9", "dev", "E", "s1"), ("p10", "test", "D", "s1"),
             ("p11", "test", "D", "s1"), ("p12", "test", "F", "s1")],
            "replay-v2",
        )
        gold = {"p1": M, "p2": N, "p3": N, "p4": M, "p5": L, "p6": S, "p7": M, "p10": N, "p11": L, "p12": S}
        self.labels = [_label(pid, rel, annotator="primary") for pid, rel in gold.items()]
        self.labels.append(_label("p9", M, annotator="second"))
        self.run_x = _judgments(self.pairs, {
            "p1": S, "p2": M, "p3": N, "p4": N, "p5": L, "p6": S, "p7": N, "p9": M, "p10": M, "p11": FAILED,
        }, run_id="X", system="A2")
        self.run_y = _judgments(self.pairs, {
            "p1": M, "p2": N, "p3": N, "p4": S, "p5": N, "p6": M, "p7": N, "p9": N, "p10": N, "p11": L, "p12": S,
        }, run_id="Y", system="B")

    def _scoring(self, judgments: list[PairJudgment]) -> dict:
        return score_run(self.pairs, self.labels, judgments, [], {"models": {}})["by_split"]

    def test_section_outcomes_equal_scoring_per_split(self) -> None:
        gold = gold_labels(self.labels, "primary")
        expected = {"X": {"all": ((2, 6), (3, 4)), "dev": ((1, 4), (2, 3)), "test": ((1, 2), (1, 1))},
                    "Y": {"all": ((2, 6), (2, 4)), "dev": ((2, 4), (2, 3)), "test": ((0, 2), (0, 1))}}
        for name, judgments in (("X", self.run_x), ("Y", self.run_y)):
            by_pair = {j.pair_id: j for j in judgments}
            scoring = self._scoring(judgments)
            for split in ("all", "dev", "test"):
                subset = [p for p in self.pairs if split == "all" or p.split == split]
                mine = summarize_outcomes(section_outcomes(subset, gold, by_pair))
                theirs_h = scoring[split]["harmful_error"]["by_new_section"]
                theirs_m = scoring[split]["miss"]["l3_section_miss"]
                self.assertEqual((mine["harmful"]["k"], mine["harmful"]["n"]), (theirs_h["k"], theirs_h["n"]))
                self.assertEqual(mine["harmful"]["upper95"], theirs_h["upper95"])
                self.assertEqual((mine["miss"]["k"], mine["miss"]["n"]), (theirs_m["k"], theirs_m["n"]))
                self.assertEqual(
                    ((mine["harmful"]["k"], mine["harmful"]["n"]), (mine["miss"]["k"], mine["miss"]["n"])),
                    expected[name][split], f"{name}/{split}",
                )

    def test_compare_uses_primary_gold_and_matches_scoring_totals(self) -> None:
        result = compare_two_runs(self.pairs, self.labels, self.run_x, self.run_y, iters=200)
        self.assertEqual(result["label_source"], "primary")
        for side, judgments in (("a", self.run_x), ("b", self.run_y)):
            scoring = self._scoring(judgments)["all"]
            by_sec = scoring["harmful_error"]["by_new_section"]
            miss = scoring["miss"]["l3_section_miss"]
            self.assertEqual((result["harmful"][side]["k"], result["harmful"][side]["n"]), (by_sec["k"], by_sec["n"]))
            self.assertEqual((result["miss"][side]["k"], result["miss"][side]["n"]), (miss["k"], miss["n"]))
        # X harmful A/s1, D/s1 ; Y harmful A/s2, C/s1 -> no overlap.
        self.assertEqual(result["harmful"]["table"],
                         {"both_wrong": 0, "only_a_wrong": 2, "only_b_wrong": 2, "both_right": 2})
        # X missed A/s1, A/s2, F/s1 ; Y missed A/s2, C/s1.
        self.assertEqual(result["miss"]["table"],
                         {"both_wrong": 1, "only_a_wrong": 2, "only_b_wrong": 1, "both_right": 0})
        self.assertEqual(result["coverage"]["missing_a"], 1)  # p12
        self.assertEqual(result["coverage"]["failed_a"], 1)  # p11


def _hard_pairs() -> list[CandidatePair]:
    return _pairs(
        [("p1", "dev", "N1", "s1"), ("p2", "dev", "N1", "s1"), ("p3", "dev", "N1", "s2"),
         ("p4", "dev", "N1", "s2"), ("p5", "dev", "N2", "s1"), ("p6", "dev", "N2", "s2"),
         ("p7", "test", "N3", "s1"), ("p8", "test", "N3", "s1"), ("p9", "test", "N3", "s2"),
         ("p10", "test", "N4", "s1")],
        "planted-v1",
    )


def _hard_labels() -> list[LabelRecord]:
    return [
        _label("p1", M, [M]), _label("p3", S, [M, S]), _label("p5", N, [L, N]), _label("p6", L),
        _label("p7", M, [M, S]), _label("p8", L, [L, N]), _label("p9", S, [S]),
        _label("p10", M, annotator="primary"),  # ignored on a hard set
    ]


HARD_PREDS_A: dict[str, object] = {
    "p1": M, "p2": N, "p3": L, "p4": M, "p5": S, "p6": FAILED, "p7": S, "p9": M, "p10": S,
}
HARD_PREDS_B: dict[str, object] = {
    "p1": N, "p2": N, "p3": S, "p4": N, "p5": N, "p6": L, "p7": M, "p8": L, "p9": S,
}


class HardSetCompareTests(unittest.TestCase):
    """planted-v1, gold = program labels (accepted in brackets).

      section pair label (accepted)         run A        run B
      S1 N1/s1 p1  merge [merge]            merge        none        -> B missed
               p2  -                        none         none
      S2 N1/s2 p3  supersede [m, s]         link         supersede   -> A missed
               p4  -                        merge        none        (A: unlabeled proposal)
      S3 N2/s1 p5  none [link, none]        supersede    none        -> A harmful
      S4 N2/s2 p6  link                     FAILED       link
      S5 N3/s1 p7  merge [m, s]             supersede    merge
               p8  link [link, none]        (missing)    link
      S6 N3/s2 p9  supersede [supersede]    merge        supersede   -> A harmful + missed
      S7 N4/s1 p10 (primary label only)     supersede    (missing)   (A: unlabeled proposal)

    harmful over labeled S1-S6 (n=6): A [0,0,1,0,0,1], B [0]*6
      table both 0 / only A 2 / only B 0 / both right 4; McNemar(2,0) = 2 * 0.5^2 = 0.5
      rates 2/6 vs 0/6, diff 0.3333
    miss over should-propose S1,S2,S5,S6 (n=4): A [0,1,0,1], B [1,0,0,0]
      table both 0 / only A 2 / only B 1 / both right 1; McNemar(2,1) = 2 * (1+3)/8 = 1.0
      rates 2/4 vs 1/4, diff 0.25
    coverage: A misses p8, B misses p10; A has 1 failed (p6), B 0
    unlabeled proposals: A 2 (p4, p10), B 0
    """

    def setUp(self) -> None:
        self.pairs = _hard_pairs()
        self.a = _judgments(self.pairs, HARD_PREDS_A, run_id="B-run", system="B")
        self.b = _judgments(self.pairs, HARD_PREDS_B, run_id="Bplus-run", system="Bplus")
        self.result = compare_two_runs(self.pairs, _hard_labels(), self.a, self.b)

    def test_header_counts_and_coverage(self) -> None:
        self.assertEqual(self.result["dataset_version"], "planted-v1")
        self.assertEqual(self.result["label_source"], "program")
        self.assertEqual(self.result["new_section_count"], 7)
        self.assertEqual(self.result["labeled_new_section_count"], 6)
        self.assertEqual(self.result["should_propose_new_section_count"], 4)
        self.assertEqual(self.result["coverage"],
                         {"n_pairs": 10, "missing_a": 1, "missing_b": 1, "failed_a": 1, "failed_b": 0})
        self.assertEqual(self.result["unlabeled_l3_proposals"], {"a": 2, "b": 0})

    def test_harmful_table_mcnemar_and_bootstrap(self) -> None:
        harmful = self.result["harmful"]
        self.assertEqual(harmful["table"], {"both_wrong": 0, "only_a_wrong": 2, "only_b_wrong": 0, "both_right": 4})
        self.assertEqual(sum(harmful["table"].values()), harmful["n"])
        self.assertEqual((harmful["a"]["k"], harmful["a"]["n"], harmful["b"]["k"]), (2, 6, 0))
        self.assertEqual(harmful["mcnemar_p"], 0.5)
        self.assertEqual(harmful["rate_diff_a_minus_b"], 0.3333)
        expected_ci = bootstrap_diff_ci([0, 0, 1, 0, 0, 1], [0] * 6, iters=10000, seed=BOOTSTRAP_SEED)
        self.assertEqual(harmful["bootstrap_ci_a_minus_b"], list(expected_ci))

    def test_miss_table_only_over_should_propose_sections(self) -> None:
        miss = self.result["miss"]
        self.assertEqual(miss["n"], 4)
        self.assertEqual(miss["table"], {"both_wrong": 0, "only_a_wrong": 2, "only_b_wrong": 1, "both_right": 1})
        self.assertEqual(miss["mcnemar_p"], 1.0)
        self.assertEqual(miss["rate_diff_a_minus_b"], 0.25)
        expected_ci = bootstrap_diff_ci([0, 1, 0, 1], [1, 0, 0, 0], iters=10000, seed=BOOTSTRAP_SEED)
        self.assertEqual(miss["bootstrap_ci_a_minus_b"], list(expected_ci))
        self.assertEqual(self.result["bootstrap"], {"seed": BOOTSTRAP_SEED, "iters": 10000, "confidence": 0.95})

    def test_same_seed_same_result(self) -> None:
        again = compare_two_runs(self.pairs, _hard_labels(), self.a, self.b)
        self.assertEqual(again, self.result)

    def test_unsupported_dataset_raises(self) -> None:
        v1 = [p.model_copy(update={"dataset_version": "replay-v1", "new_section": None, "candidate_section": None})
              for p in self.pairs]
        with self.assertRaises(ValueError):
            compare_two_runs(v1, _hard_labels(), self.a, self.b)
        live = [p.model_copy(update={"dataset_version": "live-v2"}) for p in self.pairs]
        with self.assertRaises(ValueError):
            compare_two_runs(live, _hard_labels(), self.a, self.b)


def _write_jsonl(path: Path, records: list) -> None:
    path.write_text("".join(r.model_dump_json() + "\n" for r in records), encoding="utf-8")


def _write_run(run_dir: Path, run_id: str, judgments: list[PairJudgment], config: dict[str, object]) -> None:
    run_dir.mkdir(parents=True)
    manifest = RunManifest(run_id=run_id, argv=["x"], started_at=_AT, git_commit=run_id[0] * 40,
                           git_dirty=False, config=config)
    (run_dir / "manifest.json").write_text(manifest.model_dump_json(), encoding="utf-8")
    _write_jsonl(run_dir / "judgments.jsonl", judgments)


def _run_cli(argv: list[str]) -> int:
    eval_dir = str(Path(__file__).resolve().parents[2] / "eval" / "relations")
    if eval_dir not in sys.path:
        sys.path.insert(0, eval_dir)
    import compare_runs

    return compare_runs.main(argv)


class CompareRunsCliTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        pairs = _hard_pairs()
        self.pairs_path = root / "pairs.jsonl"
        self.labels_path = root / "labels.program.jsonl"
        _write_jsonl(self.pairs_path, pairs)
        _write_jsonl(self.labels_path, _hard_labels())
        self.run_a = root / "runs" / "B-run"
        self.run_b = root / "runs" / "Bplus-run"
        _write_run(self.run_a, "B-20261207-000000-aaaaaaa",
                   _judgments(pairs, HARD_PREDS_A, run_id="B-20261207-000000-aaaaaaa", system="B"),
                   {"system": "B", "dataset_version": "planted-v1"})
        _write_run(self.run_b, "Q-20261207-000000-bbbbbbb",
                   _judgments(pairs, HARD_PREDS_B, run_id="Q-20261207-000000-bbbbbbb", system="Bplus"),
                   {"system": "Bplus", "dataset_version": "planted-v1"})
        self.out = root / "out"

    def _argv(self, **overrides: str) -> list[str]:
        args = {"--pairs": str(self.pairs_path), "--labels": str(self.labels_path),
                "--run-a": str(self.run_a), "--run-b": str(self.run_b), "--out": str(self.out)}
        args.update(overrides)
        return [token for item in args.items() for token in item]

    def test_writes_compare_files_with_both_runs_in_the_header(self) -> None:
        self.assertEqual(_run_cli(self._argv()), 0)
        report = (self.out / "compare.md").read_text(encoding="utf-8")
        for text in (
            "数据集: planted-v1", "标签由程序给出，不是人工标注",
            "run_id=`B-20261207-000000-aaaaaaa`，方案=B，代码版本 git_commit=`" + "B" * 40,
            "run_id=`Q-20261207-000000-bbbbbbb`，方案=B+，代码版本 git_commit=`" + "Q" * 40,
            f"随机种子={BOOTSTRAP_SEED}", "A 缺 1 对", "B 缺 1 对", "| 新章节数 | 0 | 2 | 0 | 4 |",
        ):
            self.assertIn(text, report)
        self.assertNotIn("编造", report)
        payload = json.loads((self.out / "compare.json").read_text(encoding="utf-8"))
        self.assertEqual(payload["run_a"]["system"], "B")
        self.assertEqual(payload["run_b"]["system_display"], "B+")
        self.assertEqual(payload["result"]["miss"]["table"]["only_b_wrong"], 1)
        manifest = json.loads((self.out / "manifest.json").read_text(encoding="utf-8"))
        self.assertIn(str(self.run_a / "judgments.jsonl"), manifest["inputs"])
        self.assertIn(str(self.run_b / "judgments.jsonl"), manifest["inputs"])
        self.assertEqual(manifest["config"]["bootstrap"]["seed"], BOOTSTRAP_SEED)

    def test_run_of_another_dataset_or_missing_manifest_exits_nonzero(self) -> None:
        root = Path(self.tmp.name)
        other = root / "runs" / "other"
        _write_run(other, "A2-x", [], {"dataset_version": "replay-v2"})
        self.assertEqual(_run_cli(self._argv(**{"--run-b": str(other)})), 1)
        self.assertEqual(_run_cli(self._argv(**{"--run-b": str(root / "nowhere")})), 1)
        self.assertFalse(self.out.exists())


if __name__ == "__main__":
    unittest.main()
