"""Tests for M4c: eval/small_model/report.py (calibration, routing rules, working point, numbers).

Every pair, label, score and ledger row here is made up; nothing under
``data/private/`` is read. The hand-worked examples are written out next to
each test.
"""
from __future__ import annotations

from contextlib import redirect_stdout
from datetime import datetime, timezone
import hashlib
import io
import json
import math
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

from app.relations.contracts import (
    CandidatePair,
    LabelRecord,
    Materials,
    NoteVersion,
    PairJudgment,
    RecallInfo,
    SectionRef,
    UsageRecord,
)
from app.relations.scoring import score_run

_SMALL_MODEL_DIR = Path(__file__).resolve().parents[2] / "eval" / "small_model"
if str(_SMALL_MODEL_DIR) not in sys.path:
    sys.path.insert(0, str(_SMALL_MODEL_DIR))

import report  # noqa: E402

SECRET = "编造的正文SECRET_BODY"
PRICES = {
    "version": "test",
    "currency": "CNY",
    "models": {"deepseek-flash": {"input_per_mtok": 2.0, "cached_input_per_mtok": 0.04, "output_per_mtok": 8.0}},
}
T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)


def _note(key: str) -> NoteVersion:
    return NoteVersion(note_key=key, path=f"编造/{key}.md", title=f"标题{key}", commit="c" * 40, first_add_time=T0,
                       folder="编造", content=f"{SECRET} {key}", char_count=10)


def _section(section_id: str) -> SectionRef:
    text = f"{SECRET} 小节 {section_id}"
    return SectionRef(section_id=section_id, heading_path="一 > 二", start_line=1, end_line=2, text=text,
                      char_count=len(text))


def make_pair(pair_id: str, note: str, section: str, split: str = "test", *, dataset: str = "replay-v2") -> CandidatePair:
    return CandidatePair(
        pair_id=pair_id, dataset_version=dataset, source="replay" if dataset == "replay-v2" else "live",
        split=split if dataset == "replay-v2" else "live", snapshot_commit="c" * 40 if dataset == "replay-v2" else "",
        new_note=_note(note), candidate=_note(f"cand-{pair_id}"), new_section=_section(section),
        candidate_section=_section(f"cs-{pair_id}"), recall=RecallInfo(fused_rank=1, fused_score=1.0),
        materials=Materials(new_note_text="编造", new_note_truncated=False, candidate_summary="编造"),
    )


def label(pair_id: str, relation: str) -> LabelRecord:
    return LabelRecord(pair_id=pair_id, annotator="primary", label=relation, sure=True, guideline_version="g",
                       tool_version="t", labeled_at=T0)


def judgment(pair_id: str, note: str, relation: str, call_ids: list[str], *, run_id: str = "C-test") -> PairJudgment:
    return PairJudgment(run_id=run_id, system="C", pair_id=pair_id, new_note_key=note, relation=relation,
                        call_ids=call_ids, status="ok")


def usage(call_id: str, system: str, input_tokens: int, output_tokens: int, *, run_id: str = "C-test",
          flags: list[str] | None = None) -> UsageRecord:
    return UsageRecord(call_id=call_id, run_id=run_id, system=system, kind="chat", provider="deepseek",
                       model="deepseek-flash", input_tokens=input_tokens, output_tokens=output_tokens, status="ok",
                       started_at=T0, flags=flags or [])


class TemperatureTest(unittest.TestCase):
    def test_overconfident_scores_get_a_temperature_above_one(self) -> None:
        # logits [3, 0, 0]; labels: 6 x none, 2 x link, 2 x handover. The best p_none is 0.6:
        # e^b / (e^b + 2) = 0.6 -> e^b = 3 -> b = 3 / T = ln 3 -> T = 3 / ln 3 = 2.7307.
        logits = [[3.0, 0.0, 0.0]] * 10
        labels = [0] * 6 + [1] * 2 + [2] * 2
        fit = report.fit_temperature(logits, labels)
        self.assertAlmostEqual(fit["temperature"], 3 / math.log(3), places=4)
        self.assertLessEqual(fit["nll_fitted"], fit["nll_at_1"])
        self.assertFalse(fit["at_bound"])

    def test_underconfident_scores_get_a_temperature_below_one(self) -> None:
        # logits [1, 0, 0]; 9 x none, 1 x link -> best p_none 0.9 -> e^b = 18 -> T = 1 / ln 18 = 0.3460.
        logits = [[1.0, 0.0, 0.0]] * 10
        labels = [0] * 9 + [1]
        fit = report.fit_temperature(logits, labels)
        self.assertAlmostEqual(fit["temperature"], 1 / math.log(18), places=4)
        self.assertLess(fit["nll_fitted"], fit["nll_at_1"])

    def test_fit_is_never_worse_than_one(self) -> None:
        logits = [[0.3, -1.2, 2.0], [1.5, 0.2, -0.4], [-0.7, 2.2, 0.1], [0.0, 0.0, 0.0], [2.5, -2.0, 1.0]]
        labels = [2, 0, 1, 1, 2]
        fit = report.fit_temperature(logits, labels)
        self.assertLessEqual(report.mean_nll(logits, labels, fit["temperature"]), report.mean_nll(logits, labels, 1.0))

    def test_mean_nll_by_hand(self) -> None:
        # softmax([0, 0, 0]) = 1/3 each -> -log(1/3) = log 3.
        self.assertAlmostEqual(report.mean_nll([[0.0, 0.0, 0.0]], [1], 1.0), math.log(3))
        probs = report.softmax([2.0, 0.0, 0.0], 2.0)
        self.assertAlmostEqual(probs[0], math.e / (math.e + 2))


