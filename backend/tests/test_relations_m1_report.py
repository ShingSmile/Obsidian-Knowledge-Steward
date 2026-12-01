"""Tests for T10: eval/relations/m1_report.py (merged M1 baseline report).

``m1_report.py`` is a CLI script (not a package module), loaded with
importlib like ``test_relations_hard_set.py`` loads ``build_hard_set.py``.
Every fixture is made up here; nothing is read from ``data/private/``.

Fixture (v2, one judging run per system, hand-tallied below):

  dev : A/s1 p1 gold merge, p2 gold merge, p3 gold none
        B/s1 p4 gold link,  p5 gold supersede
  test: C/s1 p6 gold none,  p7 gold link

  A1: p1 merge  p2 none  p3 none       p4 none p5 none                p6 merge p7 link
  A2: p1 none   p2 none  p3 supersede  p4 link p5 supersede           p6 none  p7 none
  B : p1 merge  p2 link  p3 none       p4 link p5 [failed, supersede] p6 none  p7 [no row]

  all-split facts: 7 pairs, 3 new sections, 3 notes, N_l3=3 (p1 p2 p5),
  rule floor 1/3 (A/s1 has two gold merges); test: N_l3=0, floor 0/0.

  A1 all: harmful pairs 1/7 (p6), sections 1/3 (C/s1); merge proposals 1/2;
          merge_miss 1/2 (p2), supersede_miss 1/1, l3_section_miss 1/2 (B/s1),
          link_miss 1/2 (p4), miss_rate 3/4 (p2 p4 p5 wrong among p2 p3 p4 p5).
          off-diagonal: merge->none 1, supersede->none 1, link->none 1, none->merge 1.
  A2 all: harmful 1/7 (p3), sections 1/3 (A/s1); merge proposals 0/0;
          supersede proposals 1/2; l3_section_miss 1/2 (A/s1).
          off-diagonal: merge->none 2 (p1 p2), none->supersede 1, link->none 1.
  B  all: harmful 0/7; failed 1 (dev), missing 1 (test); l3_section_miss 1/2 (B/s1);
          link_miss 1/2 (p7); miss_rate 2/4.
          off-diagonal: merge->link 1, supersede->none 1, link->none 1.

  B ledger (input 1/token, output 2/token): A 100in/50out, B 50/40, C 30/30
    -> tokens 300, cost 420, judged sections 3 -> 100 tokens, 140 per section;
    factor 2.5 -> 250.0 tokens per note, cost_100 = 100*2.5*140 = 35000.0
"""
from __future__ import annotations

import contextlib
from datetime import datetime, timezone
import hashlib
import importlib.util
import io
import json
from pathlib import Path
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
from app.relations.scoring import build_report_payload, score_run
from app.relations.stats import clopper_pearson_upper

_ROOT = Path(__file__).resolve().parents[2]
_CLI_PATH = _ROOT / "eval" / "relations" / "m1_report.py"


def _load(path: Path, name: str):  # noqa: ANN202
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"unable to load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


m1 = _load(_CLI_PATH, "m1_report_under_test")

_SECRETS = ("SECRET_TITLE_MARKER", "SECRET/PATH/marker.md", "SECRET_BODY_MARKER", "SECRET_SOURCE_DIR")
_SOURCE_SHA = "ab" * 32
_PRICES: dict[str, object] = {
    "version": "test-prices",
    "currency": "CNY",
    "models": {
        "m1": {"input_per_mtok": 1_000_000, "cached_input_per_mtok": 500_000, "output_per_mtok": 2_000_000},
    },
}


def _now() -> datetime:
    return datetime(2026, 12, 1, 0, 0, 0, tzinfo=timezone.utc)


def _note(key: str) -> NoteVersion:
    return NoteVersion(
        note_key=key,
        path=f"SECRET/PATH/marker.md#{key}",
        title=f"SECRET_TITLE_MARKER {key}",
        commit="c" * 40,
        first_add_time=_now(),
        folder="folder",
        content="SECRET_BODY_MARKER",
        char_count=18,
    )


def _section(section_id: str) -> SectionRef:
    return SectionRef(
        section_id=section_id, heading_path="H1", start_line=1, end_line=2,
        text="SECRET_BODY_MARKER", char_count=18,
    )


