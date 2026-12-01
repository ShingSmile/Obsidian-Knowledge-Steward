"""Tests for T09: per-run scoring and inter-annotator agreement
(backend/app/relations/scoring.py, backend/app/relations/agreement.py).

Every fixture below is constructed in this file (task card: "全部用测试里
构造的夹具"); no real pairs/labels/judgments exist yet and none are read
from disk here. See each TestCase's docstring for the hand arithmetic.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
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
from app.relations.agreement import agreement, render_agreement_markdown
from app.relations.scoring import (
    build_report_payload,
    build_summary,
    render_score_report_markdown,
    score_run,
)
from app.relations.stats import clopper_pearson_upper

_EMPTY_PRICES: dict[str, object] = {"version": "test", "currency": "CNY", "models": {}}


def _now() -> datetime:
    return datetime(2026, 11, 27, 0, 0, 0, tzinfo=timezone.utc)


def _note(key: str, *, title: str = "t", path: str = "p.md", content: str = "c") -> NoteVersion:
    return NoteVersion(
        note_key=key,
        path=path,
        title=title,
        commit="c" * 40,
        first_add_time=_now(),
        folder="folder",
        content=content,
        char_count=len(content),
    )


def _pair(pair_id: str, *, split: str = "dev", note_key: str) -> CandidatePair:
    return CandidatePair(
        pair_id=pair_id,
        dataset_version="replay-v1",
        split=split,  # type: ignore[arg-type]
        snapshot_commit="c" * 40,
        new_note=_note(note_key),
        candidate=_note(f"{note_key}-cand"),
        recall=RecallInfo(fused_rank=1, fused_score=0.5),
        materials=Materials(new_note_text="x", new_note_truncated=False, candidate_summary="y"),
    )


def _label(
    pair_id: str,
    *,
    annotator: str = "primary",
    label: Relation,
    labeled_at: datetime | None = None,
    note: str | None = None,
) -> LabelRecord:
    return LabelRecord(
        pair_id=pair_id,
        annotator=annotator,  # type: ignore[arg-type]
        label=label,
        sure=True,
        note=note,
        guideline_version="v1",
        tool_version="v1",
        labeled_at=labeled_at or _now(),
    )


def _judgment(
    pair_id: str,
    *,
    new_note_key: str,
    relation: Relation,
    status: str = "ok",
    run_id: str = "r1",
    system: str = "B",
) -> PairJudgment:
    return PairJudgment(
        run_id=run_id,
        system=system,  # type: ignore[arg-type]
        pair_id=pair_id,
        new_note_key=new_note_key,
        relation=relation,
        status=status,  # type: ignore[arg-type]
    )


def _usage(
    *,
    run_id: str = "r1",
    system: str = "B",
    kind: str = "chat",
    new_note_key: str | None,
    model: str = "m1",
    prompt_version: str | None = "v1",
    input_tokens: int = 0,
    cached_input_tokens: int = 0,
    output_tokens: int = 0,
    status: str = "ok",
) -> UsageRecord:
    return UsageRecord(
        call_id=f"call-{id(object())}",
        run_id=run_id,
        system=system,  # type: ignore[arg-type]
        kind=kind,  # type: ignore[arg-type]
        new_note_key=new_note_key,
        provider="test-provider",
        model=model,
        prompt_version=prompt_version,
        input_tokens=input_tokens,
        cached_input_tokens=cached_input_tokens,
        output_tokens=output_tokens,
        latency_ms=1,
        status=status,  # type: ignore[arg-type]
        started_at=_now(),
    )


def _manifest(*, run_id: str = "r1", git_dirty: bool = False) -> RunManifest:
    return RunManifest(
        run_id=run_id,
        argv=["score.py"],
        started_at=_now(),
        git_commit="c" * 40,
        git_dirty=git_dirty,
    )


_FLAT_PRICE_TABLE: dict[str, object] = {
    "version": "test",
    "currency": "CNY",
    "models": {
        "m1": {
            "input_per_mtok": 1_000_000,
            "cached_input_per_mtok": 500_000,
            "output_per_mtok": 2_000_000,
            "source_url": None,
            "checked_at": None,
        },
        "embed-model": {
            "input_per_mtok": 1_000_000,
            "cached_input_per_mtok": 500_000,
            "output_per_mtok": 2_000_000,
            "source_url": None,
            "checked_at": None,
        },
    },
}


class ScoreRunHandCalculatedTests(unittest.TestCase):
    """Acceptance point 3: a hand-calculated fixture containing exactly the
    three named cases (合并判成取代、取代判成互链、失败判断) plus a few more
    for thoroughness, all on one split ("dev") so "all" == "dev" exactly and
    "test" is the empty-subset case.

    Pairs (pair_id: note, gold -> predicted):
      p1: noteA, MERGE -> SUPERSEDE        (合并判成取代: harmful)
      p2: noteA, NONE  -> NONE             (correct)
      p3: noteB, SUPERSEDE -> LINK         (取代判成互链: supersede_miss, NOT harmful)
      p4: noteB, LINK -> [failed judgment] (失败判断: scored as NONE; link_miss)
      p5: noteC, MERGE -> MERGE            (correct merge proposal)
      p6: noteD, SUPERSEDE -> SUPERSEDE    (correct supersede proposal)
      p7: noteD, LINK -> LINK              (correct)
      p8: noteE, LINK -> [no judgment row] (scored as NONE; link_miss)
      p9: noteF, NONE -> MERGE             (harmful: none-called-merge)
      p10: noteG, LINK -> NONE             (ordinary wrong guess; link_miss)
      p11: noteH, [no gold label at all]   (unlabeled; excluded everywhere)
      p12: noteI, SUPERSEDE -> MERGE       (取代判成合并: harmful)

    Confusion matrix (gold row x predicted col), hand-tallied:
                MERGE SUPERSEDE LINK NONE | row total
      MERGE        1      1      0    0  |  2
      SUPERSEDE    1      1      1    0  |  3
      LINK         0      0      1    3  |  4
      NONE         1      0      0    1  |  2
    n_labeled = 11 (p11 excluded), n_unlabeled = 1.

    Harmful (predicted in {merge,supersede} and != gold): p1, p9, p12 -> k=3, n=11.
    Distinct notes among the 11 labeled rows: A,B,C,D,E,F,G,I = 8 -> per_100 = 3/8*100 = 37.5.
    merge_proposals (predicted=MERGE): p5(correct),p9(wrong),p12(wrong) -> 1/3.
    supersede_proposals (predicted=SUPERSEDE): p1(wrong),p6(correct) -> 1/2.
    link_miss: gold=LINK row total=4, predicted=NONE within it (p4,p8,p10)=3 -> 3/4.
    supersede_miss: gold=SUPERSEDE row total=3, correct(SUPERSEDE,SUPERSEDE)=1 -> miss=2/3.
    miss_rate: predicted=NONE column total=4 (p2,p4,p8,p10), of which gold=NONE is p2 only
      -> wrong=3/4.
    """

    def setUp(self) -> None:
        self.pairs = [
            _pair("p1", note_key="noteA"),
            _pair("p2", note_key="noteA"),
            _pair("p3", note_key="noteB"),
            _pair("p4", note_key="noteB"),
            _pair("p5", note_key="noteC"),
            _pair("p6", note_key="noteD"),
            _pair("p7", note_key="noteD"),
            _pair("p8", note_key="noteE"),
            _pair("p9", note_key="noteF"),
            _pair("p10", note_key="noteG"),
            _pair("p11", note_key="noteH"),
            _pair("p12", note_key="noteI"),
        ]
        self.labels = [
            _label("p1", label=Relation.MERGE),
            _label("p2", label=Relation.NONE),
            _label("p3", label=Relation.SUPERSEDE),
            _label("p4", label=Relation.LINK),
            _label("p5", label=Relation.MERGE),
            _label("p6", label=Relation.SUPERSEDE),
            _label("p7", label=Relation.LINK),
            _label("p8", label=Relation.LINK),
            _label("p9", label=Relation.NONE),
            _label("p10", label=Relation.LINK),
            # p11: deliberately no label at all.
            _label("p12", label=Relation.SUPERSEDE),
        ]
        self.judgments = [
            _judgment("p1", new_note_key="noteA", relation=Relation.SUPERSEDE),
            _judgment("p2", new_note_key="noteA", relation=Relation.NONE),
            _judgment("p3", new_note_key="noteB", relation=Relation.LINK),
            _judgment("p4", new_note_key="noteB", relation=Relation.LINK, status="failed"),
            _judgment("p5", new_note_key="noteC", relation=Relation.MERGE),
            _judgment("p6", new_note_key="noteD", relation=Relation.SUPERSEDE),
            _judgment("p7", new_note_key="noteD", relation=Relation.LINK),
            # p8: deliberately no judgment row at all.
            _judgment("p9", new_note_key="noteF", relation=Relation.MERGE),
            _judgment("p10", new_note_key="noteG", relation=Relation.NONE),
            _judgment("p11", new_note_key="noteH", relation=Relation.LINK),
            _judgment("p12", new_note_key="noteI", relation=Relation.MERGE),
        ]
        self.metrics = score_run(self.pairs, self.labels, self.judgments, [], _EMPTY_PRICES)

    def test_n_pairs_and_unlabeled_count(self) -> None:
        self.assertEqual(self.metrics["n_pairs"], 12)
        all_split = self.metrics["by_split"]["all"]
        self.assertEqual(all_split["n_pairs"], 12)
        self.assertEqual(all_split["n_labeled"], 11)
        self.assertEqual(all_split["n_unlabeled"], 1)
        self.assertEqual(all_split["unlabeled_label"], "未标注对数")

    def test_missing_and_failed_judgment_counts_are_tracked_separately(self) -> None:
        all_split = self.metrics["by_split"]["all"]
        self.assertEqual(all_split["failed_judgment_count"], 1)  # p4
        self.assertEqual(all_split["missing_judgment_count"], 1)  # p8

    def test_confusion_matrix_matches_hand_tally(self) -> None:
        confusion = self.metrics["by_split"]["all"]["confusion_matrix"]
        self.assertEqual(
            confusion["merge"], {"merge": 1, "supersede": 1, "link": 0, "none": 0}
        )
        self.assertEqual(
            confusion["supersede"], {"merge": 1, "supersede": 1, "link": 1, "none": 0}
        )
        self.assertEqual(
            confusion["link"], {"merge": 0, "supersede": 0, "link": 1, "none": 3}
        )
        self.assertEqual(
            confusion["none"], {"merge": 1, "supersede": 0, "link": 0, "none": 1}
        )

    def test_harmful_error_k_and_n_and_upper95(self) -> None:
        harmful = self.metrics["by_split"]["all"]["harmful_error"]
        self.assertEqual(harmful["k"], 3)
        self.assertEqual(harmful["n"], 11)
        self.assertEqual(harmful["rate"], round(3 / 11, 4))
        self.assertEqual(harmful["upper95"], clopper_pearson_upper(3, 11))

    def test_harmful_error_per_100_new_notes(self) -> None:
        harmful = self.metrics["by_split"]["all"]["harmful_error"]
        self.assertEqual(harmful["new_note_count"], 8)
        self.assertEqual(harmful["per_100_new_notes"], 37.5)

    def test_merge_and_supersede_proposal_accuracy(self) -> None:
        harmful = self.metrics["by_split"]["all"]["harmful_error"]
        self.assertEqual(harmful["merge_proposal_accuracy"], {"k": 1, "n": 3, "rate": round(1 / 3, 4)})
        self.assertEqual(harmful["supersede_proposal_accuracy"], {"k": 1, "n": 2, "rate": 0.5})

    def test_miss_rates(self) -> None:
        miss = self.metrics["by_split"]["all"]["miss"]
        self.assertEqual(miss["link_miss"], {"k": 3, "n": 4, "rate": 0.75})
        self.assertEqual(miss["supersede_miss"], {"k": 2, "n": 3, "rate": round(2 / 3, 4)})
        self.assertEqual(miss["miss_rate"], {"k": 3, "n": 4, "rate": 0.75})

    def test_precision_recall_for_every_relation(self) -> None:
        pr = self.metrics["by_split"]["all"]["precision_recall"]
        self.assertEqual(pr["merge"]["precision"], {"k": 1, "n": 3, "rate": round(1 / 3, 4)})
        self.assertEqual(pr["merge"]["recall"], {"k": 1, "n": 2, "rate": 0.5})
        self.assertEqual(pr["supersede"]["precision"], {"k": 1, "n": 2, "rate": 0.5})
        self.assertEqual(pr["supersede"]["recall"], {"k": 1, "n": 3, "rate": round(1 / 3, 4)})
        self.assertEqual(pr["link"]["precision"], {"k": 1, "n": 2, "rate": 0.5})
        self.assertEqual(pr["link"]["recall"], {"k": 1, "n": 4, "rate": 0.25})
        self.assertEqual(pr["none"]["precision"], {"k": 1, "n": 4, "rate": 0.25})
        self.assertEqual(pr["none"]["recall"], {"k": 1, "n": 2, "rate": 0.5})

    def test_all_split_equals_dev_split_since_every_pair_is_dev(self) -> None:
        self.assertEqual(self.metrics["by_split"]["all"], self.metrics["by_split"]["dev"])

    def test_test_split_is_the_empty_subset_with_upper95_none(self) -> None:
        test_split = self.metrics["by_split"]["test"]
        self.assertEqual(test_split["n_pairs"], 0)
        self.assertEqual(test_split["n_labeled"], 0)
        self.assertIsNone(test_split["harmful_error"]["upper95"])
        self.assertEqual(test_split["harmful_error"], {
            "k": 0,
            "n": 0,
            "rate": None,
            "upper95": None,
            "new_note_count": 0,
            "per_100_new_notes": 0.0,
            "merge_proposal_accuracy": {"k": 0, "n": 0, "rate": None},
            "supersede_proposal_accuracy": {"k": 0, "n": 0, "rate": None},
        })


class ScoreRunSplitPartitionTests(unittest.TestCase):
    """A separate, deliberately small fixture that only exercises dev/test
    partitioning (kept apart from the big hand-calculated fixture above so
    an arithmetic mistake in one does not mask a bug in the other).

    dev: d1 (LINK->LINK, correct), d2 (MERGE->MERGE, correct)
    test: t1 (NONE->NONE, correct), t2 (SUPERSEDE->LINK, supersede_miss, not harmful)
    """

    def setUp(self) -> None:
        self.pairs = [
            _pair("d1", split="dev", note_key="nX"),
            _pair("d2", split="dev", note_key="nX"),
            _pair("t1", split="test", note_key="nY"),
            _pair("t2", split="test", note_key="nY"),
        ]
        self.labels = [
            _label("d1", label=Relation.LINK),
            _label("d2", label=Relation.MERGE),
            _label("t1", label=Relation.NONE),
            _label("t2", label=Relation.SUPERSEDE),
        ]
        self.judgments = [
            _judgment("d1", new_note_key="nX", relation=Relation.LINK),
            _judgment("d2", new_note_key="nX", relation=Relation.MERGE),
            _judgment("t1", new_note_key="nY", relation=Relation.NONE),
            _judgment("t2", new_note_key="nY", relation=Relation.LINK),
        ]
        self.metrics = score_run(self.pairs, self.labels, self.judgments, [], _EMPTY_PRICES)

    def test_n_pairs_partitioned_correctly(self) -> None:
        self.assertEqual(self.metrics["by_split"]["dev"]["n_pairs"], 2)
        self.assertEqual(self.metrics["by_split"]["test"]["n_pairs"], 2)
        self.assertEqual(self.metrics["n_pairs"], 4)
        self.assertEqual(self.metrics["by_split"]["all"]["n_pairs"], 4)

    def test_dev_confusion_only_has_dev_rows(self) -> None:
        dev_confusion = self.metrics["by_split"]["dev"]["confusion_matrix"]
        self.assertEqual(dev_confusion["link"]["link"], 1)
        self.assertEqual(dev_confusion["merge"]["merge"], 1)
        self.assertEqual(dev_confusion["none"], {"merge": 0, "supersede": 0, "link": 0, "none": 0})
        self.assertEqual(dev_confusion["supersede"], {"merge": 0, "supersede": 0, "link": 0, "none": 0})

    def test_test_split_has_the_supersede_miss_and_no_harmful_error(self) -> None:
        test_split = self.metrics["by_split"]["test"]
        self.assertEqual(test_split["miss"]["supersede_miss"], {"k": 1, "n": 1, "rate": 1.0})
        self.assertEqual(test_split["harmful_error"]["k"], 0)

    def test_all_confusion_is_the_sum_of_dev_and_test(self) -> None:
        dev_confusion = self.metrics["by_split"]["dev"]["confusion_matrix"]
        test_confusion = self.metrics["by_split"]["test"]["confusion_matrix"]
        all_confusion = self.metrics["by_split"]["all"]["confusion_matrix"]
        for gold in dev_confusion:
            for predicted in dev_confusion[gold]:
                expected = dev_confusion[gold][predicted] + test_confusion[gold][predicted]
                self.assertEqual(all_confusion[gold][predicted], expected)


class ScoreRunLedgerAndTokenCostTests(unittest.TestCase):
    """Hand-calculated token/cost figures, and ledger run_id scoping.

    Ledger rows (all CNY, 1/token input, 0.5/token cached, 2/token output):
      r1 chat noteA: input=100,output=50  -> cost 200, tokens 150
      r1 chat noteA: input=10, output=5   -> cost 20,  tokens 15
      r1 chat noteB: input=20, output=10  -> cost 40,  tokens 30
      r1 chat noteB: input=0,  output=0, status=failed -> cost 0, tokens 0
      r1 embedding noteA (per-note vectorising): input=200 -> cost 200
      r1 embedding, no new_note_key (one-time reindex): input=100000 -> cost 100000
      r2 chat noteA: input=99999, output=99999 -> must be EXCLUDED (different run_id)

    Per-note cost (chat+embedding, grouped by new_note_key):
      noteA: 200+20+200 = 420; noteB: 40+0 = 40 -> mean=230, p50=230 (avg of 2), p95=420 (nearest-rank of 2).
    cost_per_100_notes = 230*100 = 23000.
    total_cost for the mixed (chat+embedding) summarize call = 200+20+40+0+200+100000 = 100460.
    one_time_index_cost.total_cost = 100000 (kept apart from the above).

    Per-note tokens (chat only): noteA: 150+15=165; noteB: 30+0=30 -> mean=97.5, p50=97.5, p95=165.
    """

    def setUp(self) -> None:
        # pairs must carry noteA/noteB as this run's new notes now (2026-11-27
        # 审查补充): per-note index-row matching keys off `pairs`, not run_id.
        self.pairs = [_pair("pa", note_key="noteA"), _pair("pb", note_key="noteB")]
        self.judgments = [
            _judgment("pa", new_note_key="noteA", relation=Relation.LINK, run_id="r1"),
            _judgment("pb", new_note_key="noteB", relation=Relation.NONE, run_id="r1"),
        ]
        self.ledger = [
            _usage(run_id="r1", kind="chat", new_note_key="noteA", input_tokens=100, output_tokens=50),
            _usage(run_id="r1", kind="chat", new_note_key="noteA", input_tokens=10, output_tokens=5),
            _usage(run_id="r1", kind="chat", new_note_key="noteB", input_tokens=20, output_tokens=10),
            _usage(
                run_id="r1",
                kind="chat",
                new_note_key="noteB",
                input_tokens=0,
                output_tokens=0,
                status="failed",
            ),
            _usage(
                run_id="r1",
                system="index",
                kind="embedding",
                new_note_key="noteA",
                model="embed-model",
                prompt_version=None,
                input_tokens=200,
            ),
            _usage(
                run_id="r1",
                system="index",
                kind="embedding",
                new_note_key=None,
                model="embed-model",
                prompt_version=None,
                input_tokens=100_000,
            ),
            # Different run: must be excluded entirely from every figure below.
            _usage(run_id="r2", kind="chat", new_note_key="noteA", input_tokens=99_999, output_tokens=99_999),
        ]
        self.metrics = score_run(self.pairs, [], self.judgments, self.ledger, _FLAT_PRICE_TABLE)

    def test_tokens_per_note_mean_p50_p95(self) -> None:
        tokens = self.metrics["tokens"]
        self.assertEqual(tokens["note_count"], 2)
        self.assertEqual(tokens["mean_per_note"], 97.5)
        self.assertEqual(tokens["p50_per_note"], 97.5)
        self.assertEqual(tokens["p95_per_note"], 165.0)
        self.assertEqual(tokens["mean_cached_per_note"], 0.0)

    def test_cost_per_100_notes_combines_chat_and_per_note_embedding(self) -> None:
        cost = self.metrics["cost"]
        self.assertEqual(cost["note_count"], 2)
        self.assertEqual(cost["mean_cost_per_note"], 230.0)
        self.assertEqual(cost["p50_cost_per_note"], 230.0)
        self.assertEqual(cost["p95_cost_per_note"], 420.0)
        self.assertEqual(cost["cost_per_100_notes"], 23000.0)
        self.assertEqual(cost["total_cost"], 100460.0)
        self.assertIsInstance(cost["note"], str)
        self.assertGreater(len(cost["note"]), 0)

    def test_one_time_index_cost_is_reported_separately_and_excluded_from_cost_100(self) -> None:
        one_time = self.metrics["one_time_index_cost"]
        self.assertEqual(one_time["call_count"], 1)
        self.assertEqual(one_time["priced_call_count"], 1)
        self.assertEqual(one_time["unpriced_call_count"], 0)
        self.assertEqual(one_time["total_cost"], 100_000.0)
        # The 100000-token one-time call must not have leaked into cost_100's basis.
        self.assertNotEqual(self.metrics["cost"]["cost_per_100_notes"], 23000.0 + 100_000.0 * 100)

    def test_failed_call_counts(self) -> None:
        failed = self.metrics["failed_calls"]
        self.assertEqual(failed["chat_failed"], 1)
        self.assertEqual(failed["chat_total"], 4)
        self.assertEqual(failed["embedding_failed"], 0)
        self.assertEqual(failed["embedding_total"], 2)

    def test_model_versions_deduplicated(self) -> None:
        self.assertEqual(self.metrics["model_versions"], [{"model": "m1", "prompt_version": "v1"}])

    def test_other_run_ids_ledger_rows_are_excluded(self) -> None:
        # If r2's 99999/99999 chat row had leaked in, note_count would be 3
        # and the token/cost figures above would all be wrong; neither
        # happened.
        self.assertEqual(self.metrics["tokens"]["note_count"], 2)
        self.assertEqual(self.metrics["failed_calls"]["chat_total"], 4)


class ScoreRunUnpricedModelTests(unittest.TestCase):
    def test_unpriced_model_counts_separately_and_is_not_zeroed(self) -> None:
        judgments = [_judgment("pa", new_note_key="noteA", relation=Relation.NONE, run_id="r1")]
        ledger = [
            _usage(run_id="r1", kind="chat", new_note_key="noteA", model="mystery", input_tokens=5),
        ]
        metrics = score_run([], [], judgments, ledger, _EMPTY_PRICES)
        self.assertEqual(metrics["cost"]["unpriced_call_count"], 1)
        self.assertEqual(metrics["cost"]["priced_call_count"], 0)
        self.assertEqual(metrics["cost"]["note_count"], 0)
        self.assertEqual(metrics["cost"]["mean_cost_per_note"], 0.0)


class ScoreRunIndexLedgerCrossRunTests(unittest.TestCase):
    """2026-11-27 审查补充: indexing is architecturally separate from
    judging, so new-note vectorizing cost must still count toward
    cost_100 even when logged under a DIFFERENT run_id than the judging
    run (e.g. a shared/global ledger passed via `score.py --index-ledger`).
    Only non-index (chat) rows are still scoped by run_id.

    pairs: pa/noteA, pb/noteB (this run's two new notes).
    ledger:
      - r1 chat noteA: input=10,output=5 -> cost 20, tokens 15 (the judging run's own call)
      - index-run-9 embedding noteA (per-note): input=100 -> cost 100
          -> must count: noteA is one of THIS run's new notes, run_id irrelevant.
      - index-run-9 embedding, no new_note_key: input=200000 -> cost 200000
          -> one-time cost, must count regardless of run_id.
      - index-run-9 embedding noteZ (NOT one of this run's new notes): input=999
          -> must be dropped entirely (neither per-note nor one-time).
      - index-run-9 CHAT noteA: input=777,output=777
          -> non-index row under a different run_id -> still excluded (old rule).
    noteA per-note cost = 20 (chat) + 100 (embedding) = 120; note_count=1 (noteB has none).
    one_time_index_cost.total_cost = 200000.
    """

    def setUp(self) -> None:
        self.pairs = [_pair("pa", note_key="noteA"), _pair("pb", note_key="noteB")]
        self.judgments = [
            _judgment("pa", new_note_key="noteA", relation=Relation.NONE, run_id="r1"),
            _judgment("pb", new_note_key="noteB", relation=Relation.NONE, run_id="r1"),
        ]
        self.ledger = [
            _usage(run_id="r1", kind="chat", new_note_key="noteA", input_tokens=10, output_tokens=5),
            _usage(
                run_id="index-run-9",
                system="index",
                kind="embedding",
                new_note_key="noteA",
                model="embed-model",
                prompt_version=None,
                input_tokens=100,
            ),
            _usage(
                run_id="index-run-9",
                system="index",
                kind="embedding",
                new_note_key=None,
                model="embed-model",
                prompt_version=None,
                input_tokens=200_000,
            ),
            _usage(
                run_id="index-run-9",
                system="index",
                kind="embedding",
                new_note_key="noteZ",
                model="embed-model",
                prompt_version=None,
                input_tokens=999,
            ),
            _usage(
                run_id="index-run-9",
                kind="chat",
                new_note_key="noteA",
                input_tokens=777,
                output_tokens=777,
            ),
        ]
        self.metrics = score_run(self.pairs, [], self.judgments, self.ledger, _FLAT_PRICE_TABLE)

    def test_cross_run_per_note_index_cost_is_included_in_cost_100(self) -> None:
        cost = self.metrics["cost"]
        self.assertEqual(cost["note_count"], 1)
        self.assertEqual(cost["mean_cost_per_note"], 120.0)
        self.assertEqual(cost["cost_per_100_notes"], 12_000.0)

    def test_cross_run_one_time_index_cost_is_reported_separately(self) -> None:
        one_time = self.metrics["one_time_index_cost"]
        self.assertEqual(one_time["call_count"], 1)
        self.assertEqual(one_time["total_cost"], 200_000.0)
        # Must not have been folded into cost_100's basis.
        self.assertNotEqual(self.metrics["cost"]["cost_per_100_notes"], 12_000.0 + 200_000.0 * 100)

    def test_index_row_for_a_note_outside_this_run_is_dropped_entirely(self) -> None:
        # noteZ's 999 input tokens must not leak into either figure, nor
        # into embedding_total (it is dropped before any counting).
        self.assertEqual(self.metrics["cost"]["mean_cost_per_note"], 120.0)
        self.assertEqual(self.metrics["one_time_index_cost"]["total_cost"], 200_000.0)
        self.assertEqual(self.metrics["failed_calls"]["embedding_total"], 2)  # noteA + one-time only

    def test_non_index_row_under_a_different_run_id_is_still_excluded(self) -> None:
        # The stray 777/777 chat row under "index-run-9" must not
        # contaminate noteA's token total (old run_id-scoping rule
        # unchanged for non-index rows).
        self.assertEqual(self.metrics["tokens"]["mean_per_note"], 15.0)
        self.assertEqual(self.metrics["failed_calls"]["chat_total"], 1)


class RenderScoreReportMarkdownTests(unittest.TestCase):
    """Acceptance points: non-official banner on line 1; 未标注对数 is
    reported; no note title/path/content leaks into report.md or
    report.json."""

    def setUp(self) -> None:
        # A secret-bearing pair: title/path/content carry sentinel strings
        # that must never surface in any rendered or JSON output below.
        secret_note = NoteVersion(
            note_key="secret-note",
            path="SECRET/PATH/marker.md",
            title="SECRET_TITLE_MARKER",
            commit="c" * 40,
            first_add_time=_now(),
            folder="folder",
            content="SECRET_BODY_CONTENT_MARKER",
            char_count=10,
        )
        pair = CandidatePair(
            pair_id="p1",
            dataset_version="replay-v1",
            split="dev",
            snapshot_commit="c" * 40,
            new_note=secret_note,
            candidate=_note("cand1"),
            recall=RecallInfo(fused_rank=1, fused_score=0.5),
            materials=Materials(new_note_text="x", new_note_truncated=False, candidate_summary="y"),
        )
        self.pairs = [pair]
        self.labels = [_label("p1", label=Relation.LINK)]
        self.judgments = [_judgment("p1", new_note_key="secret-note", relation=Relation.LINK)]
        self.metrics = score_run(self.pairs, self.labels, self.judgments, [], _EMPTY_PRICES)
        self.secrets = ["SECRET_TITLE_MARKER", "SECRET/PATH/marker.md", "SECRET_BODY_CONTENT_MARKER"]

    def test_banner_shows_when_scored_run_is_not_official(self) -> None:
        markdown = render_score_report_markdown(
            self.metrics,
            scored_manifest=_manifest(run_id="scored-1", git_dirty=True),
            scoring_manifest=_manifest(run_id="scoring-1", git_dirty=False),
            pairs_hash="ph",
            labels_hash="lh",
            price_version="pv1",
        )
        first_line = markdown.splitlines()[0]
        self.assertEqual(first_line, "非正式（工作区有未提交改动）")

    def test_banner_shows_when_scoring_run_is_not_official(self) -> None:
        # 2026-11-27 审查补充: 任一方不是 official 就要挂横幅 -- a perfectly
        # clean judging run scored by a dirty checkout of score.py is just
        # as uncommittable as the reverse.
        markdown = render_score_report_markdown(
            self.metrics,
            scored_manifest=_manifest(run_id="scored-1", git_dirty=False),
            scoring_manifest=_manifest(run_id="scoring-1", git_dirty=True),
            pairs_hash="ph",
            labels_hash="lh",
            price_version="pv1",
        )
        first_line = markdown.splitlines()[0]
        self.assertEqual(first_line, "非正式（工作区有未提交改动）")

    def test_no_banner_when_both_manifests_are_official(self) -> None:
        markdown = render_score_report_markdown(
            self.metrics,
            scored_manifest=_manifest(run_id="scored-1", git_dirty=False),
            scoring_manifest=_manifest(run_id="scoring-1", git_dirty=False),
            pairs_hash="ph",
            labels_hash="lh",
            price_version="pv1",
        )
        self.assertNotIn("非正式", markdown)
        self.assertTrue(markdown.startswith("# "))

    def test_report_states_unlabeled_count_label_verbatim(self) -> None:
        markdown = render_score_report_markdown(
            self.metrics,
            scored_manifest=_manifest(run_id="scored-1"),
            scoring_manifest=_manifest(run_id="scoring-1"),
            pairs_hash="ph",
            labels_hash="lh",
            price_version="pv1",
        )
        self.assertIn("未标注对数", markdown)

    def test_report_header_has_both_scored_and_scoring_run_fields(self) -> None:
        scored_manifest = _manifest(run_id="B-20261127-000000-abcdef1", git_dirty=False)
        scoring_manifest = _manifest(run_id="score-20261127-010101-fedcba9", git_dirty=False)
        markdown = render_score_report_markdown(
            self.metrics,
            scored_manifest=scored_manifest,
            scoring_manifest=scoring_manifest,
            pairs_hash="deadbeef",
            labels_hash="cafebabe",
            price_version="2026-11-26",
        )
        # Both run_ids show up, distinctly -- not one overwriting the other.
        self.assertIn("B-20261127-000000-abcdef1", markdown)
        self.assertIn("score-20261127-010101-fedcba9", markdown)
        self.assertIn("被评运行", markdown)
        self.assertIn("评分运行", markdown)
        self.assertIn("c" * 40, markdown)  # git_commit (shared literal in the fixture)
        self.assertIn("deadbeef", markdown)
        self.assertIn("cafebabe", markdown)
        self.assertIn("2026-11-26", markdown)

    def test_no_note_title_path_or_content_in_markdown_report(self) -> None:
        markdown = render_score_report_markdown(
            self.metrics,
            scored_manifest=_manifest(run_id="scored-1"),
            scoring_manifest=_manifest(run_id="scoring-1"),
            pairs_hash="ph",
            labels_hash="lh",
            price_version="pv1",
        )
        for secret in self.secrets:
            self.assertNotIn(secret, markdown)

    def test_no_note_title_path_or_content_in_report_json_payload(self) -> None:
        payload = build_report_payload(
            self.metrics,
            scored_manifest=_manifest(run_id="scored-1"),
            scoring_manifest=_manifest(run_id="scoring-1"),
            pairs_hash="ph",
            labels_hash="lh",
            price_version="pv1",
        )
        serialized = json.dumps(payload, ensure_ascii=False)
        for secret in self.secrets:
            self.assertNotIn(secret, serialized)

    def test_no_note_title_path_or_content_in_summary_payload(self) -> None:
        summary = build_summary(
            self.metrics,
            scored_manifest=_manifest(run_id="scored-1"),
            scoring_manifest=_manifest(run_id="scoring-1"),
            pairs_hash="ph",
            labels_hash="lh",
            price_version="pv1",
        )
        serialized = json.dumps(summary, ensure_ascii=False)
        for secret in self.secrets:
            self.assertNotIn(secret, serialized)

    def test_summary_is_smaller_than_the_full_report_payload(self) -> None:
        payload = build_report_payload(
            self.metrics,
            scored_manifest=_manifest(run_id="scored-1"),
            scoring_manifest=_manifest(run_id="scoring-1"),
            pairs_hash="ph",
            labels_hash="lh",
            price_version="pv1",
        )
        summary = build_summary(
            self.metrics,
            scored_manifest=_manifest(run_id="scored-1"),
            scoring_manifest=_manifest(run_id="scoring-1"),
            pairs_hash="ph",
            labels_hash="lh",
            price_version="pv1",
        )
        self.assertLess(len(json.dumps(summary)), len(json.dumps(payload)))

    def test_report_payload_and_summary_carry_both_manifests_distinctly(self) -> None:
        scored_manifest = _manifest(run_id="scored-1", git_dirty=True)
        scoring_manifest = _manifest(run_id="scoring-1", git_dirty=False)
        payload = build_report_payload(
            self.metrics,
            scored_manifest=scored_manifest,
            scoring_manifest=scoring_manifest,
            pairs_hash="ph",
            labels_hash="lh",
            price_version="pv1",
        )
        summary = build_summary(
            self.metrics,
            scored_manifest=scored_manifest,
            scoring_manifest=scoring_manifest,
            pairs_hash="ph",
            labels_hash="lh",
            price_version="pv1",
        )
        for payload_dict in (payload, summary):
            self.assertEqual(payload_dict["scored_run_id"], "scored-1")
            self.assertEqual(payload_dict["scored_official"], False)
            self.assertEqual(payload_dict["scoring_run_id"], "scoring-1")
            self.assertEqual(payload_dict["scoring_official"], True)
        json.dumps(payload)  # must not raise
        json.dumps(summary)  # must not raise


def _section(section_id: str) -> SectionRef:
    return SectionRef(
        section_id=section_id, heading_path="H1", start_line=1, end_line=2, text="txt", char_count=3
    )


def _pair_v2(
    pair_id: str, *, split: str = "dev", note_key: str, section_id: str, with_sections: bool = True,
    version: str = "replay-v2",
) -> CandidatePair:
    base = _pair(pair_id, split=split, note_key=note_key)
    update: dict[str, object] = {"dataset_version": version}
    if with_sections:
        update["new_section"] = _section(section_id)
        update["candidate_section"] = _section("c1")
    return base.model_copy(update=update)


class ScoreRunV2SectionPairTests(unittest.TestCase):
    """T16 hand-calculated v2 fixture (every number below is derived by hand).

    dev  : p1 A/s1 gold merge  pred supersede (harmful pair)
           p2 A/s1 gold none   pred merge     (harmful pair, SAME new section as p1)
           p3 A/s1 gold none   pred none
           p4 A/s2 gold merge  pred none      (merge miss)
           p5 B/s1 gold link   pred link
           p9 E/s1 unlabeled, judged
    test : p6 D/s1 gold none pred merge (harmful), p7 D/s1 none/none, p8 D/s1 link/link
           (one new section, 3 pairs, 1 harmful)

    dev : 6 pairs, 4 sections (A/s1 A/s2 B/s1 E/s1), 3 notes; labeled n=5,
          labeled sections=3; harmful pairs k=2, harmful sections k=1 (A/s1 only);
          per100 sections = 2/3*100 = 66.6667; N_l3 = 2 (p1,p4); merge_miss 2/2
    test: 3 pairs, 1 section, 1 note; n=3, k=1; sections 1/1; per100 = 100
    all : 9 pairs, 5 sections, 4 notes; n=8, k=3; sections k=2 of 4; per100 = 75

    Ledger (price: input 1/token, output 2/token), all run r1 + note keys:
      chat A 100in/50out=200  B 40/20=80  D 60/10=80  E 20/10=40 -> 400, tokens 310
      per-note embedding on A 10 in -> 10 ; one-time reindex (no key) 1000 in -> excluded
    judged new sections = 5 (A/s1 A/s2 B/s1 D/s1 E/s1)
      token/section = 310/5 = 62 ; cost/section = 410/5 = 82
      factor 2.5 -> tokens/note 155 ; cost_100 = 100*2.5*82 = 20500
    """

    def setUp(self) -> None:
        self.pairs = [
            _pair_v2("p1", note_key="A", section_id="s1"),
            _pair_v2("p2", note_key="A", section_id="s1"),
            _pair_v2("p3", note_key="A", section_id="s1"),
            _pair_v2("p4", note_key="A", section_id="s2"),
            _pair_v2("p5", note_key="B", section_id="s1"),
            _pair_v2("p9", note_key="E", section_id="s1"),
            _pair_v2("p6", split="test", note_key="D", section_id="s1"),
            _pair_v2("p7", split="test", note_key="D", section_id="s1"),
            _pair_v2("p8", split="test", note_key="D", section_id="s1"),
        ]
        gold = {
            "p1": Relation.MERGE, "p2": Relation.NONE, "p3": Relation.NONE, "p4": Relation.MERGE,
            "p5": Relation.LINK, "p6": Relation.NONE, "p7": Relation.NONE, "p8": Relation.LINK,
        }
        pred = {
            "p1": Relation.SUPERSEDE, "p2": Relation.MERGE, "p3": Relation.NONE, "p4": Relation.NONE,
            "p5": Relation.LINK, "p9": Relation.NONE, "p6": Relation.MERGE, "p7": Relation.NONE,
            "p8": Relation.LINK,
        }
        note_of = {p.pair_id: p.new_note.note_key for p in self.pairs}
        self.labels = [_label(pid, label=rel) for pid, rel in gold.items()]
        self.judgments = [
            _judgment(pid, new_note_key=note_of[pid], relation=rel) for pid, rel in pred.items()
        ]
        self.ledger = [
            _usage(new_note_key="A", input_tokens=100, output_tokens=50),
            _usage(new_note_key="B", input_tokens=40, output_tokens=20),
            _usage(new_note_key="D", input_tokens=60, output_tokens=10),
            _usage(new_note_key="E", input_tokens=20, output_tokens=10),
            _usage(kind="embedding", new_note_key="A", model="embed-model", input_tokens=10),
            _usage(kind="embedding", new_note_key=None, model="embed-model", input_tokens=1000),
        ]
        self.metrics = score_run(self.pairs, self.labels, self.judgments, self.ledger, _FLAT_PRICE_TABLE)

    def _render(self, **kw) -> str:
        return render_score_report_markdown(
            self.metrics, scored_manifest=_manifest(), scoring_manifest=_manifest(run_id="s1"),
            pairs_hash="ph", labels_hash="lh", price_version="test", **kw,
        )

    def _summary(self, **kw) -> dict:
        return build_summary(
            self.metrics, scored_manifest=_manifest(), scoring_manifest=_manifest(run_id="s1"),
            pairs_hash="ph", labels_hash="lh", price_version="test", **kw,
        )

    def test_counts_per_split(self) -> None:
        by = self.metrics["by_split"]
        self.assertEqual(self.metrics["dataset_version"], "replay-v2")
        for name, pairs_n, secs, notes in (("dev", 6, 4, 3), ("test", 3, 1, 1), ("all", 9, 5, 4)):
            self.assertEqual(by[name]["n_pairs"], pairs_n)
            self.assertEqual(by[name]["section_summary"], {"new_section_count": secs, "new_note_count": notes})

    def test_n_l3_and_n_sections(self) -> None:
        by = self.metrics["by_split"]
        self.assertEqual([by[s]["harmful_error"]["n_l3"] for s in ("dev", "test", "all")], [2, 0, 2])
        self.assertEqual(
            [by[s]["harmful_error"]["new_section_count"] for s in ("dev", "test", "all")], [3, 1, 4]
        )

    def test_harmful_by_new_section_and_by_pair(self) -> None:
        by = self.metrics["by_split"]
        # dev: two harmful pairs in the SAME new section -> only 1 section
        h = by["dev"]["harmful_error"]
        self.assertEqual((h["k"], h["n"]), (2, 5))
        self.assertEqual((h["by_new_section"]["k"], h["by_new_section"]["n"]), (1, 3))
        self.assertAlmostEqual(h["by_new_section"]["upper95"], clopper_pearson_upper(1, 3))
        self.assertAlmostEqual(h["upper95"], clopper_pearson_upper(2, 5))
        # test: 3 pairs in one section, 1 harmful -> 1/1 sections, 1/3 pairs
        t = by["test"]["harmful_error"]
        self.assertEqual((t["k"], t["n"]), (1, 3))
        self.assertEqual((t["by_new_section"]["k"], t["by_new_section"]["n"]), (1, 1))
        a = by["all"]["harmful_error"]
        self.assertEqual((a["k"], a["n"]), (3, 8))
        self.assertEqual((a["by_new_section"]["k"], a["by_new_section"]["n"]), (2, 4))
        self.assertAlmostEqual(a["by_new_section"]["upper95"], clopper_pearson_upper(2, 4))

    def test_per_100_new_sections(self) -> None:
        by = self.metrics["by_split"]
        self.assertAlmostEqual(by["dev"]["harmful_error"]["per_100_new_sections"], 66.6667, places=4)
        self.assertAlmostEqual(by["test"]["harmful_error"]["per_100_new_sections"], 100.0)
        self.assertAlmostEqual(by["all"]["harmful_error"]["per_100_new_sections"], 75.0)

    def test_merge_miss_and_proposal_precision(self) -> None:
        by = self.metrics["by_split"]
        self.assertEqual((by["dev"]["miss"]["merge_miss"]["k"], by["dev"]["miss"]["merge_miss"]["n"]), (2, 2))
        self.assertEqual((by["test"]["miss"]["merge_miss"]["k"], by["test"]["miss"]["merge_miss"]["n"]), (0, 0))
        # merge proposals: p2 (gold none) dev, p6 (gold none) test -> 0 correct
        m = by["all"]["harmful_error"]["merge_proposal_accuracy"]
        self.assertEqual((m["k"], m["n"]), (0, 2))
        s = by["all"]["harmful_error"]["supersede_proposal_accuracy"]
        self.assertEqual((s["k"], s["n"]), (0, 1))

    def test_section_metrics_hand_calc(self) -> None:
        sm = self.metrics["section_metrics"]
        self.assertEqual(sm["new_section_count"], 5)
        self.assertEqual(sm["token_total"], 310)
        self.assertAlmostEqual(sm["token_mean_per_section"], 62.0)
        self.assertAlmostEqual(sm["cost_total"], 410.0)
        self.assertAlmostEqual(sm["cost_mean_per_section"], 82.0)
        # per-note distribution unchanged in meaning: 4 notes, mean 310/4
        self.assertEqual(self.metrics["tokens"]["note_count"], 4)
        self.assertAlmostEqual(self.metrics["tokens"]["mean_per_note"], 77.5)

    def test_limit_partial_run_divides_by_judged_sections_only(self) -> None:
        judgments = [j for j in self.judgments if j.pair_id != "p9"]  # E/s1 never judged
        metrics = score_run(self.pairs, self.labels, judgments, self.ledger, _FLAT_PRICE_TABLE)
        self.assertEqual(metrics["section_metrics"]["new_section_count"], 4)

    def test_report_with_factor(self) -> None:
        md = self._render(sections_per_note=2.5, sections_per_note_source="pairs_stats.json（sha256=abc）",
                          eligible_sections_per_note=2.0)
        self.assertIn("分母单位", md)
        self.assertIn("折算系数（每篇新笔记平均章节数）: 2.5（来源: pairs_stats.json（sha256=abc））", md)
        self.assertIn("eligible_sections_per_note", md)
        self.assertIn("折算用的是 sections_per_note", md)
        self.assertIn("20500.0", md)  # cost_100 folded
        self.assertIn("章节对数: 9；新章节数: 5；新笔记数: 4", md)
        self.assertIn("【主口径】按新章节", md)
        self.assertLess(md.index("【主口径】"), md.index("【参考】"))
        self.assertIn("N_l3", md)
        self.assertIn("金标合并未判合并", md)
        # per-100 notes harmful: 75 * 2.5 = 187.5
        self.assertIn("187.5", md)

    def test_report_without_factor_says_unfolded(self) -> None:
        md = self._render()
        self.assertIn("未折算", md)
        self.assertNotIn("20500", md)
        self.assertIn("每个新章节均费=82.0", md)

    def test_summary_v2_fields(self) -> None:
        sm = self._summary(sections_per_note=2.5, sections_per_note_source="直接给定", eligible_sections_per_note=2.0)
        self.assertEqual(sm["dataset_version"], "replay-v2")
        self.assertEqual(sm["new_section_count"], {"dev": 4, "test": 1, "all": 5})
        self.assertEqual(sm["new_note_count"]["all"], 4)
        self.assertEqual(sm["section_pair_count"]["all"], 9)
        self.assertEqual(sm["n_l3"]["all"], 2)
        self.assertEqual(sm["n_sections_labeled"]["all"], 4)
        self.assertEqual(sm["harmful_error_by_new_section"]["all"]["k"], 2)
        self.assertEqual(sm["harmful_error_by_new_section"]["all"]["n"], 4)
        self.assertEqual(sm["harmful_error_by_pair"]["all"]["k"], 3)
        self.assertEqual(sm["merge_miss"]["dev"], {"k": 2, "n": 2})
        self.assertEqual(sm["merge_proposal_precision"]["all"], {"k": 0, "n": 2})
        self.assertEqual(sm["sections_per_note"], 2.5)
        self.assertEqual(sm["token_mean_per_section"], 62.0)
        self.assertEqual(sm["token_mean_per_note_scaled"], 155.0)
        self.assertAlmostEqual(sm["cost_per_100_notes_folded"], 20500.0)
        self.assertEqual(sm["per_100_new_notes_folded"]["all"], 187.5)
        json.dumps(sm)

    def test_summary_without_factor_has_none_not_zero(self) -> None:
        sm = self._summary()
        self.assertIsNone(sm["cost_per_100_notes_folded"])
        self.assertEqual(sm["cost_per_100_notes_folded_status"], "未折算")
        self.assertEqual(sm["cost_mean_per_section"], 82.0)

    def test_mixed_versions_raise(self) -> None:
        pairs = [self.pairs[0], _pair_v2("x", note_key="Z", section_id="s1", version="replay-v1")]
        with self.assertRaises(ValueError):
            score_run(pairs, [], [], [], _EMPTY_PRICES)

    def test_v2_pair_without_section_fields_raises(self) -> None:
        pairs = [_pair_v2("x", note_key="Z", section_id="s1", with_sections=False)]
        with self.assertRaises(ValueError):
            score_run(pairs, [], [], [], _EMPTY_PRICES)

    def test_v1_output_has_no_v2_keys(self) -> None:
        pairs = [_pair("q1", note_key="N")]
        metrics = score_run(pairs, [_label("q1", label=Relation.MERGE)],
                            [_judgment("q1", new_note_key="N", relation=Relation.SUPERSEDE)], [], _EMPTY_PRICES)
        self.assertNotIn("section_metrics", metrics)
        self.assertNotIn("dataset_version", metrics)
        split = metrics["by_split"]["all"]
        self.assertNotIn("section_summary", split)
        self.assertNotIn("by_new_section", split["harmful_error"])
        self.assertNotIn("merge_miss", split["miss"])
        md = render_score_report_markdown(
            metrics, scored_manifest=_manifest(), scoring_manifest=_manifest(run_id="s1"),
            pairs_hash="ph", labels_hash="lh", price_version="test", sections_per_note=2.5,
            sections_per_note_source="x",
        )
        self.assertNotIn("折算系数", md)
        self.assertIn("每百篇新笔记次数", md)
        summary = build_summary(
            metrics, scored_manifest=_manifest(), scoring_manifest=_manifest(run_id="s1"),
            pairs_hash="ph", labels_hash="lh", price_version="test",
        )
        self.assertNotIn("dataset_version", summary)
        self.assertNotIn("sections_per_note", summary)

    def test_summary_has_no_titles_paths_or_text(self) -> None:
        text = json.dumps(self._summary(sections_per_note=2.5, sections_per_note_source="x"), ensure_ascii=False)
        for marker in ("folder", "p.md", "txt"):
            self.assertNotIn(f'"{marker}"', text)


class ScoreRunV2SectionMissTests(unittest.TestCase):
    """T10: merge/supersede misses counted per new section (v2 only).

    A section is (note, section_id); "s1" is reused across notes on purpose.

    dev : A/s1 p1 gold merge     pred merge      <- 提对 (two gold merges, one hit)
               p2 gold merge     pred none
          A/s2 p3 gold supersede pred link       <- no hit
          B/s1 p4 gold merge     pred supersede  <- wrong L3, not a hit
               p5 gold link      pred link       <- correct but not L3, not a hit
          C/s1 p6 gold link pred link, p7 gold none pred none (no gold L3: not in n)
          G/s1 p12 unlabeled, pred merge          (excluded entirely)
    test: D/s1 p8 gold merge, failed judgment (relation merge, status failed -> none)
               p9 gold supersede, no judgment row (-> none)
          E/s1 p10 gold supersede pred supersede  <- 提对
               p11 unlabeled, pred merge           (excluded)

    l3_section_miss : dev  n=3 (A/s1 A/s2 B/s1), k=2 (A/s2, B/s1)
                      test n=2 (D/s1 E/s1),      k=1 (D/s1)
                      all  n=5,                   k=3
    l3_pair_floor   : dev  k=1 (A/s1: 2-1), n=4 (p1 p2 p3 p4)
                      test k=1 (D/s1 merge+supersede: 2-1), n=3 (p8 p9 p10)
                      all  k=2, n=7
    """

    def setUp(self) -> None:
        layout = [
            ("p1", "dev", "A", "s1", Relation.MERGE, Relation.MERGE, "ok"),
            ("p2", "dev", "A", "s1", Relation.MERGE, Relation.NONE, "ok"),
            ("p3", "dev", "A", "s2", Relation.SUPERSEDE, Relation.LINK, "ok"),
            ("p4", "dev", "B", "s1", Relation.MERGE, Relation.SUPERSEDE, "ok"),
            ("p5", "dev", "B", "s1", Relation.LINK, Relation.LINK, "ok"),
            ("p6", "dev", "C", "s1", Relation.LINK, Relation.LINK, "ok"),
            ("p7", "dev", "C", "s1", Relation.NONE, Relation.NONE, "ok"),
            ("p12", "dev", "G", "s1", None, Relation.MERGE, "ok"),
            ("p8", "test", "D", "s1", Relation.MERGE, Relation.MERGE, "failed"),
            ("p9", "test", "D", "s1", Relation.SUPERSEDE, None, None),
            ("p10", "test", "E", "s1", Relation.SUPERSEDE, Relation.SUPERSEDE, "ok"),
            ("p11", "test", "E", "s1", None, Relation.MERGE, "ok"),
        ]
        self.pairs = [
            _pair_v2(pid, split=split, note_key=note, section_id=sec)
            for pid, split, note, sec, _g, _p, _s in layout
        ]
        self.labels = [_label(pid, label=g) for pid, _sp, _n, _s, g, _p, _st in layout if g is not None]
        self.judgments = [
            _judgment(pid, new_note_key=note, relation=p, status=st)
            for pid, _sp, note, _s, _g, p, st in layout
            if p is not None
        ]
        self.metrics = score_run(self.pairs, self.labels, self.judgments, [], _EMPTY_PRICES)

    def test_l3_section_miss_per_split(self) -> None:
        by = self.metrics["by_split"]
        self.assertEqual(by["dev"]["miss"]["l3_section_miss"], {"k": 2, "n": 3, "rate": round(2 / 3, 4)})
        self.assertEqual(by["test"]["miss"]["l3_section_miss"], {"k": 1, "n": 2, "rate": 0.5})
        self.assertEqual(by["all"]["miss"]["l3_section_miss"], {"k": 3, "n": 5, "rate": 0.6})

    def test_l3_pair_floor_per_split(self) -> None:
        by = self.metrics["by_split"]
        self.assertEqual(by["dev"]["miss"]["l3_pair_floor"], {"k": 1, "n": 4, "rate": 0.25})
        self.assertEqual(by["test"]["miss"]["l3_pair_floor"], {"k": 1, "n": 3, "rate": round(1 / 3, 4)})
        self.assertEqual(by["all"]["miss"]["l3_pair_floor"], {"k": 2, "n": 7, "rate": round(2 / 7, 4)})
        # floor n is N_l3 by construction
        for split in ("dev", "test", "all"):
            self.assertEqual(by[split]["miss"]["l3_pair_floor"]["n"], by[split]["harmful_error"]["n_l3"])

    def test_failed_and_missing_judgments_count_as_none(self) -> None:
        test_split = self.metrics["by_split"]["test"]
        self.assertEqual(test_split["failed_judgment_count"], 1)
        self.assertEqual(test_split["missing_judgment_count"], 1)
        # p8's failed row still carries relation=merge; it must not count as 提对.
        self.assertEqual(test_split["miss"]["l3_section_miss"]["k"], 1)

    def test_two_gold_merges_one_hit_is_not_a_section_miss(self) -> None:
        pairs = [_pair_v2("x1", note_key="N", section_id="s1"), _pair_v2("x2", note_key="N", section_id="s1")]
        labels = [_label("x1", label=Relation.MERGE), _label("x2", label=Relation.MERGE)]
        judgments = [
            _judgment("x1", new_note_key="N", relation=Relation.NONE),
            _judgment("x2", new_note_key="N", relation=Relation.MERGE),
        ]
        miss = score_run(pairs, labels, judgments, [], _EMPTY_PRICES)["by_split"]["all"]["miss"]
        self.assertEqual(miss["l3_section_miss"], {"k": 0, "n": 1, "rate": 0.0})
        self.assertEqual(miss["l3_pair_floor"], {"k": 1, "n": 2, "rate": 0.5})
        # the per-pair merge miss still sees the forced miss
        self.assertEqual(miss["merge_miss"], {"k": 1, "n": 2, "rate": 0.5})

    def test_no_gold_l3_gives_zero_over_zero(self) -> None:
        pairs = [_pair_v2("y1", note_key="N", section_id="s1")]
        metrics = score_run(pairs, [_label("y1", label=Relation.LINK)],
                            [_judgment("y1", new_note_key="N", relation=Relation.MERGE)], [], _EMPTY_PRICES)
        miss = metrics["by_split"]["all"]["miss"]
        self.assertEqual(miss["l3_section_miss"], {"k": 0, "n": 0, "rate": None})
        self.assertEqual(miss["l3_pair_floor"], {"k": 0, "n": 0, "rate": None})

    def test_report_and_summary_carry_the_new_numbers(self) -> None:
        md = render_score_report_markdown(
            self.metrics, scored_manifest=_manifest(), scoring_manifest=_manifest(run_id="s1"),
            pairs_hash="ph", labels_hash="lh", price_version="test",
        )
        self.assertIn("合并/取代按新章节漏判", md)
        self.assertIn("3/5（60.0%）", md)
        self.assertIn("2/7（28.6%）", md)
        summary = build_summary(
            self.metrics, scored_manifest=_manifest(), scoring_manifest=_manifest(run_id="s1"),
            pairs_hash="ph", labels_hash="lh", price_version="test",
        )
        self.assertEqual(summary["l3_section_miss"], {
            "dev": {"k": 2, "n": 3}, "test": {"k": 1, "n": 2}, "all": {"k": 3, "n": 5},
        })
        self.assertEqual(summary["l3_pair_floor"], {
            "dev": {"k": 1, "n": 4}, "test": {"k": 1, "n": 3}, "all": {"k": 2, "n": 7},
        })


class ScoreRunV1UnchangedByT10Tests(unittest.TestCase):
    """T10's per-section miss keys are v2 only: a v1 run's miss dict, report
    and summary carry exactly the T09 shape (same keys, same lines)."""

    def setUp(self) -> None:
        self.pairs = [_pair("q1", note_key="N"), _pair("q2", note_key="N"), _pair("q3", note_key="M")]
        self.labels = [
            _label("q1", label=Relation.MERGE),
            _label("q2", label=Relation.MERGE),
            _label("q3", label=Relation.SUPERSEDE),
        ]
        self.judgments = [
            _judgment("q1", new_note_key="N", relation=Relation.MERGE),
            _judgment("q2", new_note_key="N", relation=Relation.NONE),
            _judgment("q3", new_note_key="M", relation=Relation.LINK),
        ]
        self.metrics = score_run(self.pairs, self.labels, self.judgments, [], _EMPTY_PRICES)

    def test_v1_miss_dict_is_exactly_the_t09_shape(self) -> None:
        for split in ("dev", "test", "all"):
            self.assertEqual(
                list(self.metrics["by_split"][split]["miss"]), ["link_miss", "supersede_miss", "miss_rate"]
            )
        self.assertEqual(self.metrics["by_split"]["all"]["miss"], {
            "link_miss": {"k": 0, "n": 0, "rate": None},
            "supersede_miss": {"k": 1, "n": 1, "rate": 1.0},
            "miss_rate": {"k": 1, "n": 1, "rate": 1.0},
        })

    def test_v1_report_and_summary_have_no_t10_text_or_keys(self) -> None:
        kw = dict(scored_manifest=_manifest(), scoring_manifest=_manifest(run_id="s1"),
                  pairs_hash="ph", labels_hash="lh", price_version="test")
        md = render_score_report_markdown(self.metrics, **kw)
        self.assertNotIn("按新章节漏判", md)
        self.assertNotIn("规则决定", md)
        summary = build_summary(self.metrics, **kw)
        self.assertNotIn("l3_section_miss", summary)
        self.assertNotIn("l3_pair_floor", summary)
        self.assertNotIn("l3_section_miss", json.dumps(build_report_payload(self.metrics, **kw)))


class AgreementHandCalculatedTests(unittest.TestCase):
    """10 pairs, primary vs second, only 'link'/'none' used so the by-hand
    kappa arithmetic stays simple (zero counts for merge/supersede, which
    still must show up as zero-filled rows/cols in the confusion matrix).

    primary: link,link,link,link,link,link,none,none,none,none
    second:  link,link,link,link,link,none,none,none,none,link

    Matches at positions 1-5 (link/link) and 7-9 (none/none) = 8/10 -> p_o=0.8.
    Marginals: primary link=6,none=4; second link=6,none=4 (0.6/0.6, 0.4/0.4).
    p_e = 0.6*0.6 + 0.4*0.4 = 0.52. kappa = (0.8-0.52)/(1-0.52) = 0.28/0.48 = 0.583333...

    Stratified by primary label: link stratum 5/6 (p6 is the one miss),
    none stratum 3/4 (p10 is the one miss).
    """

    def setUp(self) -> None:
        primary_labels = [Relation.LINK] * 6 + [Relation.NONE] * 4
        second_labels = [Relation.LINK] * 5 + [Relation.NONE] * 4 + [Relation.LINK]
        self.primary = [
            _label(f"p{i+1}", annotator="primary", label=primary_labels[i]) for i in range(10)
        ]
        self.second = [
            _label(f"p{i+1}", annotator="second", label=second_labels[i]) for i in range(10)
        ]
        self.result = agreement(self.primary, self.second)

    def test_counts(self) -> None:
        self.assertEqual(self.result["n_primary"], 10)
        self.assertEqual(self.result["n_second"], 10)
        self.assertEqual(self.result["n_common"], 10)
        self.assertEqual(self.result["primary_only_count"], 0)
        self.assertEqual(self.result["second_only_count"], 0)

    def test_raw_agreement_is_8_of_10(self) -> None:
        self.assertEqual(self.result["raw_agreement"], {"k": 8, "n": 10, "rate": 0.8})

    def test_cohen_kappa_matches_hand_calculation(self) -> None:
        self.assertAlmostEqual(self.result["cohen_kappa"], 0.583333, places=5)

    def test_confusion_matrix_has_zero_filled_merge_and_supersede(self) -> None:
        confusion = self.result["confusion_matrix"]
        self.assertEqual(confusion["link"], {"merge": 0, "supersede": 0, "link": 5, "none": 1})
        self.assertEqual(confusion["none"], {"merge": 0, "supersede": 0, "link": 1, "none": 3})
        self.assertEqual(confusion["merge"], {"merge": 0, "supersede": 0, "link": 0, "none": 0})
        self.assertEqual(confusion["supersede"], {"merge": 0, "supersede": 0, "link": 0, "none": 0})

    def test_stratified_by_primary_label(self) -> None:
        stratified = self.result["stratified_by_primary_label"]
        self.assertEqual(stratified["link"], {"k": 5, "n": 6, "rate": round(5 / 6, 4)})
        self.assertEqual(stratified["none"], {"k": 3, "n": 4, "rate": 0.75})
        self.assertEqual(stratified["merge"], {"k": 0, "n": 0, "rate": None})
        self.assertEqual(stratified["supersede"], {"k": 0, "n": 0, "rate": None})


class AgreementEdgeCaseTests(unittest.TestCase):
    def test_empty_inputs_give_n_common_zero_and_kappa_none(self) -> None:
        result = agreement([], [])
        self.assertEqual(result["n_common"], 0)
        self.assertIsNone(result["cohen_kappa"])
        self.assertEqual(result["raw_agreement"], {"k": 0, "n": 0, "rate": None})

    def test_second_only_and_primary_only_counts(self) -> None:
        primary = [_label("p1", annotator="primary", label=Relation.LINK)]
        second = [
            _label("p1", annotator="second", label=Relation.LINK),
            _label("p2", annotator="second", label=Relation.NONE),  # primary never labeled p2
        ]
        result = agreement(primary, second)
        self.assertEqual(result["n_common"], 1)
        self.assertEqual(result["primary_only_count"], 0)
        self.assertEqual(result["second_only_count"], 1)

    def test_latest_label_wins_within_each_annotator_stream(self) -> None:
        primary = [
            _label("p1", annotator="primary", label=Relation.LINK, labeled_at=datetime(2026, 1, 1, tzinfo=timezone.utc)),
            _label("p1", annotator="primary", label=Relation.MERGE, labeled_at=datetime(2026, 1, 5, tzinfo=timezone.utc)),
        ]
        second = [_label("p1", annotator="second", label=Relation.MERGE)]
        result = agreement(primary, second)
        self.assertEqual(result["raw_agreement"], {"k": 1, "n": 1, "rate": 1.0})

    def test_wrong_annotator_value_is_dropped_not_mixed_in(self) -> None:
        # A record tagged "second" inside the file passed as `primary` must
        # not silently become gold for agreement purposes.
        primary = [_label("p1", annotator="second", label=Relation.LINK)]
        second = [_label("p1", annotator="second", label=Relation.LINK)]
        result = agreement(primary, second)
        self.assertEqual(result["n_primary"], 0)
        self.assertEqual(result["n_common"], 0)

    def test_perfect_agreement_on_a_single_category_gives_kappa_one(self) -> None:
        primary = [_label(f"p{i}", annotator="primary", label=Relation.NONE) for i in range(5)]
        second = [_label(f"p{i}", annotator="second", label=Relation.NONE) for i in range(5)]
        result = agreement(primary, second)
        self.assertEqual(result["raw_agreement"], {"k": 5, "n": 5, "rate": 1.0})
        self.assertEqual(result["cohen_kappa"], 1.0)


class RenderAgreementMarkdownTests(unittest.TestCase):
    def setUp(self) -> None:
        primary_labels = [Relation.LINK] * 6 + [Relation.NONE] * 4
        second_labels = [Relation.LINK] * 5 + [Relation.NONE] * 4 + [Relation.LINK]
        self.primary = [
            _label(f"p{i+1}", annotator="primary", label=primary_labels[i], note="SECRET_ANNOTATOR_NOTE")
            for i in range(10)
        ]
        self.second = [
            _label(f"p{i+1}", annotator="second", label=second_labels[i]) for i in range(10)
        ]
        self.result = agreement(self.primary, self.second)

    def test_contains_n_second_and_kappa(self) -> None:
        markdown = render_agreement_markdown(
            self.result,
            scoring_manifest=_manifest(run_id="agreement-1"),
            pairs_total=20,
            pairs_hash="ph",
            primary_hash="prh",
            second_hash="sh",
        )
        self.assertIn("N_second", markdown)
        self.assertIn("10", markdown)  # n_second value shows up somewhere
        self.assertIn("0.5833", markdown)

    def test_contains_confusion_matrix_and_stratified_section(self) -> None:
        markdown = render_agreement_markdown(
            self.result,
            scoring_manifest=_manifest(run_id="agreement-1"),
            pairs_total=20,
            pairs_hash="ph",
            primary_hash="prh",
            second_hash="sh",
        )
        self.assertIn("混淆矩阵", markdown)
        self.assertIn("按作者标签", markdown)

    def test_orphan_warning_appears_only_when_nonzero(self) -> None:
        clean = render_agreement_markdown(
            self.result,
            scoring_manifest=_manifest(run_id="agreement-1"),
            pairs_total=20,
            pairs_hash="ph",
            primary_hash="prh",
            second_hash="sh",
        )
        self.assertNotIn("警告", clean)
        dirty = render_agreement_markdown(
            self.result,
            scoring_manifest=_manifest(run_id="agreement-1"),
            pairs_total=20,
            pairs_hash="ph",
            primary_hash="prh",
            second_hash="sh",
            orphan_second_count=2,
        )
        self.assertIn("警告", dirty)

    def test_annotator_free_text_note_never_leaks_into_report(self) -> None:
        markdown = render_agreement_markdown(
            self.result,
            scoring_manifest=_manifest(run_id="agreement-1"),
            pairs_total=20,
            pairs_hash="ph",
            primary_hash="prh",
            second_hash="sh",
        )
        self.assertNotIn("SECRET_ANNOTATOR_NOTE", markdown)

    def test_banner_shows_when_scoring_run_is_not_official(self) -> None:
        # 2026-11-27 审查补充: agreement.md gets the same banner rule,
        # keyed off its own (agreement.py's) run, since there is no
        # separate "被评运行" for an annotator comparison.
        markdown = render_agreement_markdown(
            self.result,
            scoring_manifest=_manifest(run_id="agreement-1", git_dirty=True),
            pairs_total=20,
            pairs_hash="ph",
            primary_hash="prh",
            second_hash="sh",
        )
        self.assertEqual(markdown.splitlines()[0], "非正式（工作区有未提交改动）")

    def test_no_banner_when_scoring_run_is_official(self) -> None:
        markdown = render_agreement_markdown(
            self.result,
            scoring_manifest=_manifest(run_id="agreement-1", git_dirty=False),
            pairs_total=20,
            pairs_hash="ph",
            primary_hash="prh",
            second_hash="sh",
        )
        self.assertNotIn("非正式", markdown)
        self.assertTrue(markdown.startswith("# "))

    def test_header_shows_scoring_run_fields(self) -> None:
        markdown = render_agreement_markdown(
            self.result,
            scoring_manifest=_manifest(run_id="agreement-20261127-fixture", git_dirty=False),
            pairs_total=20,
            pairs_hash="ph",
            primary_hash="prh",
            second_hash="sh",
        )
        self.assertIn("agreement-20261127-fixture", markdown)
        self.assertIn("评分运行", markdown)


if __name__ == "__main__":
    unittest.main()