class CalibrationErrorTest(unittest.TestCase):
    def test_ten_bins_by_hand(self) -> None:
        # conf 0.90 right (bin 9), 0.85 wrong (bin 8), 0.60 right and 0.65 right (bin 6).
        # ECE = 1/4*|1-0.9| + 1/4*|0-0.85| + 2/4*|1-0.625| = 0.025 + 0.2125 + 0.1875 = 0.425.
        probs = [[0.9, 0.05, 0.05], [0.85, 0.1, 0.05], [0.6, 0.3, 0.1], [0.1, 0.65, 0.25]]
        labels = [0, 1, 0, 1]
        result = report.calibration_error(probs, labels)
        self.assertAlmostEqual(result["ece"], 0.425)
        self.assertEqual(result["n"], 4)
        counts = {round(b["range"][0], 1): b["n"] for b in result["bins"]}
        self.assertEqual((counts[0.9], counts[0.8], counts[0.6], counts[0.0]), (1, 1, 2, 0))
        six = next(b for b in result["bins"] if b["n"] == 2)
        self.assertEqual((six["mean_confidence"], six["accuracy"]), (0.625, 1.0))

    def test_confidence_one_goes_into_the_last_bin(self) -> None:
        result = report.calibration_error([[1.0, 0.0, 0.0]], [0])
        self.assertEqual(result["bins"][-1]["n"], 1)
        self.assertEqual(result["ece"], 0.0)


class AcceptRulesTest(unittest.TestCase):
    def test_none_only_accepts_on_p_none_alone(self) -> None:
        self.assertEqual(report.pair_decision([0.45, 0.10, 0.45], "none_only"), (0.45, "none"))
        self.assertEqual(report.pair_decision([0.30, 0.60, 0.10], "none_only"), (0.30, "none"))

    def test_none_link_needs_the_larger_of_the_two_above_handover(self) -> None:
        self.assertEqual(report.pair_decision([0.30, 0.60, 0.10], "none_link"), (0.60, "link"))
        self.assertEqual(report.pair_decision([0.50, 0.20, 0.30], "none_link"), (0.50, "none"))
        # max(none, link) = 0.45 is not above handover 0.45: never accepted, whatever the threshold.
        score, _ = report.pair_decision([0.45, 0.10, 0.45], "none_link")
        self.assertEqual(score, float("-inf"))
        score, _ = report.pair_decision([0.20, 0.35, 0.45], "none_link")
        self.assertEqual(score, float("-inf"))

    def test_unknown_rule(self) -> None:
        with self.assertRaises(report.ReportError):
            report.pair_decision([0.3, 0.3, 0.4], "all")


class WholeCallTest(unittest.TestCase):
    def test_section_skipped_only_when_all_three_are_accepted(self) -> None:
        sections = {"S": ["a", "b", "c"]}
        self.assertEqual(report.skipped_sections(report.section_scores(sections, {"a": .9, "b": .9, "c": .5}), .8), [])
        self.assertEqual(report.skipped_sections(report.section_scores(sections, {"a": .9, "b": .9, "c": .85}), .8),
                         ["S"])

    def test_two_of_three_accepted_keeps_the_strong_model_on_all_three(self) -> None:
        split = _test_split()
        # Section X: all three p_none >= 0.8 -> skipped. Section Y: y3 has p_none 0.5 -> kept by the strong model.
        probs = {"x1": [.9, .05, .05], "x2": [.95, .03, .02], "x3": [.85, .1, .05],
                 "y1": [.85, .05, .1], "y2": [.9, .05, .05], "y3": [.5, .2, .3]}
        _scores, small = report.decisions_for(probs, "none_only")
        routed = report.routed_judgments(split.pairs, split.strong.judgments, small, {"x1", "x2", "x3"}, "none_only")
        by_pair = {j.pair_id: j for j in routed}
        for pair_id in ("y1", "y2", "y3"):
            self.assertIs(by_pair[pair_id], split.strong.judgments[pair_id])
        self.assertEqual(by_pair["y1"].relation.value, "merge")
        for pair_id in ("x1", "x2", "x3"):
            self.assertEqual((by_pair[pair_id].system, by_pair[pair_id].relation.value), ("D", "none"))
        result = report.test_report(split, probs, "none_only", 0.8, PRICES)
        self.assertEqual(result["skipped_sections"], {"k": 1, "n": 2, "rate": 0.5})
        self.assertEqual(result["pairs"], 3)


def _test_split() -> report.Split:
    """Two test sections: X (x1..x3, gold none/none/link) and Y (y1..y3, gold merge/none/none).

    The strong model is right on every pair; its ledger: first pass cx (100 in + 50 out), cy (120 + 60),
    one checking call vy1 for y1 (400 + 100). Total 830 tokens.
    """
    pairs = [make_pair(p, "nX", "sX") for p in ("x1", "x2", "x3")] + [make_pair(p, "nY", "sY") for p in ("y1", "y2", "y3")]
    gold = {"x1": "none", "x2": "none", "x3": "link", "y1": "merge", "y2": "none", "y3": "none"}
    calls = {"x1": ["cx"], "x2": ["cx"], "x3": ["cx"], "y1": ["cy", "vy1"], "y2": ["cy"], "y3": ["cy"]}
    judgments = {p: judgment(p, "nX" if p[0] == "x" else "nY", gold[p], calls[p]) for p in gold}
    ledger = [usage("cx", "Bplus", 100, 50), usage("cy", "Bplus", 120, 60), usage("vy1", "C", 400, 100)]
    strong = report.StrongRun("test", "C-test", {}, judgments, ledger)
    return report.build_split("test", pairs, {p: label(p, r) for p, r in gold.items()}, strong)