def _pair(pair_id: str, *, split: str, note_key: str, section_id: str) -> CandidatePair:
    return CandidatePair(
        pair_id=pair_id,
        dataset_version="replay-v2",
        split=split,  # type: ignore[arg-type]
        snapshot_commit="c" * 40,
        new_note=_note(note_key),
        candidate=_note(f"{note_key}-cand"),
        new_section=_section(section_id),
        candidate_section=_section("c1"),
        recall=RecallInfo(fused_rank=1, fused_score=0.5),
        materials=Materials(new_note_text="x", new_note_truncated=False, candidate_summary="y"),
    )


def _label(pair_id: str, label: Relation) -> LabelRecord:
    return LabelRecord(
        pair_id=pair_id, annotator="primary", label=label, sure=True,
        guideline_version="v1", tool_version="v1", labeled_at=_now(),
    )


def _judgment(pair_id: str, *, note_key: str, relation: Relation, run_id: str, system: str,
              status: str = "ok") -> PairJudgment:
    return PairJudgment(
        run_id=run_id, system=system,  # type: ignore[arg-type]
        pair_id=pair_id, new_note_key=note_key, relation=relation, status=status,  # type: ignore[arg-type]
    )


def _usage(*, run_id: str, note_key: str, input_tokens: int, output_tokens: int) -> UsageRecord:
    return UsageRecord(
        call_id=f"call-{note_key}", run_id=run_id, system="B", kind="chat", new_note_key=note_key,
        provider="test-provider", model="m1", prompt_version="b_test",
        input_tokens=input_tokens, output_tokens=output_tokens, latency_ms=1, status="ok",
        started_at=_now(),
    )


def _manifest(run_id: str, *, git_dirty: bool = False) -> RunManifest:
    return RunManifest(run_id=run_id, argv=["x"], started_at=_now(), git_commit="c" * 40, git_dirty=git_dirty)


_LAYOUT = [  # pair_id, split, note, section, gold
    ("p1", "dev", "A", "s1", Relation.MERGE),
    ("p2", "dev", "A", "s1", Relation.MERGE),
    ("p3", "dev", "A", "s1", Relation.NONE),
    ("p4", "dev", "B", "s1", Relation.LINK),
    ("p5", "dev", "B", "s1", Relation.SUPERSEDE),
    ("p6", "test", "C", "s1", Relation.NONE),
    ("p7", "test", "C", "s1", Relation.LINK),
]
M, S, L, N = Relation.MERGE, Relation.SUPERSEDE, Relation.LINK, Relation.NONE
_PREDICTIONS = {  # pair_id -> (relation, status); absent pair_id = no judgment row
    "A1": {"p1": (M, "ok"), "p2": (N, "ok"), "p3": (N, "ok"), "p4": (N, "ok"), "p5": (N, "ok"),
           "p6": (M, "ok"), "p7": (L, "ok")},
    "A2": {"p1": (N, "ok"), "p2": (N, "ok"), "p3": (S, "ok"), "p4": (L, "ok"), "p5": (S, "ok"),
           "p6": (N, "ok"), "p7": (N, "ok")},
    "B": {"p1": (M, "ok"), "p2": (L, "ok"), "p3": (N, "ok"), "p4": (L, "ok"), "p5": (S, "failed"),
          "p6": (N, "ok")},
}


def _metrics(system: str) -> dict[str, object]:
    pairs = [_pair(pid, split=split, note_key=note, section_id=sec) for pid, split, note, sec, _g in _LAYOUT]
    labels = [_label(pid, gold) for pid, _sp, _n, _s, gold in _LAYOUT]
    note_of = {pid: note for pid, _sp, note, _s, _g in _LAYOUT}
    run_id = f"{system}-run"
    judgments = [
        _judgment(pid, note_key=note_of[pid], relation=rel, run_id=run_id, system=system, status=status)
        for pid, (rel, status) in _PREDICTIONS[system].items()
    ]
    ledger: list[UsageRecord] = []
    if system == "B":
        ledger = [
            _usage(run_id=run_id, note_key="A", input_tokens=100, output_tokens=50),
            _usage(run_id=run_id, note_key="B", input_tokens=50, output_tokens=40),
            _usage(run_id=run_id, note_key="C", input_tokens=30, output_tokens=30),
        ]
    return score_run(pairs, labels, judgments, ledger, _PRICES)


