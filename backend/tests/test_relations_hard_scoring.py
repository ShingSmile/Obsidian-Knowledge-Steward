"""Tests for T18: hard-set scoring (backend/app/relations/hard_scoring.py,
eval/relations/score_hard.py).

Every fixture is made up in this file. The hand calculation for the main
fixture is in ``HardFixture``'s docstring; each test checks part of it.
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
    UsageRecord,
)
from app.relations.hard_scoring import (
    PROGRAM_LABEL_NOTE,
    UNIT_NOTE,
    render_hard_report_markdown,
    score_hard_run,
)
from app.relations.stats import clopper_pearson_upper

M, S, L, N = Relation.MERGE, Relation.SUPERSEDE, Relation.LINK, Relation.NONE

# cost = input + 2 * output (prices are per million tokens).
PRICES: dict[str, object] = {
    "version": "test",
    "currency": "CNY",
    "models": {"m1": {"input_per_mtok": 1_000_000, "cached_input_per_mtok": 500_000, "output_per_mtok": 2_000_000}},
}
RUN_ID = "B-20261207-000000-fixture"


def _at(day: int) -> datetime:
    return datetime(2026, 12, day, tzinfo=timezone.utc)


def _note(key: str) -> NoteVersion:
    return NoteVersion(
        note_key=key, path=f"made-up/{key}.md", title=f"编造笔记{key}", commit="c" * 40,
        first_add_time=_at(1), folder="made-up", content="编造正文", char_count=4,
    )


def _section(section_id: str) -> SectionRef:
    return SectionRef(section_id=section_id, heading_path="编造 > 小节", start_line=1, end_line=3,
                      text="编造章节", char_count=4)


def make_pair(pair_id: str, *, split: str, note: str, section: str,
              version: str = "planted-v1") -> CandidatePair:
    return CandidatePair(
        pair_id=pair_id, dataset_version=version, source="replay" if version == "replay-v2" else "planted",
        split=split,  # type: ignore[arg-type]
        snapshot_commit="c" * 40, new_note=_note(note), candidate=_note(f"{pair_id}-cand"),
        new_section=_section(section), candidate_section=_section(f"{pair_id}-cs"),
        recall=RecallInfo(fused_rank=1, fused_score=1.0),
        materials=Materials(new_note_text="编造", new_note_truncated=False, candidate_summary="编造",
                            new_outline="编造目录"),
    )


def make_label(pair_id: str, label: Relation, accepted: list[Relation] | None = None, *,
               category: str | None = None, annotator: str = "program", day: int = 5) -> LabelRecord:
    return LabelRecord(
        pair_id=pair_id, annotator=annotator, label=label, sure=True,  # type: ignore[arg-type]
        guideline_version="g", tool_version="t", labeled_at=_at(day), accepted=accepted, category=category,
    )


def make_judgment(pair_id: str, note: str, relation: Relation, *, status: str = "ok",
                  run_id: str = RUN_ID, system: str = "B") -> PairJudgment:
    return PairJudgment(run_id=run_id, system=system, pair_id=pair_id, new_note_key=note,  # type: ignore[arg-type]
                        relation=relation, status=status)  # type: ignore[arg-type]


def make_usage(note: str | None, input_tokens: int, output_tokens: int, *, status: str = "ok",
               run_id: str = RUN_ID) -> UsageRecord:
    return UsageRecord(
        call_id=f"call-{note}-{input_tokens}", run_id=run_id, system="B", kind="chat", new_note_key=note,
        provider="test", model="m1", prompt_version="b_v2", input_tokens=input_tokens,
        output_tokens=output_tokens, status=status, started_at=_at(6),  # type: ignore[arg-type]
    )


def make_manifest(run_id: str, *, dirty: bool = False, config: dict[str, object] | None = None) -> RunManifest:
    return RunManifest(run_id=run_id, argv=["x"], started_at=_at(6), git_commit="f" * 40, git_dirty=dirty,
                       config=config or {})


class HardFixture:
    """planted-v1, 10 pairs, 7 new sections (S = note/section). "acc" is the
    program label's ``accepted`` (``[label]`` when not written).

      split  section   pair  program label (acc)        category    prediction
      dev    S1 N1/s1  p1    merge  [merge]              dup         merge      -> hit
                       p2    (none)                                  none
      dev    S2 N1/s2  p3    supersede [merge,supersede] dup         link       -> missed
                       p4    (none)                                  merge      -> unlabeled proposal
      dev    S3 N2/s1  p5    none  [link,none]           unrelated   supersede  -> harmful
                             (older label: supersede [merge,supersede] -- superseded, ignored)
      dev    S4 N2/s2  p6    link  (acc unset = [link])  unrelated   merge but status=failed -> none
      test   S5 N3/s1  p7    merge [merge,supersede]     dup         supersede  -> hit
                       p8    link  [link,none]           dup         no judgment -> none
      test   S6 N3/s2  p9    supersede [supersede]       dup         merge      -> harmful AND missed
      test   S7 N4/s1  p10   (only a *primary* label: ignored)       supersede  -> unlabeled proposal

    all : sections 7, labeled S1-S6 = 6; harmful S3,S6 -> 2/6, upper95 = CP(2,6) = 0.7287
          should-propose S1,S2,S5,S6 = 4; missed S2,S6 -> 2/4; unlabeled proposals p4,p10 = 2
          pairs 10, labeled 7, unlabeled 3; failed (labeled) 1 (p6); missing (labeled) 1 (p8)
    dev : sections 4, labeled 4; harmful S3 -> 1/4 (CP 0.7514); should S1,S2; missed S2 -> 1/2;
          unlabeled proposals 1 (p4); pairs 6, labeled 4; failed 1, missing 0
    test: sections 3, labeled 2 (S5,S6); harmful S6 -> 1/2 (CP 0.9747); should S5,S6; missed S6 -> 1/2;
          unlabeled proposals 1 (p10); pairs 4, labeled 3; failed 0, missing 1
    dup      : pairs p1,p2,p3,p4,p7,p8,p9 (labeled dup pairs + unlabeled pairs of their sections)
               sections S1,S2,S5,S6, labeled 4; harmful S6 -> 1/4; should 4; missed S2,S6 -> 2/4;
               unlabeled proposals 1 (p4)
    unrelated: pairs p5,p6; sections S3,S4; harmful S3 -> 1/2; should 0 -> miss 0/0; unlabeled 0

    Ledger (run B-...-fixture, cost = in + 2*out): N1 100/40 (tokens 140, cost 180),
    N2 50/20 (70, 90), N3 40/10 (50, 60), N4 failed 20/0 (20, 20); one row of another run
    (excluded). Judged new sections = 7 (p8 has no judgment, but S5 still has p7).
    tokens 280 / 7 = 40.0 per section; cost 350 / 7 = 50.0 per section; failed chat calls 1/4.
    """

    @staticmethod
    def pairs() -> list[CandidatePair]:
        rows = [
            ("p1", "dev", "N1", "s1"), ("p2", "dev", "N1", "s1"), ("p3", "dev", "N1", "s2"),
            ("p4", "dev", "N1", "s2"), ("p5", "dev", "N2", "s1"), ("p6", "dev", "N2", "s2"),
            ("p7", "test", "N3", "s1"), ("p8", "test", "N3", "s1"), ("p9", "test", "N3", "s2"),
            ("p10", "test", "N4", "s1"),
        ]
        return [make_pair(pid, split=split, note=note, section=sec) for pid, split, note, sec in rows]

    @staticmethod
    def labels() -> list[LabelRecord]:
        return [
            make_label("p1", M, [M], category="dup"),
            make_label("p3", S, [M, S], category="dup"),
            make_label("p5", S, [M, S], category="unrelated", day=3),  # older, loses
            make_label("p5", N, [L, N], category="unrelated", day=5),
            make_label("p6", L, None, category="unrelated"),
            make_label("p7", M, [M, S], category="dup"),
            make_label("p8", L, [L, N], category="dup"),
            make_label("p9", S, [S], category="dup"),
            make_label("p10", M, None, annotator="primary"),  # not a program label: ignored
        ]

    @staticmethod
    def judgments() -> list[PairJudgment]:
        return [
            make_judgment("p1", "N1", M), make_judgment("p2", "N1", N), make_judgment("p3", "N1", L),
            make_judgment("p4", "N1", M), make_judgment("p5", "N2", S),
            make_judgment("p6", "N2", M, status="failed"), make_judgment("p7", "N3", S),
            make_judgment("p9", "N3", M), make_judgment("p10", "N4", S),
        ]

    @staticmethod
    def ledger() -> list[UsageRecord]:
        return [
            make_usage("N1", 100, 40), make_usage("N2", 50, 20), make_usage("N3", 40, 10),
            make_usage("N4", 20, 0, status="failed"), make_usage("N1", 999, 999, run_id="other-run"),
        ]


def _kn(ratio: dict) -> tuple[int, int]:
    return ratio["k"], ratio["n"]


class ScoreHardRunTests(unittest.TestCase):
    def setUp(self) -> None:
        self.metrics = score_hard_run(
            HardFixture.pairs(), HardFixture.labels(), HardFixture.judgments(), HardFixture.ledger(), PRICES
        )

    def test_header_fields(self) -> None:
        self.assertEqual(self.metrics["dataset_version"], "planted-v1")
        self.assertEqual(self.metrics["label_source"], "program")
        self.assertEqual(list(self.metrics["by_split"]), ["all", "dev", "test"])

    def test_harmful_k_n_and_upper_bound_per_split(self) -> None:
        for split, k, n in (("all", 2, 6), ("dev", 1, 4), ("test", 1, 2)):
            harmful = self.metrics["by_split"][split]["harmful"]
            self.assertEqual(_kn(harmful), (k, n), split)
            self.assertEqual(harmful["upper95"], clopper_pearson_upper(k, n))
        self.assertAlmostEqual(self.metrics["by_split"]["all"]["harmful"]["upper95"], 0.7287, places=4)
        self.assertEqual(self.metrics["by_split"]["all"]["harmful"]["rate"], 0.3333)

    def test_miss_k_n_per_split(self) -> None:
        for split, k, n in (("all", 2, 4), ("dev", 1, 2), ("test", 1, 2)):
            subset = self.metrics["by_split"][split]
            self.assertEqual(_kn(subset["miss"]), (k, n), split)
            self.assertEqual(subset["should_propose_new_section_count"], n)

    def test_unlabeled_proposals_are_only_counted(self) -> None:
        for split, count in (("all", 2), ("dev", 1), ("test", 1)):
            self.assertEqual(self.metrics["by_split"][split]["unlabeled_l3_proposals"], count, split)
        # p10's proposal does not make S7 "labeled" or harmful.
        self.assertEqual(self.metrics["by_split"]["test"]["labeled_new_section_count"], 2)

    def test_pair_and_section_counts(self) -> None:
        expected = {
            "all": (10, 7, 3, 7, 6, 1, 1),
            "dev": (6, 4, 2, 4, 4, 0, 1),
            "test": (4, 3, 1, 3, 2, 1, 0),
        }
        for split, (n_pairs, n_lab, n_unlab, n_sec, n_lab_sec, missing, failed) in expected.items():
            subset = self.metrics["by_split"][split]
            self.assertEqual(
                (subset["n_pairs"], subset["n_labeled_pairs"], subset["n_unlabeled_pairs"],
                 subset["new_section_count"], subset["labeled_new_section_count"],
                 subset["missing_judgment_count"], subset["failed_judgment_count"]),
                (n_pairs, n_lab, n_unlab, n_sec, n_lab_sec, missing, failed),
                split,
            )

    def test_by_category(self) -> None:
        by_category = self.metrics["by_category"]
        self.assertEqual(list(by_category), ["dup", "unrelated"])
        dup, unrelated = by_category["dup"], by_category["unrelated"]
        self.assertEqual(dup["n_pairs"], 7)
        self.assertEqual(dup["labeled_new_section_count"], 4)
        self.assertEqual(_kn(dup["harmful"]), (1, 4))
        self.assertEqual(_kn(dup["miss"]), (2, 4))
        self.assertEqual(dup["unlabeled_l3_proposals"], 1)
        self.assertEqual(unrelated["n_pairs"], 2)
        self.assertEqual(_kn(unrelated["harmful"]), (1, 2))
        self.assertEqual(unrelated["miss"], {"k": 0, "n": 0, "rate": None})
        self.assertEqual(unrelated["unlabeled_l3_proposals"], 0)

    def test_uncategorized_labels_get_their_own_group(self) -> None:
        labels = [make_label("p1", M, [M])]  # no category
        metrics = score_hard_run(HardFixture.pairs(), labels, HardFixture.judgments(), [], PRICES)
        self.assertEqual(list(metrics["by_category"]), ["（未分类）"])
        self.assertEqual(metrics["by_category"]["（未分类）"]["labeled_new_section_count"], 1)

    def test_only_the_latest_program_label_is_gold(self) -> None:
        # Without p5's newer label, the older supersede [merge, supersede] is
        # gold: S3 is then should-propose and hit, and no longer harmful.
        labels = [r for r in HardFixture.labels() if not (r.pair_id == "p5" and r.label == N)]
        metrics = score_hard_run(HardFixture.pairs(), labels, HardFixture.judgments(), [], PRICES)
        self.assertEqual(_kn(metrics["by_split"]["dev"]["harmful"]), (0, 4))
        self.assertEqual(_kn(metrics["by_split"]["dev"]["miss"]), (1, 3))
        # Primary labels never count: with only p10's primary label, nothing is labeled.
        primary_only = score_hard_run(
            HardFixture.pairs(), [make_label("p10", M, annotator="primary")], HardFixture.judgments(), [], PRICES
        )
        self.assertEqual(primary_only["by_split"]["all"]["labeled_new_section_count"], 0)
        self.assertEqual(primary_only["by_split"]["all"]["harmful"]["upper95"], None)

    def test_token_and_cost_per_new_section_and_failed_calls(self) -> None:
        section_metrics = self.metrics["section_metrics"]
        self.assertEqual(section_metrics["new_section_count"], 7)
        self.assertEqual(section_metrics["token_total"], 280)
        self.assertEqual(section_metrics["token_mean_per_section"], 40.0)
        self.assertEqual(section_metrics["cost_total"], 350.0)
        self.assertEqual(section_metrics["cost_mean_per_section"], 50.0)
        self.assertEqual(self.metrics["failed_calls"]["chat_failed"], 1)
        self.assertEqual(self.metrics["failed_calls"]["chat_total"], 4)

    def test_only_hard_set_datasets_are_accepted(self) -> None:
        replay = [make_pair("x", split="dev", note="N", section="s", version="replay-v2")]
        with self.assertRaises(ValueError):
            score_hard_run(replay, [], [], [], PRICES)
        mixed = [
            make_pair("x", split="dev", note="N", section="s", version="revision-v1"),
            make_pair("y", split="dev", note="N", section="s", version="planted-v1"),
        ]
        with self.assertRaises(ValueError):
            score_hard_run(mixed, [], [], [], PRICES)
        no_section = HardFixture.pairs()[0].model_copy(update={"new_section": None})
        with self.assertRaises(ValueError):
            score_hard_run([no_section], [], [], [], PRICES)
        revision = [make_pair("x", split="dev", note="N", section="s", version="revision-v1")]
        self.assertEqual(score_hard_run(revision, [], [], [], PRICES)["dataset_version"], "revision-v1")

    def test_report_header_and_non_official_banner(self) -> None:
        kwargs = dict(scored_system="Bplus", pairs_hash="ph", labels_hash="lh", price_version="test")
        clean = render_hard_report_markdown(
            self.metrics, scored_manifest=make_manifest(RUN_ID), scoring_manifest=make_manifest("s"), **kwargs
        )
        self.assertTrue(clean.startswith("# 难例评分报表"))
        self.assertNotIn("非正式", clean)
        for text in ("planted-v1", PROGRAM_LABEL_NOTE, UNIT_NOTE, "方案=B+"):
            self.assertIn(text, clean)
        dirty = render_hard_report_markdown(
            self.metrics, scored_manifest=make_manifest(RUN_ID),
            scoring_manifest=make_manifest("s", dirty=True), **kwargs,
        )
        self.assertTrue(dirty.splitlines()[0].startswith("非正式"))
        for made_up in ("编造", "made-up"):
            self.assertNotIn(made_up, clean)


def write_jsonl(path: Path, records: list) -> None:
    path.write_text("".join(r.model_dump_json() + "\n" for r in records), encoding="utf-8")


def write_run(run_dir: Path, judgments: list[PairJudgment], ledger: list[UsageRecord] | None = None,
              *, run_id: str = RUN_ID, config: dict[str, object] | None = None) -> None:
    run_dir.mkdir(parents=True)
    (run_dir / "manifest.json").write_text(make_manifest(run_id, config=config).model_dump_json(), encoding="utf-8")
    write_jsonl(run_dir / "judgments.jsonl", judgments)
    if ledger is not None:
        write_jsonl(run_dir / "ledger.jsonl", ledger)


def run_cli(module: str, argv: list[str]) -> int:
    eval_dir = str(Path(__file__).resolve().parents[2] / "eval" / "relations")
    if eval_dir not in sys.path:
        sys.path.insert(0, eval_dir)
    return __import__(module).main(argv)


class ScoreHardCliTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.pairs_path = root / "pairs.jsonl"
        self.labels_path = root / "labels.program.jsonl"
        self.prices_path = root / "prices.json"
        self.run_dir = root / "runs" / RUN_ID
        write_jsonl(self.pairs_path, HardFixture.pairs())
        write_jsonl(self.labels_path, HardFixture.labels())
        self.prices_path.write_text(json.dumps(PRICES), encoding="utf-8")
        write_run(self.run_dir, HardFixture.judgments(), HardFixture.ledger(),
                  config={"system": "B", "dataset_version": "planted-v1"})
        self.out = root / "out"

    def _argv(self, **overrides: str) -> list[str]:
        args = {"--pairs": str(self.pairs_path), "--labels": str(self.labels_path), "--run": str(self.run_dir),
                "--prices": str(self.prices_path), "--out": str(self.out)}
        args.update(overrides)
        return [token for item in args.items() for token in item]

    def test_writes_reports_summary_and_manifest(self) -> None:
        self.assertEqual(run_cli("score_hard", self._argv()), 0)
        report = (self.out / "report.md").read_text(encoding="utf-8")
        for text in ("数据集: planted-v1", PROGRAM_LABEL_NOTE, "分母单位", "2/6", "2/4", "方案=B"):
            self.assertIn(text, report)
        payload = json.loads((self.out / "report.json").read_text(encoding="utf-8"))
        self.assertEqual(payload["dataset_version"], "planted-v1")
        self.assertEqual(payload["label_source_note"], PROGRAM_LABEL_NOTE)
        self.assertEqual(payload["metrics"]["by_split"]["all"]["harmful"]["k"], 2)
        summary = json.loads((self.out / "summary.json").read_text(encoding="utf-8"))
        self.assertEqual(summary["by_split"]["test"]["miss"], {"k": 1, "n": 2})
        self.assertEqual(summary["by_category"]["dup"]["harmful"]["k"], 1)
        self.assertEqual(summary["token_mean_per_section"], 40.0)
        manifest = json.loads((self.out / "manifest.json").read_text(encoding="utf-8"))
        self.assertIn(str(self.pairs_path), manifest["inputs"])
        self.assertEqual(manifest["config"]["scored_run_id"], RUN_ID)
        self.assertEqual(len(manifest["outputs"]), 3)

    def test_summary_out_is_honoured(self) -> None:
        summary_path = Path(self.tmp.name) / "elsewhere" / "s.json"
        self.assertEqual(run_cli("score_hard", self._argv(**{"--summary-out": str(summary_path)})), 0)
        self.assertTrue(summary_path.exists())
        self.assertFalse((self.out / "summary.json").exists())

    def test_bad_inputs_exit_nonzero(self) -> None:
        root = Path(self.tmp.name)
        bad_labels = root / "bad-labels.jsonl"
        bad_labels.write_text(
            json.dumps({**json.loads(make_label("p1", M).model_dump_json()), "accepted": []}) + "\n", encoding="utf-8"
        )
        self.assertEqual(run_cli("score_hard", self._argv(**{"--labels": str(bad_labels)})), 1)

        replay_pairs = root / "replay-pairs.jsonl"
        write_jsonl(replay_pairs, [make_pair("x", split="dev", note="N", section="s", version="replay-v2")])
        self.assertEqual(run_cli("score_hard", self._argv(**{"--pairs": str(replay_pairs)})), 1)

        other_run = root / "runs" / "other"
        write_run(other_run, HardFixture.judgments(), run_id="other", config={"dataset_version": "revision-v1"})
        self.assertEqual(run_cli("score_hard", self._argv(**{"--run": str(other_run)})), 1)
        self.assertFalse(self.out.exists())


if __name__ == "__main__":
    unittest.main()