class CurveAndWorkingPointTest(unittest.TestCase):
    # Sections A..D, three pairs each; section score = lowest pair score: A .95, B .90, C .80, D .70.
    SECTIONS = {"A": ["a1", "a2", "a3"], "B": ["b1", "b2", "b3"], "C": ["c1", "c2", "c3"], "D": ["d1", "d2", "d3"]}
    SCORES = {"a1": .95, "a2": .97, "a3": .99, "b1": .90, "b2": .92, "b3": .93,
              "c1": .80, "c2": .85, "c3": .99, "d1": .70, "d2": .99, "d3": .99}

    def _points(self, gold: dict[str, str], strong: dict[str, str]) -> list[dict]:
        small = {p: "none" for p in self.SCORES}
        full_gold = {p: gold.get(p, "none") for p in self.SCORES}
        full_strong = {p: strong.get(p, "none") for p in self.SCORES}
        scores = report.section_scores(self.SECTIONS, self.SCORES)
        return report.curve(self.SECTIONS, scores, small, gold=full_gold, strong=full_strong)

    def test_curve_points_from_the_top(self) -> None:
        points = self._points({"b1": "link", "c1": "merge"}, {"b1": "link", "c1": "merge"})
        self.assertEqual([p["threshold"] for p in points], [.95, .90, .80, .70])
        self.assertEqual([p["skipped_sections"]["k"] for p in points], [1, 2, 3, 4])
        self.assertEqual([p["pairs"] for p in points], [3, 6, 9, 12])
        self.assertEqual([p["small_disagree"]["k"] for p in points], [0, 1, 2, 2])
        self.assertEqual([p["strong_disagree"]["k"] for p in points], [0, 0, 0, 0])
        self.assertEqual([p["missed_l3"] for p in points], [0, 0, 1, 1])

    def _verdicts(self, points: list[dict]) -> list[bool]:
        return [report.not_worse(point) for point in points]

    def test_only_the_first_point_qualifies(self) -> None:
        # 1 (A): small 0/3, strong 0/3 -> yes. 2 (+B): 1/6 (b1 is link) vs 0/6 -> no.
        # 3 (+C): 1/9 vs 0/9 -> no. 4 (+D): 1/12 vs 0/12 -> no. Take point 1 (threshold .95).
        points = self._points({"b1": "link"}, {"b1": "link"})
        self.assertEqual(self._verdicts(points), [True, False, False, False])
        self.assertEqual(report.choose_working_point(points), 0)
        self.assertEqual(points[0]["threshold"], .95)
        self.assertEqual(report.qualifying_counts(points), {"qualifying": 1, "failing": 3})

    def test_a_failing_point_before_a_qualifying_one_takes_the_later_one(self) -> None:
        # gold: b1 link; strong: b1 link, c2 link (gold none), d2 merge (gold none).
        # 1 (A): 0/3 vs 0/3 -> yes. 2 (+B): 1/6 vs 0/6 -> no. 3 (+C): 1/9 vs 1/9 (c2) -> yes.
        # 4 (+D): 1/12 vs 2/12 (c2, d2) -> yes. Take point 4 (threshold .70), the most accepted.
        points = self._points({"b1": "link"}, {"b1": "link", "c2": "link", "d2": "merge"})
        self.assertEqual(self._verdicts(points), [True, False, True, True])
        self.assertEqual(report.choose_working_point(points), 3)
        self.assertEqual(points[3]["threshold"], .70)
        self.assertEqual(report.qualifying_counts(points), {"qualifying": 3, "failing": 1})

    def test_takes_the_lowest_qualifying_threshold_not_the_lowest_one(self) -> None:
        # gold: b1 link, d1 link; strong: b1 link, d1 link, c2 link (gold none).
        # 1: 0/3 vs 0/3 -> yes. 2: 1/6 vs 0/6 -> no. 3: 1/9 vs 1/9 -> yes. 4: 2/12 (b1, d1) vs 1/12 -> no.
        # Take point 3 (threshold .80).
        points = self._points({"b1": "link", "d1": "link"}, {"b1": "link", "d1": "link", "c2": "link"})
        self.assertEqual(self._verdicts(points), [True, False, True, False])
        self.assertEqual(report.choose_working_point(points), 2)
        self.assertEqual(points[2]["threshold"], .80)

    def test_no_point_qualifies(self) -> None:
        # a1 is link and the strong model gets it right: the small model is behind at every point (1/3, 1/6, 1/9, 1/12 vs 0).
        points = self._points({"a1": "link"}, {"a1": "link"})
        self.assertEqual(self._verdicts(points), [False, False, False, False])
        self.assertIsNone(report.choose_working_point(points))
        self.assertEqual(report.qualifying_counts(points), {"qualifying": 0, "failing": 4})

    def test_every_point_qualifies_takes_the_lowest_threshold(self) -> None:
        points = self._points({}, {})
        self.assertEqual(report.choose_working_point(points), 3)
        self.assertEqual(report.qualifying_counts(points), {"qualifying": 4, "failing": 0})

    def test_equal_rates_qualify(self) -> None:
        # 2 (+B): small 1/6 (b1), strong 1/6 (b2 called merge, gold none) -> yes (not above).
        # 3 (+C): 2/9 (c1 merge missed) vs 1/9 -> no; 4: 2/12 vs 1/12 -> no. Take point 2 (threshold .90).
        points = self._points({"b1": "link", "c1": "merge"}, {"b1": "link", "b2": "merge", "c1": "merge"})
        self.assertEqual(self._verdicts(points), [True, True, False, False])
        self.assertEqual(report.choose_working_point(points), 1)

    def test_missed_merges_are_counted_on_their_own(self) -> None:
        points = self._points({"c1": "merge", "c2": "supersede", "d1": "link"}, {})
        last = points[-1]
        self.assertEqual((last["missed_merge"], last["missed_supersede"], last["missed_l3"]), (1, 1, 2))
        self.assertEqual(last["small_disagree"]["k"], 3)

    def test_never_accepted_sections_are_not_on_the_curve(self) -> None:
        scores = report.section_scores({"A": ["a1"], "B": ["b1"]}, {"a1": .9, "b1": float("-inf")})
        points = report.curve({"A": ["a1"], "B": ["b1"]}, scores, {"a1": "none", "b1": "none"},
                              gold={"a1": "none", "b1": "none"}, strong={"a1": "none", "b1": "none"})
        self.assertEqual(len(points), 1)
        self.assertEqual(points[0]["skipped_sections"], {"k": 1, "n": 2, "rate": 0.5})