def _result(system: str, *, scoring_run_id: str | None = None, scored_dirty: bool = False,
            scoring_dirty: bool = False, pairs_hash: str = "ph", metrics: dict | None = None) -> dict:
    payload = build_report_payload(
        metrics if metrics is not None else _metrics(system),
        scored_manifest=_manifest(f"{system}-run", git_dirty=scored_dirty),
        scoring_manifest=_manifest(scoring_run_id or f"score-{system}", git_dirty=scoring_dirty),
        pairs_hash=pairs_hash,
        labels_hash="lh",
        price_version="test-prices",
        sections_per_note=2.5,
        sections_per_note_source=f"/SECRET_SOURCE_DIR/pairs_stats.json（sha256={_SOURCE_SHA}）",
        eligible_sections_per_note=2.0,
    )
    # what score.py writes and m1_report reads back
    return json.loads(json.dumps(payload, ensure_ascii=False, indent=2))


def _results(*, scoring_run_id: str | None = None, **kw) -> dict[str, dict]:
    """One result per system; ``scoring_run_id`` (if given) is a prefix, so
    the three scoring runs stay distinct as in a real batch."""
    return {
        system: _result(system, scoring_run_id=f"{scoring_run_id}-{system}" if scoring_run_id else None, **kw)
        for system in ("A1", "A2", "B")
    }


def _split_section(markdown: str, heading: str, split_title: str) -> list[str]:
    """Lines of the ``### split_title`` block under ``## heading``."""
    lines = markdown.splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith(f"## {heading}"))
    block_start = next(i for i in range(start, len(lines)) if lines[i] == f"### {split_title}")
    out = []
    for line in lines[block_start + 1:]:
        if line.startswith("#"):
            break
        out.append(line)
    return out


def _row_cells(lines: list[str], label_prefix: str) -> list[str]:
    row = next(line for line in lines if line.startswith(f"| {label_prefix}"))
    return [cell.strip() for cell in row.strip("|").split("|")][1:]