class SavingsTest(unittest.TestCase):
    def test_skipped_section_saves_its_first_pass_and_checking_calls(self) -> None:
        # Ledger: cx 100+50, cy 120+60, vy1 400+100, a link-selection call 200+100 (only in the total).
        # Skip both sections: saved 150 + 180 + 500 = 830 of 1130; first pass 330, checking 500.
        ledger = [usage("cx", "Bplus", 100, 50), usage("cy", "Bplus", 120, 60), usage("vy1", "C", 400, 100),
                  usage("ls", "B", 200, 100)]
        result = report.savings({"cx", "cy", "vy1"}, ledger, PRICES)
        self.assertEqual(result["tokens_saved"], {"k": 830, "n": 1130, "rate": round(830 / 1130, 4)})
        self.assertEqual(result["first_pass_tokens_saved"]["k"], 330)
        self.assertEqual(result["check_tokens_saved"]["k"], 500)
        self.assertEqual((result["first_pass_calls_saved"], result["check_calls_saved"]), (2, 1))
        # Cost: cx 100*2 + 50*8 = 600, cy 240 + 480 = 720, vy1 800 + 800 = 1600, ls 400 + 800 = 1200 (per 1e6).
        self.assertAlmostEqual(result["cost_saved"]["k"], 0.00292)
        self.assertAlmostEqual(result["cost_saved"]["n"], 0.00412)

    def test_one_section_by_hand_and_cache_hits(self) -> None:
        ledger = [usage("cx", "Bplus", 100, 50), usage("cy", "Bplus", 0, 0, flags=["cache_hit"]),
                  usage("vy1", "C", 400, 100)]
        result = report.savings({"cy"}, ledger, PRICES)
        self.assertEqual(result["first_pass_calls_saved"], 0)  # a cache hit sent no request
        self.assertEqual(result["tokens_saved"], {"k": 0, "n": 650, "rate": 0.0})

    def test_a_saved_call_missing_from_the_ledger_stops(self) -> None:
        with self.assertRaises(report.ReportError):
            report.savings({"nope"}, [usage("cx", "Bplus", 1, 1)], PRICES)

    def test_test_split_savings_and_whole_system_numbers(self) -> None:
        split = _test_split()
        probs = {"x1": [.9, .05, .05], "x2": [.95, .03, .02], "x3": [.85, .1, .05],
                 "y1": [.85, .05, .1], "y2": [.9, .05, .05], "y3": [.5, .2, .3]}
        result = report.test_report(split, probs, "none_only", 0.8, PRICES)
        # Only X is skipped: its first-pass call cx (150 tokens) of 830; no checking call.
        self.assertEqual(result["savings"]["tokens_saved"], {"k": 150, "n": 830, "rate": round(150 / 830, 4)})
        self.assertEqual((result["savings"]["first_pass_calls_saved"], result["savings"]["check_calls_saved"]), (1, 0))
        self.assertAlmostEqual(result["savings"]["cost_saved"]["k"], 0.0006)
        # X: the small model says none for x3 (gold link): 1/3 disagree, strong 0/3, no missed merge.
        self.assertEqual(result["small_disagree"], {"k": 1, "n": 3, "rate": round(1 / 3, 4)})
        self.assertEqual(result["strong_disagree"]["k"], 0)
        self.assertEqual(result["missed_l3"], 0)
        # Whole system, same scoring function both ways.
        routed, plain = result["system"]["routed"], result["system"]["strong_only"]
        self.assertEqual(routed["link_miss"], {"k": 1, "n": 1, "rate": 1.0})
        self.assertEqual(plain["link_miss"], {"k": 0, "n": 1, "rate": 0.0})
        self.assertEqual(routed["miss_l3_by_new_section"], {"k": 0, "n": 1, "rate": 0.0})
        self.assertEqual(routed["harmful_by_new_section"]["k"], 0)
        _scores, small = report.decisions_for(probs, "none_only")
        direct = score_run(split.pairs, split.label_records,
                           report.routed_judgments(split.pairs, split.strong.judgments, small, {"x1", "x2", "x3"},
                                                   "none_only"), [], PRICES)
        self.assertEqual(routed, report.system_numbers(direct["by_split"]["test"]))

    def test_skipping_the_merge_section_misses_it_and_saves_its_check(self) -> None:
        split = _test_split()
        probs = {p: [.9, .05, .05] for p in ("x1", "x2", "x3", "y1", "y2", "y3")}
        result = report.test_report(split, probs, "none_only", 0.8, PRICES)
        self.assertEqual(result["skipped_sections"]["k"], 2)
        self.assertEqual((result["missed_merge"], result["savings"]["check_calls_saved"]), (1, 1))
        self.assertEqual(result["savings"]["tokens_saved"]["k"], 830)
        self.assertEqual(result["system"]["routed"]["miss_l3_by_new_section"], {"k": 1, "n": 1, "rate": 1.0})
        self.assertEqual(result["system"]["strong_only"]["miss_l3_by_new_section"], {"k": 0, "n": 1, "rate": 0.0})

    def test_nothing_skipped_gives_zero_without_dividing_by_zero(self) -> None:
        split = _test_split()
        probs = {p: [.3, .3, .4] for p in ("x1", "x2", "x3", "y1", "y2", "y3")}
        result = report.test_report(split, probs, "none_only", 0.8, PRICES)
        self.assertEqual(result["skipped_sections"], {"k": 0, "n": 2, "rate": 0.0})
        self.assertEqual(result["small_disagree"], {"k": 0, "n": 0, "rate": 0.0})
        self.assertEqual(result["savings"]["tokens_saved"]["k"], 0)
        self.assertEqual(result["system"]["routed"], result["system"]["strong_only"])


class InputsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())

    def _write(self, name: str, rows: list) -> Path:
        path = self.tmp / name
        path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        return path

    def test_label_order_from_train_log(self) -> None:
        order = report.read_label_order({"label_names": ["link", "none", "handover"]})
        path = self._write("p.jsonl", [{"pair_id": "a", "logits": [1.0, 2.0, 3.0]}])
        self.assertEqual(report.read_predictions([path], order, {"a"}, what="x"), {"a": [2.0, 1.0, 3.0]})
        with self.assertRaises(report.ReportError):
            report.read_label_order({"label_names": ["none", "link", "merge"]})

    def test_bad_predictions_stop(self) -> None:
        order = [0, 1, 2]
        cases = {
            "missing": [{"pair_id": "a", "logits": [1, 2, 3]}],
            "extra": [{"pair_id": "a", "logits": [1, 2, 3]}, {"pair_id": "b", "logits": [1, 2, 3]},
                      {"pair_id": "z", "logits": [1, 2, 3]}],
            "repeated": [{"pair_id": "a", "logits": [1, 2, 3]}, {"pair_id": "a", "logits": [1, 2, 3]},
                         {"pair_id": "b", "logits": [1, 2, 3]}],
            "two scores": [{"pair_id": "a", "logits": [1, 2]}, {"pair_id": "b", "logits": [1, 2, 3]}],
            "not finite": [{"pair_id": "a", "logits": [1, float("nan"), 3]}, {"pair_id": "b", "logits": [1, 2, 3]}],
            "text": [{"pair_id": "a", "logits": [1, "2", 3]}, {"pair_id": "b", "logits": [1, 2, 3]}],
        }
        for name, rows in cases.items():
            with self.subTest(name), self.assertRaises(report.ReportError):
                report.read_predictions([self._write(f"{name}.jsonl", rows)], order, {"a", "b"}, what="x")

    def test_predictions_split_over_two_files(self) -> None:
        first = self._write("d.jsonl", [{"pair_id": "a", "logits": [1, 2, 3]}])
        second = self._write("t.jsonl", [{"pair_id": "b", "logits": [4, 5, 6]}])
        self.assertEqual(len(report.read_predictions([first, second], [0, 1, 2], {"a", "b"}, what="x")), 2)

    def test_predictions_must_be_listed_in_the_train_log(self) -> None:
        path = self._write("predictions-x.jsonl", [{"pair_id": "a", "logits": [1, 2, 3]}])
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        report.check_listed({"outputs": {"predictions-x.jsonl": {"sha256": digest}}}, [path])
        with self.assertRaises(report.ReportError):
            report.check_listed({"outputs": {"predictions-x.jsonl": {"sha256": "0" * 64}}}, [path])
        with self.assertRaises(report.ReportError):
            report.check_listed({"outputs": {}}, [path])


# ---------------------------------------------------------------------------
# The held-out set's final relations (made-up calls.json sections and checking lines)
# ---------------------------------------------------------------------------


def _held_section(job: str, key: str, pair_ids: list[str], initial: list[str], verify: list[str]) -> dict:
    return {"job_id": job, "section": key, "pair_ids": pair_ids, "initial_call_ids": [f"{key}-b"],
            "verify_call_ids": verify, "initial_relations": initial}


def _check(call_ids: list[str], relation: str) -> dict:
    return {"call_ids": call_ids, "final": {"relation": relation}}


class FinalOutcomeTest(unittest.TestCase):
    # s1: the first pass said merge twice; a1 was checked and stayed merge, a2 was demoted and never checked.
    # s2: the first pass said supersede for b1; checking took it back to link.
    # s3: c1 was checked twice with different results; c2 (a low-confidence link) was checked and stayed link.
    # s4: checking turned d1's merge into supersede.
    SECTIONS = [
        _held_section("job_a", "s1", ["a1", "a2", "a3"], ["merge", "merge", "none"], ["v1", "v2"]),
        _held_section("job_a", "s2", ["b1", "b2", "b3"], ["supersede", "link", "none"], ["v3"]),
        _held_section("job_b", "s3", ["c1", "c2", "c3"], ["merge", "link", "link"], ["v4", "v5", "v6"]),
        _held_section("job_b", "s4", ["d1", "d2", "d3"], ["merge", "none", "none"], ["v7"]),
    ]

    def checks(self) -> dict[str, list[dict]]:
        return {
            "a1": [_check(["v1", "v2"], "merge")],
            "b1": [_check(["v3"], "link")],
            "c1": [_check(["v4"], "merge"), _check(["v5"], "none")],
            "c2": [_check(["v6"], "link")],
            "d1": [_check(["v7"], "supersede")],
        }

    def test_final_relations_by_hand(self) -> None:
        final, why = report.final_relations(self.SECTIONS, self.checks())
        self.assertEqual(final, {
            "a1": "merge", "a2": "unknown", "a3": "none",
            "b1": "link", "b2": "link", "b3": "none",
            "c1": "unknown", "c2": "link", "c3": "link",
            "d1": "supersede", "d2": "none", "d3": "none",
        })
        self.assertEqual(why, {"a2": report.UNKNOWN_NOT_CHECKED, "c1": report.UNKNOWN_UNREADABLE})

    def test_two_checks_with_one_result_count_and_an_unknown_word_does_not(self) -> None:
        checks = self.checks()
        checks["c1"] = [_check(["v4"], "merge"), _check(["v5"], "merge")]
        checks["d1"] = [_check(["v7"], "maybe")]
        final, why = report.final_relations(self.SECTIONS, checks)
        self.assertEqual((final["c1"], final["d1"]), ("merge", "unknown"))
        self.assertEqual(why, {"a2": report.UNKNOWN_NOT_CHECKED, "d1": report.UNKNOWN_UNREADABLE})

    def test_checking_calls_must_be_those_of_calls_json(self) -> None:
        checks = self.checks()
        checks["d1"] = [_check(["v8"], "supersede")]
        with self.assertRaisesRegex(report.ReportError, "job_b"):
            report.final_relations(self.SECTIONS, checks)
        checks = self.checks()
        checks["d2"] = [_check([], "none")]  # a line with no call is fine; one more call is not
        report.final_relations(self.SECTIONS, checks)
        checks["d3"] = [_check(["v9"], "none")]
        with self.assertRaises(report.ReportError):
            report.final_relations(self.SECTIONS, checks)

    def test_heldout_numbers_by_hand(self) -> None:
        # none_only at 0.5: s1 and s2 (p_none 0.9 on every pair) are skipped, s3 and s4 (0.2) are not.
        # First pass merge/supersede: a1 a2 b1 c1 d1 = 5, of which a1 a2 b1 = 3 in the skipped part.
        # Final merge/supersede: a1 d1 = 2, of which a1 = 1 in the skipped part.
        # Skipped pairs' final relations: merge a1; link b1 b2; none a3 b3; unknown a2.
        # Unknown overall: a2 (demoted, not checked) and c1 (two checks that disagree).
        final, why = report.final_relations(self.SECTIONS, self.checks())
        sections = {f"{s['job_id']}/{s['section']}": s["pair_ids"] for s in self.SECTIONS}
        initial = {p: r for s in self.SECTIONS for p, r in zip(s["pair_ids"], s["initial_relations"])}
        saved = {f"{s['job_id']}/{s['section']}": {f"{s['section']}-b", *s["verify_call_ids"]} for s in self.SECTIONS}
        ledger = [usage(f"s{i}-b", "Bplus", 100, 10) for i in range(1, 5)] + [usage(f"v{i}", "C", 50, 5) for i in range(1, 8)]
        held = report.Heldout(sections, initial, saved, ledger, 2, final, why, [])
        probs = {p: ([0.9, 0.05, 0.05] if p[0] in "ab" else [0.2, 0.4, 0.4]) for p in initial}
        numbers = report.heldout_report(held, probs, "none_only", 0.5, PRICES)
        self.assertEqual(numbers["skipped_sections"]["k"], 2)
        self.assertEqual(numbers["strong_l3_in_part"], 3)
        self.assertEqual(numbers["strong_l3_total"], 5)
        self.assertEqual(numbers["final_l3_total"], 2)
        self.assertEqual(numbers["final_l3_in_part"], 1)
        self.assertEqual(numbers["final_in_part"], {"merge": 1, "supersede": 0, "link": 2, "none": 2, "unknown": 1})
        self.assertEqual(numbers["final_unknown_total"], 2)
        self.assertEqual(numbers["final_unknown_by_reason"],
                         {report.UNKNOWN_NOT_CHECKED: 1, report.UNKNOWN_UNREADABLE: 1})
        text = "\n".join(report._final_lines(numbers, 12))
        self.assertIn("全部 12 对里一共 5 对，落在跳过的章节里的 3/5（60.0%）", text)
        self.assertIn("留出集一共 2 对，落在跳过的章节里的 1/2（50.0%）", text)
        self.assertIn("合并 1、取代 0、互链 2、不动 2、恢复不出来 1", text)
        self.assertIn("恢复不出来的：留出集一共 2 对。其中 1 对初判是合并或取代、但没有送查证", text)
        self.assertIn("另有 1 对的查证记录读不出唯一的结论", text)