class MetricsSha256Tests(unittest.TestCase):
    def test_hash_ignores_scoring_run_ids_and_timestamps(self) -> None:
        first = _results(scoring_run_id="score-20261201-000000-aaaaaaa")
        second = _results(scoring_run_id="score-20261201-111111-bbbbbbb")
        for system in first:
            second[system]["generated_at"] = "2099-01-01T00:00:00+00:00"
        self.assertEqual(m1.metrics_sha256(first), m1.metrics_sha256(second))

    def test_hash_follows_the_documented_recipe(self) -> None:
        results = _results()
        expected = hashlib.sha256(
            json.dumps(
                {name: results[name]["metrics"] for name in ("A1", "A2", "B")},
                sort_keys=True, ensure_ascii=False, separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()
        self.assertEqual(m1.metrics_sha256(results), expected)
        # insertion order of systems does not matter
        reordered = {name: results[name] for name in ("B", "A2", "A1")}
        self.assertEqual(m1.metrics_sha256(reordered), expected)

    def test_hash_changes_when_a_metric_changes(self) -> None:
        results = _results()
        before = m1.metrics_sha256(results)
        results["B"]["metrics"]["by_split"]["all"]["failed_judgment_count"] += 1
        self.assertNotEqual(m1.metrics_sha256(results), before)


class BuildSummaryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.summary = m1.build_m1_summary(_results(), currency="CNY")

    def test_dataset_facts_and_rule_floor(self) -> None:
        self.assertEqual(self.summary["dataset"]["all"], {
            "n_pairs": 7, "n_labeled": 7, "n_unlabeled": 0, "new_section_count": 3, "new_note_count": 3,
            "n_sections_labeled": 3, "n_l3": 3, "l3_pair_floor": {"k": 1, "n": 3},
        })
        self.assertEqual(self.summary["dataset"]["test"]["l3_pair_floor"], {"k": 0, "n": 0})
        self.assertEqual(self.summary["dataset"]["dev"]["n_l3"], 3)

    def test_main_table_a1_all(self) -> None:
        row = self.summary["main_table"]["A1"]["all"]
        self.assertEqual(row["harmful_by_new_section"], {"k": 1, "n": 3, "upper95": clopper_pearson_upper(1, 3)})
        self.assertEqual((row["harmful_by_pair"]["k"], row["harmful_by_pair"]["n"]), (1, 7))
        self.assertEqual(row["merge_proposal_precision"], {"k": 1, "n": 2})
        self.assertEqual(row["supersede_proposal_precision"], {"k": 0, "n": 0})
        self.assertEqual(row["merge_miss"], {"k": 1, "n": 2})
        self.assertEqual(row["supersede_miss"], {"k": 1, "n": 1})
        self.assertEqual(row["l3_section_miss"], {"k": 1, "n": 2})
        self.assertEqual(row["link_miss"], {"k": 1, "n": 2})
        self.assertEqual(row["miss_rate"], {"k": 3, "n": 4})
        self.assertEqual((row["failed_judgment_count"], row["missing_judgment_count"]), (0, 0))

    def test_main_table_a2_and_b(self) -> None:
        a2 = self.summary["main_table"]["A2"]["all"]
        self.assertEqual((a2["harmful_by_new_section"]["k"], a2["harmful_by_new_section"]["n"]), (1, 3))
        self.assertEqual(a2["supersede_proposal_precision"], {"k": 1, "n": 2})
        self.assertEqual(a2["l3_section_miss"], {"k": 1, "n": 2})
        b = self.summary["main_table"]["B"]
        self.assertEqual(b["all"]["harmful_by_pair"]["k"], 0)
        self.assertEqual(b["dev"]["failed_judgment_count"], 1)
        self.assertEqual(b["test"]["missing_judgment_count"], 1)
        self.assertEqual(b["all"]["l3_section_miss"], {"k": 1, "n": 2})
        self.assertEqual(b["all"]["link_miss"], {"k": 1, "n": 2})
        self.assertEqual(b["all"]["miss_rate"], {"k": 2, "n": 4})

    def test_error_distribution_off_diagonal_only(self) -> None:
        a1 = self.summary["error_distribution"]["A1"]["all"]
        self.assertEqual(len(a1), 12)
        self.assertNotIn("merge->merge", a1)
        self.assertEqual({cell: n for cell, n in a1.items() if n}, {
            "merge->none": 1, "supersede->none": 1, "link->none": 1, "none->merge": 1,
        })
        b = self.summary["error_distribution"]["B"]["all"]
        self.assertEqual({cell: n for cell, n in b.items() if n}, {
            "merge->link": 1, "supersede->none": 1, "link->none": 1,
        })
        self.assertEqual(set(self.summary["harmful_cells"]), {
            "merge->supersede", "supersede->merge", "link->merge", "link->supersede",
            "none->merge", "none->supersede",
        })

    def test_cost_rows(self) -> None:
        b = self.summary["cost"]["B"]
        self.assertEqual(b["judged_new_section_count"], 3)
        self.assertEqual(b["token_mean_per_section"], 100.0)
        self.assertEqual(b["token_mean_per_note_scaled"], 250.0)
        self.assertEqual(b["cost_mean_per_section"], 140.0)
        self.assertEqual(b["cost_per_100_notes_folded"], 35000.0)
        self.assertEqual((b["chat_failed"], b["chat_total"], b["unpriced_call_count"]), (0, 3, 0))
        self.assertEqual(b["model_versions"], [{"model": "m1", "prompt_version": "b_test"}])
        for system in ("A1", "A2"):
            row = self.summary["cost"][system]
            self.assertEqual(row["token_mean_per_section"], 0.0)
            self.assertEqual(row["token_mean_per_note_scaled"], 0.0)
            self.assertEqual(row["cost_per_100_notes_folded"], 0.0)
            self.assertEqual((row["chat_failed"], row["chat_total"], row["unpriced_call_count"]), (0, 0, 0))
            self.assertEqual(row["model_versions"], [])

    def test_header_fields(self) -> None:
        self.assertTrue(self.summary["official"])
        self.assertEqual(self.summary["systems"], ["A1", "A2", "B"])
        self.assertEqual(self.summary["runs"]["B"]["scored_run_id"], "B-run")
        self.assertEqual(self.summary["runs"]["B"]["scoring_run_id"], "score-B")
        self.assertEqual(self.summary["sections_per_note"], 2.5)
        self.assertEqual(self.summary["eligible_sections_per_note"], 2.0)
        self.assertEqual(self.summary["sections_per_note_source_sha256"], _SOURCE_SHA)
        self.assertEqual(self.summary["price_version"], "test-prices")
        self.assertEqual(self.summary["currency"], "CNY")
        self.assertNotIn("generated_at", self.summary)

    def test_any_non_official_run_makes_summary_non_official(self) -> None:
        for kw in ({"scored_dirty": True}, {"scoring_dirty": True}):
            results = _results()
            results["A2"] = _result("A2", **kw)
            self.assertFalse(m1.build_m1_summary(results)["official"])

    def test_mismatched_inputs_are_refused(self) -> None:
        results = _results()
        results["B"] = _result("B", pairs_hash="other")
        with self.assertRaises(ValueError):
            m1.build_m1_summary(results)

    def test_duplicate_scoring_run_ids_are_refused(self) -> None:
        results = _results()
        results["A2"] = _result("A2", scoring_run_id="score-A1")
        with self.assertRaises(ValueError):
            m1.build_m1_summary(results)

    def test_result_without_t10_keys_is_refused(self) -> None:
        results = _results()
        del results["A1"]["metrics"]["by_split"]["dev"]["miss"]["l3_section_miss"]
        with self.assertRaises(ValueError):
            m1.build_m1_summary(results)

    def test_v1_result_is_refused(self) -> None:
        results = _results()
        del results["A1"]["metrics"]["dataset_version"]
        with self.assertRaises(ValueError):
            m1.build_m1_summary(results)


class RenderReportTests(unittest.TestCase):
    def setUp(self) -> None:
        self.summary = m1.build_m1_summary(_results(), currency="CNY")
        self.markdown = m1.render_m1_report_markdown(self.summary)

    def test_banner_only_when_not_official(self) -> None:
        self.assertTrue(self.markdown.startswith("# M1 基线评分合并报表"))
        self.assertNotIn("非正式", self.markdown)
        results = _results()
        results["B"] = _result("B", scoring_dirty=True)
        dirty = m1.render_m1_report_markdown(m1.build_m1_summary(results))
        self.assertTrue(dirty.splitlines()[0].startswith("非正式"))

    def test_header_lists_all_six_runs_and_hashes(self) -> None:
        for text in ("A1-run", "A2-run", "B-run", "score-A1", "score-A2", "score-B", "`ph`", "`lh`",
                     "test-prices", "2.5", _SOURCE_SHA, self.summary["metrics_sha256"]):
            self.assertIn(text, self.markdown)

    def test_main_table_cells(self) -> None:
        all_lines = _split_section(self.markdown, "表一", "全量")
        self.assertEqual(_row_cells(all_lines, "误改·按新章节 k/n"), ["1/3（33.3%）", "1/3（33.3%）", "0/3（0.0%）"])
        self.assertEqual(
            _row_cells(all_lines, "误改·按新章节 单侧95%上限"),
            [f"{clopper_pearson_upper(k, 3) * 100:.2f}%" for k in (1, 1, 0)],
        )
        self.assertEqual(_row_cells(all_lines, "漏判·合并/取代（按新章节）"), ["1/2（50.0%）"] * 3)
        self.assertEqual(_row_cells(all_lines, "失败判断数"), ["0", "0", "1"])
        self.assertEqual(_row_cells(all_lines, "缺失判断数"), ["0", "0", "1"])

    def test_zero_denominator_is_written_as_0_over_0(self) -> None:
        test_lines = _split_section(self.markdown, "表一", "test")
        self.assertEqual(_row_cells(test_lines, "漏判·合并（按对"), ["0/0", "0/0", "0/0"])
        self.assertEqual(_row_cells(test_lines, "漏判·合并/取代（按新章节）"), ["0/0", "0/0", "0/0"])
        all_lines = _split_section(self.markdown, "表一", "全量")
        self.assertEqual(_row_cells(all_lines, "合并提案提对")[1], "0/0")

    def test_error_distribution_table(self) -> None:
        lines = _split_section(self.markdown, "表二", "全量")
        self.assertEqual(_row_cells(lines, "none → merge"), ["是", "1", "0", "0"])
        self.assertEqual(_row_cells(lines, "none → supersede"), ["是", "0", "1", "0"])
        self.assertEqual(_row_cells(lines, "merge → none"), ["", "1", "2", "0"])
        self.assertEqual(_row_cells(lines, "merge → link"), ["", "0", "0", "1"])
        self.assertEqual(_row_cells(lines, "合计（非对角）"), ["", "4", "4", "3"])
        self.assertEqual(_row_cells(lines, "其中算误改"), ["是", "1", "1", "0"])
        self.assertEqual(sum(1 for line in lines if " → " in line and not line.startswith("| 金标")), 12)

    def test_cost_table(self) -> None:
        lines = self.markdown.splitlines()
        b_row = next(line for line in lines if line.startswith("| B | m1@b_test"))
        cells = [cell.strip() for cell in b_row.strip("|").split("|")]
        self.assertEqual(cells[2:], ["3", "100.0", "250.0", "140.0", "35000.0", "0/3", "0"])
        a1_row = next(line for line in lines if line.startswith("| A1 | 无模型调用"))
        cells = [cell.strip() for cell in a1_row.strip("|").split("|")]
        self.assertEqual(cells[3:], ["0.0", "0.0", "0.0", "0.0", "0/0", "0"])
        self.assertIn("向量化 token：不全，不报", self.markdown)

    def test_no_titles_paths_or_bodies_anywhere(self) -> None:
        serialized = json.dumps(self.summary, ensure_ascii=False)
        for secret in _SECRETS:
            self.assertNotIn(secret, self.markdown)
            self.assertNotIn(secret, serialized)


class CliTests(unittest.TestCase):
    def _write_results(self, base: Path, **kw) -> list[str]:
        args = []
        for system, result in _results(**kw).items():
            score_dir = base / f"{system}-run"
            score_dir.mkdir(parents=True)
            (score_dir / "report.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
            args += ["--score", f"{system}={score_dir}"]
        return args

    def _run(self, argv: list[str]) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = m1.main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_cli_writes_outputs_and_prints_hash(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            prices_path = base / "prices.json"
            prices_path.write_text(json.dumps(_PRICES), encoding="utf-8")
            args = self._write_results(base) + ["--out", str(base), "--prices", str(prices_path)]
            code, stdout, stderr = self._run(args)
            self.assertEqual(code, 0, stderr)
            summary = json.loads((base / "m1-baseline-summary.json").read_text(encoding="utf-8"))
            self.assertIn(f"metrics_sha256={summary['metrics_sha256']}", stdout)
            self.assertEqual(summary["currency"], "CNY")
            self.assertEqual(len(summary["runs"]["A1"]["report_json_sha256"]), 64)
            report = (base / "report.md").read_text(encoding="utf-8")
            self.assertTrue(report.startswith("# M1"))
            for secret in _SECRETS:
                self.assertNotIn(secret, stdout)
            # a second run into the same --out refuses to overwrite
            code, _stdout, stderr = self._run(args)
            self.assertEqual(code, 1)
            self.assertIn("拒绝覆盖", stderr)

    def test_cli_hash_is_stable_across_rescoring(self) -> None:
        hashes = []
        for scoring_id in ("score-x", "score-y"):
            with tempfile.TemporaryDirectory() as tmp:
                base = Path(tmp)
                code, stdout, stderr = self._run(
                    self._write_results(base, scoring_run_id=scoring_id) + ["--out", str(base / "out")]
                )
                self.assertEqual(code, 0, stderr)
                hashes.append(next(line for line in stdout.splitlines() if line.startswith("metrics_sha256=")))
        self.assertEqual(hashes[0], hashes[1])

    def test_cli_rejects_price_version_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            prices_path = base / "prices.json"
            prices_path.write_text(json.dumps({**_PRICES, "version": "other"}), encoding="utf-8")
            code, _stdout, stderr = self._run(
                self._write_results(base) + ["--out", str(base / "out"), "--prices", str(prices_path)]
            )
            self.assertEqual(code, 1)
            self.assertIn("price_version", stderr)


if __name__ == "__main__":
    unittest.main()