# ---------------------------------------------------------------------------
# End to end through the CLI, on made-up files
# ---------------------------------------------------------------------------


def _jsonl(path: Path, rows: list) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join((row if isinstance(row, str) else json.dumps(row, ensure_ascii=False)) + "\n" for row in rows),
                    encoding="utf-8")
    return path


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _strong_run(root: Path, split: str, judgments: list[PairJudgment], ledger: list[UsageRecord]) -> Path:
    run = root / split
    j = _jsonl(run / "judgments.jsonl", [x.model_dump_json() for x in judgments])
    led = _jsonl(run / "ledger.jsonl", [x.model_dump_json() for x in ledger])
    manifest = {"run_id": f"C-{split}", "official": True, "git_commit": "f" * 40,
                "config": {"system": "C", "provider": "deepseek", "model": "deepseek-flash",
                           "upstream_prompt_version": "bplus_v2", "prompt_version": "verify_v1", "temperature": 0.0,
                           "max_steps": 6, "min_confidence": 0.5},
                "outputs": {str(j): _sha(j), str(led): _sha(led)}}
    (run / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return run


class EndToEndTest(unittest.TestCase):
    """Dev: 4 sections x 3 pairs; test: 2 sections x 3 pairs; held-out: 2 notes, 3 sections."""

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp())
        relations = ["none", "none", "link", "none", "merge", "none", "link", "link", "none", "none", "none", "none"]
        pairs, labels, judgments, ledger_dev, ledger_test = [], [], {"dev": [], "test": []}, [], []
        for split, n_sections in (("dev", 4), ("test", 2)):
            for s in range(n_sections):
                note, section, call = f"{split}N{s}", f"{split}S{s}", f"{split}-call{s}"
                (ledger_dev if split == "dev" else ledger_test).append(
                    usage(call, "Bplus", 1000 + s, 100, run_id=f"C-{split}"))
                for c in range(3):
                    pid = f"{split}-{s}-{c}"
                    rel = relations[(s * 3 + c) % len(relations)]
                    pairs.append(make_pair(pid, note, section, split))
                    labels.append(label(pid, rel))
                    judgments[split].append(judgment(pid, note, rel, [call], run_id=f"C-{split}"))
        self.pairs = _jsonl(self.root / "pairs.jsonl", [p.model_dump_json() for p in pairs])
        self.labels = _jsonl(self.root / "labels.jsonl", [x.model_dump_json() for x in labels])
        self.dev_run = _strong_run(self.root / "runs", "dev", judgments["dev"], ledger_dev)
        self.test_run = _strong_run(self.root / "runs", "test", judgments["test"], ledger_test)
        # Held-out: notes H0 (2 sections), H1 (1 section); every section 3 pairs.
        held_pairs, sections, notes = [], [], []
        for n, n_sections in ((0, 2), (1, 1)):
            calls = []
            for s in range(n_sections):
                pids = [f"h{n}{s}{c}" for c in range(3)]
                held_pairs += [make_pair(p, f"H{n}", f"HS{n}{s}", dataset="live-v2") for p in pids]
                calls.append(usage(f"h-call{n}{s}", "Bplus", 500, 50, run_id=f"job_{n}"))
                sections.append({"job_id": f"job_{n}", "section": f"sec{n}{s}", "pair_ids": pids,
                                 "initial_call_ids": [f"h-call{n}{s}"], "verify_call_ids": [],
                                 "initial_relations": ["none", "link", "none"]})
            calls.append(usage(f"h-ls{n}", "B", 300, 30, run_id=f"job_{n}"))
            notes.append({"job_id": f"job_{n}", "note": f"hash{n}", "sections_kept": n_sections,
                          "chat_calls": [json.loads(x.model_dump_json()) for x in calls]})
        held_dir = self.root / "heldout"
        held = _jsonl(held_dir / "pairs.jsonl", [p.model_dump_json() for p in held_pairs])
        (held_dir / "calls.json").write_text(json.dumps({"format": report.HELDOUT_CALLS_FORMAT, "pairs_sha256": _sha(held),
                                                          "notes": notes, "sections": sections}), encoding="utf-8")
        self.held_dir = held_dir
        # The live run's records: one directory per job; nothing was checked, so no trajectories.jsonl yet.
        self.run_dir = self.root / "run"
        for n in range(2):
            (self.run_dir / "live" / "runs" / f"job_{n}").mkdir(parents=True)
        # Made-up scores: the label's class gets +2.5 plus a fixed wobble.
        index = {"none": 0, "link": 1, "merge": 2, "supersede": 2}
        labeled_rows = []
        for i, rec in enumerate(labels):
            logits = [0.0, 0.0, 0.0]
            logits[index[rec.label.value]] += 2.5 + (i % 4) * 0.3
            labeled_rows.append({"pair_id": rec.pair_id, "logits": logits})
        out = self.root / "mac"
        self.labeled_pred = _jsonl(out / "predictions-labeled.jsonl", labeled_rows)
        self.held_pred = _jsonl(out / "predictions-heldout.jsonl",
                                [{"pair_id": p.pair_id, "logits": [3.0 - (i % 3), 1.0, -1.0]} for i, p in enumerate(held_pairs)])
        self.train_log = out / "train_log.json"
        self.train_log.write_text(json.dumps({
            "run_id": "made-up", "label_names": ["none", "link", "handover"], "best_epoch": 1,
            "outputs": {p.name: {"rows": 1, "sha256": _sha(p)} for p in (self.labeled_pred, self.held_pred)},
        }), encoding="utf-8")

    def _main(self, *extra: str) -> tuple[int, str]:
        buffer = io.StringIO()
        argv = ["--train-log", str(self.train_log), "--labeled-predictions", str(self.labeled_pred),
                "--heldout-predictions", str(self.held_pred), "--heldout-dir", str(self.held_dir),
                "--run-dir", str(self.run_dir), "--pairs", str(self.pairs), "--labels", str(self.labels), "--dev-run", str(self.dev_run),
                "--test-run", str(self.test_run), "--out", str(self.root / "private" / "out"), *extra]
        with mock.patch.object(report, "PRIVATE_DIR", self.root / "private"), redirect_stdout(buffer):
            code = report.main(argv)
        return code, buffer.getvalue()

    def test_runs_and_writes_every_part(self) -> None:
        code, stdout = self._main()
        self.assertEqual(code, 0, stdout)
        self.assertNotIn("SECRET", stdout)
        data = json.loads((self.root / "private" / "out" / "report.json").read_text(encoding="utf-8"))
        self.assertEqual(data["sizes"]["dev"], {"new_sections": 4, "pairs": 12})
        self.assertEqual(data["sizes"]["test"], {"new_sections": 2, "pairs": 6})
        self.assertEqual(data["sizes"]["heldout"], {"notes": 2, "new_sections": 3, "pairs": 9})
        meta = data["provenance"]
        self.assertIn("git_commit", meta["code"])
        self.assertIn("workspace_clean", meta)
        self.assertTrue(all(len(item["sha256"]) == 64 for item in meta["inputs"].values()))
        self.assertIn("labeled_predictions[0]", meta["inputs"])
        self.assertGreaterEqual(meta["seconds"], 0)
        cal = data["calibration"]
        self.assertLessEqual(cal["nll_fitted"], cal["nll_at_1"])
        self.assertEqual({k: v["after"]["n"] for k, v in cal["ece"].items()}, {"dev": 12, "test": 6})
        for rule in report.RULES:
            entry = data["rules"][rule]
            for point in entry["dev_curve"]:
                self.assertEqual(point["skipped_sections"]["n"], 4)
                self.assertEqual(point["small_disagree"]["n"], point["pairs"])
                self.assertEqual(point["strong_disagree"]["n"], point["pairs"])
            counts = entry["dev_curve_points"]
            self.assertEqual(counts["qualifying"] + counts["failing"], len(entry["dev_curve"]))
            self.assertEqual(entry["working_point_rule"], report.WORKING_POINT_RULE)
            if entry["working_point"] is None:
                self.assertEqual(entry["message"], "没有可用的工作点")
                self.assertEqual(counts["qualifying"], 0)
                continue
            wp = entry["working_point"]
            self.assertEqual(wp["dev_pairs_accepted"], wp["dev"]["pairs"])
            self.assertEqual(wp["dev_skipped_sections"], wp["dev"]["skipped_sections"])
            self.assertEqual(entry["test"]["skipped_sections"]["n"], 2)
            self.assertEqual(entry["heldout"]["skipped_sections"]["n"], 3)
            self.assertEqual(entry["test"]["savings"]["tokens_saved"]["n"], 1000 + 100 + 1001 + 100)
            self.assertEqual(entry["heldout"]["savings"]["tokens_saved"]["n"], 3 * 550 + 2 * 330)
        md = (self.root / "private" / "out" / "report.md").read_text(encoding="utf-8")
        self.assertIn("## 校准", md)
        self.assertIn(f"工作点的规则：{report.WORKING_POINT_RULE}", md)
        self.assertIn("满足条件的", md)
        self.assertNotIn("SECRET", md)

    def test_writes_routing_json_that_the_live_scorer_reads(self) -> None:
        # M4d: routing.json next to report.json, from the report and the training log; nothing else.
        from app.relations.small_model_scorer import read_routing

        log = json.loads(self.train_log.read_text(encoding="utf-8"))
        log.update(base_model="made-up/base", base_model_revision="0" * 40, args={"max_length": 1024},
                   char_cut={"chars_per_token": 8, "chars_per_side": 8192}, bundle={"text_template": "v1"})
        self.train_log.write_text(json.dumps(log), encoding="utf-8")
        code, stdout = self._main()
        self.assertEqual(code, 0, stdout)
        self.assertIn("routing.json", stdout)
        out = self.root / "private" / "out"
        data = json.loads((out / "report.json").read_text(encoding="utf-8"))
        routing = json.loads((out / "routing.json").read_text(encoding="utf-8"))
        self.assertNotIn("SECRET", (out / "routing.json").read_text(encoding="utf-8"))
        self.assertEqual(routing["format"], "m4d-routing-v1")
        self.assertEqual((routing["train_run_id"], routing["base_model"], routing["base_model_revision"]),
                         ("made-up", "made-up/base", "0" * 40))
        self.assertEqual(routing["label_names"], ["none", "link", "handover"])
        self.assertEqual((routing["text_template"], routing["max_length"], routing["chars_per_side"]), ("v1", 1024, 8192))
        self.assertEqual(routing["report_code"], data["provenance"]["code"])
        self.assertEqual(set(routing["rules"]), set(report.RULES))
        for rule, entry in data["rules"].items():
            wp = entry["working_point"]
            self.assertEqual(routing["rules"][rule], {"temperature": data["calibration"]["temperature"],
                                                      "threshold": None if wp is None else wp["threshold"]})
            if wp is not None:
                live = read_routing(out, rule)
                self.assertEqual((live.threshold, live.temperature), (wp["threshold"], data["calibration"]["temperature"]))

    def _checked_first_section(self, call_ids: list[str]) -> None:
        """Held-out section sec00 (job_0): first pass merge, merge, none; h000 checked (call h-v) and kept merge."""
        path = self.held_dir / "calls.json"
        calls = json.loads(path.read_text(encoding="utf-8"))
        calls["sections"][0].update(initial_relations=["merge", "merge", "none"], verify_call_ids=["h-v"])
        calls["notes"][0]["chat_calls"].append(json.loads(usage("h-v", "C", 400, 40, run_id="job_0").model_dump_json()))
        path.write_text(json.dumps(calls), encoding="utf-8")
        _jsonl(self.run_dir / "live" / "runs" / "job_0" / "trajectories.jsonl", [{
            "pair_id": "h000", "call_ids": call_ids, "new_heading_path": SECRET, "guard": "retreat_unsupported",
            "initial": {"relation": "merge", "reason": SECRET}, "final": {"relation": "merge", "reason": SECRET},
        }])

    def test_heldout_final_outcomes_from_the_run_records(self) -> None:
        # Totals: first pass merge h000 h001 = 2; final merge h000 = 1; h001 unknown (demoted, never checked).
        # Every held-out pair gets a confident none, so all three sections are skipped under both rules:
        # merge h000; link h011 h111; none h002 h010 h012 h110 h112; unknown h001.
        self._checked_first_section(["h-v"])
        rows = [json.loads(line) for line in self.held_pred.read_text(encoding="utf-8").splitlines()]
        _jsonl(self.held_pred, [{"pair_id": row["pair_id"], "logits": [9.0, 0.0, 0.0]} for row in rows])
        log = json.loads(self.train_log.read_text(encoding="utf-8"))
        log["outputs"][self.held_pred.name]["sha256"] = _sha(self.held_pred)
        self.train_log.write_text(json.dumps(log), encoding="utf-8")
        code, stdout = self._main()
        self.assertEqual(code, 0, stdout)
        self.assertNotIn("SECRET", stdout)
        data = json.loads((self.root / "private" / "out" / "report.json").read_text(encoding="utf-8"))
        self.assertEqual(list(data["provenance"]["heldout_trajectories"]["files"]),
                         [str((self.run_dir / "live" / "runs" / "job_0" / "trajectories.jsonl").resolve())])
        held_entries = [entry["heldout"] for entry in data["rules"].values() if entry["heldout"] is not None]
        self.assertTrue(held_entries)
        for held in held_entries:
            self.assertEqual((held["strong_l3_total"], held["final_l3_total"], held["final_unknown_total"]), (2, 1, 1))
            self.assertEqual(held["final_unknown_by_reason"],
                             {report.UNKNOWN_NOT_CHECKED: 1, report.UNKNOWN_UNREADABLE: 0})
            self.assertEqual(held["skipped_sections"]["k"], 3)
            self.assertEqual(held["final_in_part"], {"merge": 1, "supersede": 0, "link": 2, "none": 5, "unknown": 1})
            self.assertEqual((held["final_l3_in_part"], held["strong_l3_in_part"]), (1, 2))
        md = (self.root / "private" / "out" / "report.md").read_text(encoding="utf-8")
        self.assertIn("那一遍最终定为合并或取代的对", md)
        self.assertIn("恢复不出来的：留出集一共 1 对。其中 1 对初判是合并或取代", md)
        self.assertNotIn("另有", md)
        self.assertIn("1 个文件", md)
        self.assertNotIn("SECRET", md)

    def test_refuses_run_records_that_are_not_the_heldout_run(self) -> None:
        self._checked_first_section(["h-other"])
        code, stdout = self._main()
        self.assertEqual(code, 1)
        self.assertIn("对不上", stdout)
        self._checked_first_section(["h-v"])
        (self.run_dir / "live" / "runs" / "job_1").rmdir()
        code, stdout = self._main()
        self.assertEqual(code, 1)
        self.assertIn("job_1", stdout)

    def test_refuses_existing_out_and_out_outside_private(self) -> None:
        self.assertEqual(self._main()[0], 0)
        code, stdout = self._main()
        self.assertEqual(code, 1)
        self.assertIn("已存在", stdout)
        code, stdout = self._main("--out", str(self.root / "elsewhere"))
        self.assertEqual(code, 1)
        self.assertIn("data/private", stdout)

    def test_refuses_predictions_with_a_missing_pair(self) -> None:
        rows = self.labeled_pred.read_text(encoding="utf-8").splitlines()[:-1]
        self.labeled_pred.write_text("\n".join(rows) + "\n", encoding="utf-8")
        log = json.loads(self.train_log.read_text(encoding="utf-8"))
        log["outputs"][self.labeled_pred.name]["sha256"] = _sha(self.labeled_pred)
        self.train_log.write_text(json.dumps(log), encoding="utf-8")
        code, stdout = self._main()
        self.assertEqual(code, 1)
        self.assertIn("缺 1 对", stdout)

    def test_refuses_an_unofficial_strong_run(self) -> None:
        manifest = json.loads((self.dev_run / "manifest.json").read_text(encoding="utf-8"))
        manifest["official"] = False
        (self.dev_run / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        code, stdout = self._main()
        self.assertEqual(code, 1)
        self.assertIn("不是正式运行", stdout)


if __name__ == "__main__":
    unittest.main()
