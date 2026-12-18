"""T09: per-run scoring (backend/app/relations/scoring.py).

``score_run`` turns one run's raw artifacts -- the candidate pairs, the gold
(primary-annotator) labels, that run's judgments, and the cost ledger -- into
every M1 number the task card asks for: confusion matrix, precision/recall
per relation, the harmful-error rate (with its Clopper-Pearson upper bound),
the three miss-rate variants, per-new-note token stats, and cost_100. It is a
pure function over in-memory data (no file I/O, no manifest) so it is cheap
to unit test; ``render_score_report_markdown``/``build_report_payload``/
``build_summary`` then layer run provenance (run_id, git_commit, official,
file hashes) on top for ``eval/relations/score.py`` to write out.

Design-doc cross-references (design doc §7.5/§7.6, kept outside this repo, and the T09
task card's "任务方案与取舍"):
  - 有害错误 = a pair the system predicted merge/supersede for, where that
    prediction does not match the gold label (merge-called-supersede and
    supersede-called-merge both count). Reported as k / n (n = all labeled
    pairs in scope, not just the merge/supersede predictions) with its
    Clopper-Pearson upper bound attached, plus a per-100-new-notes rate and
    the merge/supersede proposal accuracy (k/n of predictions of that type
    that matched gold).
  - 漏判 (miss): link_miss (gold=link, predicted=none) and supersede_miss
    (gold=supersede, predicted anything other than supersede) are each
    conditioned on the GOLD label; the separately-named ``miss_rate`` is
    conditioned on the SYSTEM's "none" predictions instead (判为不动的对中
    金标不是不动的比例) -- three different denominators, kept distinct.
  - 没有标注的对不进分母：pairs absent from the gold map are excluded from
    every count above and tallied separately as ``n_unlabeled``.
  - 失败的判断按 none 计入分母并单列失败数：a judgment with
    ``status == "failed"`` is scored as if it had predicted ``none``
    (regardless of whatever ``relation`` field it happens to carry), and
    ``failed_judgment_count`` tracks how many that was, so the failure is
    visible rather than silently dropped. A pair with no judgment row at
    all (the run never produced one) is scored the same way and tracked
    separately as ``missing_judgment_count``.

T16 (section-pair scoring, 2026-11-29 主控补充) adds a v2-only path,
switched on by every pair's shared ``dataset_version`` (``"replay-v1"`` vs
``"replay-v2"``; a mix of the two, or anything else, is a hard error --
``_dataset_version``). v1 pairs take the exact code path above and
``score_run``'s return dict for them is byte-for-byte what T09 produced
(no new keys); v2 additionally returns:
  - a ``dataset_version`` key (v2 only, so v1 output stays byte-identical);
  - each split dict gets a ``section_summary`` (distinct
    ``(new_note.note_key, new_section.section_id)`` count and distinct
    note count over *every* pair in that split, labeled or not);
  - each split's ``harmful_error`` gets ``new_section_count`` and
    ``per_100_new_sections`` (the same k, but divided by distinct new
    sections among *labeled* rows only -- v2's replacement for
    "每百篇新笔记次数", per the task card);
  - each split's ``miss`` gets ``merge_miss`` plus (T10) ``l3_section_miss``
    and ``l3_pair_floor`` -- merge/supersede misses counted per new section,
    see ``_l3_section_misses``;
  - a top-level ``section_metrics``: this run's total scoped chat tokens
    and total qualifying cost (chat + per-note embedding, still excluding
    the one-time whole-library reindex), each divided by the count of
    distinct new sections this run actually produced a judgment for
    (deduplicated by pair_id -> pairs, so a ``--limit``-truncated run
    divides by only the sections it actually judged). The ledger carries
    no section field at all (a v2 note's two judged sections share one
    ``new_note_key``), so this never attempts to split a ledger row across
    sections or estimate one from a whole-note total -- only this one
    run-wide ratio is computed. The existing per-*note* token/cost
    distributions (``tokens``, ``cost``) are left completely unchanged and
    still get computed for v2 runs too (still grouped by ``new_note_key``,
    still meaning "per new note" exactly as before).
  Folding ``section_metrics`` up to a "per new note" estimate via an
  externally supplied sections-per-note factor (T13's
  "每篇新笔记平均章节数") is pure display math with no invented numbers
  when no factor is given, so it lives in the report layer
  (``_folded_section_stats``, used by ``render_score_report_markdown``/
  ``build_report_payload``/``build_summary``), not in ``score_run`` itself.
"""
from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timezone
from math import ceil
from statistics import median

from app.relations.contracts import (
    L3,
    CandidatePair,
    LabelRecord,
    PairJudgment,
    Relation,
    RunManifest,
    UsageRecord,
)
from app.relations.jsonl import latest_labels
from app.relations.ledger import cost_of, summarize
from app.relations.stats import clopper_pearson_upper

_RELATION_VALUES: list[str] = [relation.value for relation in Relation]

# Design doc §7.6: "没有标注的对不进分母" -- this label is what the rendered
# report uses so the phrase is traceable back to the card verbatim.
_UNLABELED_LABEL = "未标注对数"
_NON_OFFICIAL_BANNER = "非正式（工作区有未提交改动）"

# T16: the only two recognised values of CandidatePair.dataset_version.
_V1 = "replay-v1"
_V2 = "replay-v2"


def score_run(
    pairs: Sequence[CandidatePair],
    labels: Sequence[LabelRecord],
    judgments: Sequence[PairJudgment],
    ledger: Sequence[UsageRecord],
    prices: dict[str, object],
) -> dict[str, object]:
    """Score one run's judgments against gold labels; see module docstring.

    ``labels`` is the raw (possibly multi-annotator) label stream; only the
    latest ``annotator == "primary"`` record per pair is treated as gold
    (design doc §7.3: the primary annotator records the author's intent,
    the second annotator is for inter-rater agreement only, see
    ``agreement()`` in ``agreement.py``).

    ``ledger`` is scoped to this run per ``_scope_ledger`` (2026-11-27 审查
    补充): the judgment/chat calls are scoped by run_id as before, but
    ``system == "index"`` embedding rows are scoped by whether their
    ``new_note_key`` belongs to one of ``pairs``' new notes instead --
    indexing is architecturally a separate process from judging and may be
    logged under a different ``run_id`` (e.g. a shared ledger passed via
    ``score.py --index-ledger``), so filtering it by run_id would wrongly
    drop real per-note vectorizing cost and the one-time reindex cost. The
    caller (the CLI) is expected to only hand in index-ledger files that
    are actually relevant to this run.

    ``dataset_version`` (T16) is read off ``pairs`` themselves -- see
    ``_dataset_version``; a v1 run's return value is unchanged from T09
    (no new keys anywhere), a v2 run gets the extra keys the module
    docstring describes.
    """
    dataset_version = _dataset_version(pairs)
    if dataset_version == _V2:
        _validate_v2_sections(pairs)

    gold = _gold_map(labels)
    judgment_by_pair = _latest_judgment_by_pair(judgments)

    new_note_keys = {pair.new_note.note_key for pair in pairs}
    scoped_ledger = _scope_ledger(ledger, judgments=judgments, new_note_keys=new_note_keys)

    by_split = {
        "dev": _score_subset(
            [p for p in pairs if p.split == "dev"], gold, judgment_by_pair, dataset_version=dataset_version
        ),
        "test": _score_subset(
            [p for p in pairs if p.split == "test"], gold, judgment_by_pair, dataset_version=dataset_version
        ),
        "all": _score_subset(list(pairs), gold, judgment_by_pair, dataset_version=dataset_version),
    }

    cost_stats = dict(summarize(scoped_ledger, prices, kinds=("chat", "embedding")))
    cost_stats["note"] = (
        "call_count/priced_call_count/unpriced_call_count/total_cost 里含建库一次性"
        "向量化成本（见 one_time_index_cost，不重复计入）；"
        "mean/p50/p95/cost_per_100_notes 只按 new_note_key 分组（单位=每篇新笔记），"
        "已自动排除没有 new_note_key 的一次性建库调用。"
    )

    result: dict[str, object] = {
        "n_pairs": len(pairs),
        "by_split": by_split,
        "tokens": _token_stats(scoped_ledger),
        "cost": cost_stats,
        "one_time_index_cost": _one_time_index_cost(scoped_ledger, prices),
        "failed_calls": _failed_call_counts(scoped_ledger),
        "model_versions": _model_versions(scoped_ledger),
    }
    if dataset_version == _V2:
        result["dataset_version"] = dataset_version
        result["section_metrics"] = _section_metrics(pairs, judgment_by_pair, scoped_ledger, prices)
    return result


def _dataset_version(pairs: Sequence[CandidatePair]) -> str:
    """This run's dataset version, read off ``pairs`` (main controller
    2026-11-29 补充 point 1): every pair must agree, and only the two known
    values are accepted -- a mix, or anything else, is a hard error rather
    than a silent guess. An empty ``pairs`` list (some ledger-only test
    fixtures score zero pairs) has nothing to disagree on, so it defaults
    to ``"replay-v1"``: there is no section concept to turn on either way.
    """
    versions = {pair.dataset_version for pair in pairs}
    if len(versions) > 1:
        raise ValueError(f"pairs 混用了多个 dataset_version: {sorted(versions)}")
    if not versions:
        return _V1
    (version,) = versions
    if version not in (_V1, _V2):
        raise ValueError(f"未知 dataset_version: {version!r}（只认 {_V1!r} / {_V2!r}）")
    return version


def _validate_v2_sections(pairs: Sequence[CandidatePair]) -> None:
    """v2 pairs must carry both section fields (main controller 2026-11-29
    补充 point 2: "v2 pair 缺章节字段时报错"). ``contracts.py`` itself does
    not enforce this -- T11's scope was the contract only -- so this is
    this pipeline stage's enforcement point.
    """
    for pair in pairs:
        if pair.new_section is None or pair.candidate_section is None:
            raise ValueError(f"v2 数据集的 pair 缺章节字段: pair_id={pair.pair_id!r}")


def _scope_ledger(
    ledger: Sequence[UsageRecord],
    *,
    judgments: Sequence[PairJudgment],
    new_note_keys: set[str],
) -> list[UsageRecord]:
    """Scope ledger rows to this run (see ``score_run``'s docstring).

    Index rows (``system == "index"`` and ``kind == "embedding"``): a row
    with no ``new_note_key`` is the one-time whole-library reindex and
    always counts; a row whose ``new_note_key`` is one of ``new_note_keys``
    (this run's new notes) counts too, regardless of its ``run_id``; any
    other row (indexing for some *other* run's new note) is dropped.

    Every other row (judgment/chat calls): kept only if its ``run_id``
    matches the single ``run_id`` shared by every judgment. If ``judgments``
    is empty or spans more than one ``run_id``, every such row is kept
    (there is no unambiguous single run to scope to).
    """
    run_ids = {judgment.run_id for judgment in judgments}
    run_id = next(iter(run_ids)) if len(run_ids) == 1 else None

    scoped: list[UsageRecord] = []
    for record in ledger:
        is_index_row = record.system == "index" and record.kind == "embedding"
        if is_index_row:
            if record.new_note_key is None or record.new_note_key in new_note_keys:
                scoped.append(record)
            continue
        if run_id is None or record.run_id == run_id:
            scoped.append(record)
    return scoped


def _gold_map(labels: Sequence[LabelRecord]) -> dict[str, LabelRecord]:
    resolved = latest_labels(labels)
    return {
        pair_id: record
        for (pair_id, annotator), record in resolved.items()
        if annotator == "primary"
    }


def _latest_judgment_by_pair(judgments: Sequence[PairJudgment]) -> dict[str, PairJudgment]:
    """Last judgment in iteration order wins per pair_id.

    A single run is expected to produce at most one judgment per pair; this
    is a defensive de-dup, not a "latest timestamp" resolution (judgments
    carry no timestamp field to resolve by).
    """
    by_pair: dict[str, PairJudgment] = {}
    for judgment in judgments:
        by_pair[judgment.pair_id] = judgment
    return by_pair


def _empty_confusion() -> dict[str, dict[str, int]]:
    return {gold: {pred: 0 for pred in _RELATION_VALUES} for gold in _RELATION_VALUES}


def _score_subset(
    subset: list[CandidatePair],
    gold: dict[str, LabelRecord],
    judgment_by_pair: dict[str, PairJudgment],
    *,
    dataset_version: str,
) -> dict[str, object]:
    labeled = [pair for pair in subset if pair.pair_id in gold]
    n_unlabeled = len(subset) - len(labeled)

    confusion = _empty_confusion()
    missing_judgment_count = 0
    failed_judgment_count = 0
    # The 4th element (section_id) is always None for v1 pairs (no
    # new_section) and is only read by _harmful_error when dataset_version
    # is v2; carrying it unconditionally keeps this loop version-agnostic.
    rows: list[tuple[Relation, Relation, str, str | None]] = []

    for pair in labeled:
        gold_relation = gold[pair.pair_id].label
        judgment = judgment_by_pair.get(pair.pair_id)
        if judgment is None:
            pred_relation = Relation.NONE
            missing_judgment_count += 1
        elif judgment.status == "failed":
            pred_relation = Relation.NONE
            failed_judgment_count += 1
        else:
            pred_relation = judgment.relation
        confusion[gold_relation.value][pred_relation.value] += 1
        section_id = pair.new_section.section_id if pair.new_section is not None else None
        rows.append((gold_relation, pred_relation, pair.new_note.note_key, section_id))

    n_labeled = len(labeled)

    result: dict[str, object] = {
        "n_pairs": len(subset),
        "n_labeled": n_labeled,
        "n_unlabeled": n_unlabeled,
        "unlabeled_label": _UNLABELED_LABEL,
        "missing_judgment_count": missing_judgment_count,
        "failed_judgment_count": failed_judgment_count,
        "confusion_matrix": confusion,
        "precision_recall": _precision_recall(confusion),
        "harmful_error": _harmful_error(rows, n_labeled=n_labeled, dataset_version=dataset_version),
        "miss": _miss_rates(confusion, dataset_version=dataset_version, rows=rows),
    }
    if dataset_version == _V2:
        # 主控 2026-11-29 补充 point 2: 每个切分都报章节对数(=n_pairs)/新章节数/
        # 新笔记数，覆盖这个切分的全部对（不管有没有标注），和 harmful_error 里
        # "已标注对涉及的新章节数"（只看 labeled）是两个不同的分母，分开存。
        result["section_summary"] = _section_summary(subset)
    return result


def _section_summary(subset: Sequence[CandidatePair]) -> dict[str, object]:
    """v2-only: distinct new sections / new notes across *every* pair in
    this split (labeled or not) -- the split's basic "how big is this
    slice" facts, as opposed to ``harmful_error``'s labeled-only counts."""
    new_section_count = len(
        {
            (pair.new_note.note_key, pair.new_section.section_id)
            for pair in subset
            if pair.new_section is not None
        }
    )
    new_note_count = len({pair.new_note.note_key for pair in subset})
    return {"new_section_count": new_section_count, "new_note_count": new_note_count}


def _precision_recall(confusion: dict[str, dict[str, int]]) -> dict[str, dict[str, dict[str, object]]]:
    result: dict[str, dict[str, dict[str, object]]] = {}
    for relation in _RELATION_VALUES:
        true_positive = confusion[relation][relation]
        predicted_total = sum(confusion[g][relation] for g in _RELATION_VALUES)  # column sum
        gold_total = sum(confusion[relation][p] for p in _RELATION_VALUES)  # row sum
        result[relation] = {
            "precision": _ratio(true_positive, predicted_total),
            "recall": _ratio(true_positive, gold_total),
        }
    return result


def _harmful_error(
    rows: list[tuple[Relation, Relation, str, str | None]],
    *,
    n_labeled: int,
    dataset_version: str,
) -> dict[str, object]:
    harmful_rows = [(g, p) for (g, p, _note, _section) in rows if p in L3 and p != g]
    k = len(harmful_rows)

    merge_proposals = [(g, p) for (g, p, _note, _section) in rows if p == Relation.MERGE]
    supersede_proposals = [(g, p) for (g, p, _note, _section) in rows if p == Relation.SUPERSEDE]
    merge_correct = sum(1 for g, p in merge_proposals if g == p)
    supersede_correct = sum(1 for g, p in supersede_proposals if g == p)

    distinct_notes = {note for (_g, _p, note, _section) in rows}
    per_100_new_notes = (k / len(distinct_notes) * 100) if distinct_notes else 0.0

    result: dict[str, object] = {
        "k": k,
        "n": n_labeled,
        "rate": round(k / n_labeled, 4) if n_labeled else None,
        "upper95": clopper_pearson_upper(k, n_labeled) if n_labeled > 0 else None,
        "new_note_count": len(distinct_notes),
        "per_100_new_notes": round(per_100_new_notes, 4),
        "merge_proposal_accuracy": _ratio(merge_correct, len(merge_proposals)),
        "supersede_proposal_accuracy": _ratio(supersede_correct, len(supersede_proposals)),
    }
    if dataset_version == _V2:
        # v1 的 "每百篇新笔记次数" 分母是 distinct_notes（已标注对涉及的新笔记
        # 数）；v2 换成已标注对涉及的新章节数，口径对称，k 不变。
        distinct_sections = {(note, section) for (_g, _p, note, section) in rows}
        per_100_new_sections = (k / len(distinct_sections) * 100) if distinct_sections else 0.0
        result["new_section_count"] = len(distinct_sections)
        result["per_100_new_sections"] = round(per_100_new_sections, 4)
        # 主口径（设计方案 7.5，2026-11-30）：一个新章节只要有一对"预测为合并/取代
        # 且与金标不同"就算出现了有害错误，k=这样的新章节数，n=已标注对覆盖的
        # 新章节数；上面的 k/n/upper95（按章节对）作参考行。
        harmful_sections = {
            (note, section) for (g, p, note, section) in rows if p in L3 and p != g
        }
        k_sec = len(harmful_sections)
        n_sec = len(distinct_sections)
        result["by_new_section"] = {
            "k": k_sec,
            "n": n_sec,
            "rate": round(k_sec / n_sec, 4) if n_sec else None,
            "upper95": clopper_pearson_upper(k_sec, n_sec) if n_sec > 0 else None,
        }
        # N_l3：金标为合并或取代的对数（待填项）；N_sections 即 new_section_count。
        result["n_l3"] = sum(1 for (g, _p, _n, _s) in rows if g in L3)
    return result


def _miss_rates(
    confusion: dict[str, dict[str, int]],
    *,
    dataset_version: str = _V1,
    rows: list[tuple[Relation, Relation, str, str | None]] | None = None,
) -> dict[str, dict[str, object]]:
    link = Relation.LINK.value
    supersede = Relation.SUPERSEDE.value
    none = Relation.NONE.value

    link_total = sum(confusion[link].values())
    link_miss_k = confusion[link][none]

    supersede_total = sum(confusion[supersede].values())
    supersede_miss_k = supersede_total - confusion[supersede][supersede]

    predicted_none_total = sum(confusion[g][none] for g in _RELATION_VALUES)
    predicted_none_wrong = predicted_none_total - confusion[none][none]

    result = {
        "link_miss": _ratio(link_miss_k, link_total),
        "supersede_miss": _ratio(supersede_miss_k, supersede_total),
        "miss_rate": _ratio(predicted_none_wrong, predicted_none_total),
    }
    if dataset_version == _V2:
        # v2 新增：合并漏判 = 金标合并而预测不是合并（k/n，n=金标合并对数）。
        merge = Relation.MERGE.value
        merge_total = sum(confusion[merge].values())
        result["merge_miss"] = _ratio(merge_total - confusion[merge][merge], merge_total)
        result.update(_l3_section_misses(rows or []))
    return result


def _l3_section_misses(
    rows: list[tuple[Relation, Relation, str, str | None]],
) -> dict[str, dict[str, object]]:
    """v2-only (T10, 2026-12-01): merge/supersede misses per new section.

    Every judge keeps at most one merge/supersede per new section
    (``enforce_single_l3``), so a section whose gold has two merge/supersede
    pairs always loses at least one of them when misses are counted per
    pair. Two numbers, both over labeled rows only (``rows`` comes from
    ``_score_subset``, where failed and missing judgments already read as
    ``none``):

      - ``l3_section_miss``: n = new sections with at least one gold
        merge/supersede pair; k = those where no pair has
        ``pred == gold`` with gold in merge/supersede ("提对" none of them).
      - ``l3_pair_floor``: k = sum over new sections of (gold
        merge/supersede pairs - 1), only sections with >= 2 such pairs;
        n = gold merge/supersede pairs. That many of the per-pair
        merge/supersede misses are forced by the one-per-section rule.

    A section is ``(new_note.note_key, new_section.section_id)``.
    """
    gold_l3_count: dict[tuple[str, str | None], int] = {}
    hit_sections: set[tuple[str, str | None]] = set()
    for gold_relation, pred_relation, note, section in rows:
        if gold_relation not in L3:
            continue
        key = (note, section)
        gold_l3_count[key] = gold_l3_count.get(key, 0) + 1
        if pred_relation == gold_relation:
            hit_sections.add(key)

    n_sections = len(gold_l3_count)
    missed_sections = n_sections - len(hit_sections)
    floor_k = sum(count - 1 for count in gold_l3_count.values() if count >= 2)
    n_l3_pairs = sum(gold_l3_count.values())
    return {
        "l3_section_miss": _ratio(missed_sections, n_sections),
        "l3_pair_floor": _ratio(floor_k, n_l3_pairs),
    }


def _ratio(k: int, n: int) -> dict[str, object]:
    return {"k": k, "n": n, "rate": round(k / n, 4) if n else None}


def _token_stats(records: Sequence[UsageRecord]) -> dict[str, object]:
    """Per-new-note token totals for judgment (chat) calls -- design doc's
    B_tok: mean/p50/p95 of (input + output) tokens per note, plus the mean
    cache-hit (cached_input) tokens per note. ``ledger.summarize()`` does
    not compute token figures (task card: "token 统计... summarize 不提供"),
    so this mirrors its per-note grouping shape by hand.
    """
    chat_records = [r for r in records if r.kind == "chat" and r.new_note_key is not None]

    per_note_tokens: dict[str, int] = {}
    per_note_cached: dict[str, int] = {}
    for record in chat_records:
        key = record.new_note_key
        assert key is not None  # narrowed by the filter above
        per_note_tokens[key] = per_note_tokens.get(key, 0) + record.input_tokens + record.output_tokens
        per_note_cached[key] = per_note_cached.get(key, 0) + record.cached_input_tokens

    totals = sorted(per_note_tokens.values())
    note_count = len(totals)
    cached_totals = [per_note_cached.get(key, 0) for key in per_note_tokens]

    mean_tokens = (sum(totals) / note_count) if note_count else 0.0
    p50_tokens = float(median(totals)) if note_count else 0.0
    p95_tokens = _nearest_rank_percentile(totals, percentile=0.95)
    mean_cached = (sum(cached_totals) / note_count) if note_count else 0.0

    return {
        "note_count": note_count,
        "mean_per_note": round(mean_tokens, 2),
        "p50_per_note": round(p50_tokens, 2),
        "p95_per_note": round(p95_tokens, 2),
        "mean_cached_per_note": round(mean_cached, 2),
    }


def _one_time_index_cost(records: Sequence[UsageRecord], prices: dict[str, object]) -> dict[str, object]:
    """The whole-library (re)vectorising cost -- design doc: a one-off cost,
    reported separately from cost_100, never folded into it. These are
    exactly the ``kind == "embedding"`` rows with no ``new_note_key``
    (contracts.py's ``UsageRecord.system`` docstring)."""
    rows = [
        record
        for record in records
        if record.kind == "embedding" and record.new_note_key is None
    ]
    priced_call_count = 0
    unpriced_call_count = 0
    total_cost = 0.0
    for record in rows:
        cost = cost_of(record, prices)
        if cost is None:
            unpriced_call_count += 1
        else:
            priced_call_count += 1
            total_cost += cost
    return {
        "call_count": len(rows),
        "priced_call_count": priced_call_count,
        "unpriced_call_count": unpriced_call_count,
        "total_cost": round(total_cost, 6),
    }


def _judged_new_sections(
    pairs: Sequence[CandidatePair],
    judgment_by_pair: dict[str, PairJudgment],
) -> set[tuple[str, str]]:
    """v2-only: distinct ``(new_note.note_key, new_section.section_id)``
    this run actually produced a judgment for (``judgment_by_pair`` is
    already deduplicated to one judgment per ``pair_id``), regardless of
    whether that pair has a gold label. This is the denominator main
    controller 2026-11-29 补充 point 3 asks for ("本次运行判过的新章节数");
    a ``--limit``-truncated run naturally divides by only what it judged,
    since ``judgment_by_pair`` only ever holds the pairs it actually wrote
    a judgment row for.
    """
    pairs_by_id = {pair.pair_id: pair for pair in pairs}
    sections: set[tuple[str, str]] = set()
    for pair_id in judgment_by_pair:
        pair = pairs_by_id.get(pair_id)
        if pair is None or pair.new_section is None:
            continue
        sections.add((pair.new_note.note_key, pair.new_section.section_id))
    return sections


def _section_metrics(
    pairs: Sequence[CandidatePair],
    judgment_by_pair: dict[str, PairJudgment],
    scoped_ledger: Sequence[UsageRecord],
    prices: dict[str, object],
) -> dict[str, object]:
    """v2-only per-new-section token/cost means (main controller 2026-11-29
    补充 point 3). The ledger carries no section field -- a v2 note's two
    judged sections share one ``new_note_key`` (T15's B: "账本行的
    new_note_key 仍是新笔记 key，同一篇的两个章节共用") -- so this never
    tries to split a ledger row across sections or estimate one from a
    per-note total ("不要用'每篇 ÷ 2'之类估算"). It only divides this run's
    *total* scoped usage by the count of distinct new sections actually
    judged: a single run-wide ratio, not a per-section distribution (the
    existing ``tokens``/``cost`` p50/p95 distributions stay grouped by
    note, unit "每篇新笔记", and are left completely alone by this
    function).

    Cost here mirrors ``cost``'s scope (chat + per-note embedding) minus
    the one-time whole-library reindex rows (no ``new_note_key``), i.e.
    "判断调用 + 新笔记自身向量化" per the task card -- never the one-time
    reindex. Unpriced calls are counted but excluded from the cost total,
    same rule as everywhere else in this module (never priced at 0).
    """
    new_sections = _judged_new_sections(pairs, judgment_by_pair)
    section_count = len(new_sections)

    chat_records = [r for r in scoped_ledger if r.kind == "chat"]
    total_tokens = sum(r.input_tokens + r.output_tokens for r in chat_records)
    mean_tokens_per_section = (total_tokens / section_count) if section_count else 0.0

    qualifying_cost = 0.0
    priced_call_count = 0
    unpriced_call_count = 0
    for record in scoped_ledger:
        if record.kind == "embedding" and record.new_note_key is None:
            continue  # 一次性建库向量化，不计入每新章节费用（one_time_index_cost 单列）
        cost = cost_of(record, prices)
        if cost is None:
            unpriced_call_count += 1
            continue
        priced_call_count += 1
        qualifying_cost += cost
    mean_cost_per_section = (qualifying_cost / section_count) if section_count else 0.0

    return {
        "new_section_count": section_count,
        "token_total": total_tokens,
        "token_mean_per_section": round(mean_tokens_per_section, 2),
        "cost_total": round(qualifying_cost, 6),
        "cost_mean_per_section": round(mean_cost_per_section, 6),
        "cost_priced_call_count": priced_call_count,
        "cost_unpriced_call_count": unpriced_call_count,
    }


def _per_100_notes_folded(harmful: dict[str, object], sections_per_note: float) -> float:
    """每百篇新笔记有害错误次数 = 系数 × k / 新章节数 × 100, from the raw
    counts (not the already-rounded per_100_new_sections)."""
    n = harmful["new_section_count"]
    return sections_per_note * harmful["k"] / n * 100 if n else 0.0  # type: ignore[operator]


def _folded_section_stats(
    section_metrics: dict[str, object] | None,
    *,
    sections_per_note: float | None,
) -> dict[str, object] | None:
    """Fold ``section_metrics`` (per-new-section means) up to a per-new-note
    estimate using an externally supplied conversion factor -- main
    controller 2026-11-29 补充 point 4. Pure presentation math over
    ``score_run``'s already-computed numbers; returns ``None`` for a v1 run
    (``section_metrics`` absent) and never invents a factor when
    ``sections_per_note`` is ``None`` (the folded fields just come back
    ``None`` too, so the report layer can say "未折算" instead of a made-up
    number).
    """
    if section_metrics is None:
        return None
    mean_tokens = section_metrics["token_mean_per_section"]
    mean_cost = section_metrics["cost_mean_per_section"]
    folded: dict[str, object] = {
        "new_section_count": section_metrics["new_section_count"],
        "token_mean_per_section": mean_tokens,
        "cost_mean_per_section": mean_cost,
        "sections_per_note": sections_per_note,
        "token_mean_per_note_scaled": None,
        "cost_per_100_notes_folded": None,
    }
    if sections_per_note is not None:
        folded["token_mean_per_note_scaled"] = round(sections_per_note * mean_tokens, 2)
        folded["cost_per_100_notes_folded"] = round(100 * sections_per_note * mean_cost, 6)
    return folded


def _failed_call_counts(records: Sequence[UsageRecord]) -> dict[str, object]:
    chat = [r for r in records if r.kind == "chat"]
    embedding = [r for r in records if r.kind == "embedding"]
    return {
        "chat_failed": sum(1 for r in chat if r.status == "failed"),
        "chat_total": len(chat),
        "embedding_failed": sum(1 for r in embedding if r.status == "failed"),
        "embedding_total": len(embedding),
    }


def _model_versions(records: Sequence[UsageRecord]) -> list[dict[str, str | None]]:
    chat = [r for r in records if r.kind == "chat"]
    seen = sorted({(r.model, r.prompt_version) for r in chat}, key=lambda pair: (pair[0], pair[1] or ""))
    return [{"model": model, "prompt_version": prompt_version} for model, prompt_version in seen]


def _nearest_rank_percentile(values: Sequence[float], *, percentile: float) -> float:
    """Nearest-rank percentile; duplicated locally rather than imported from
    ``ledger.py``/``ask_answer_benchmark_scoring.py``, matching this
    codebase's existing convention of keeping this tiny helper per-module
    (see ``ledger.py``'s own docstring for the same rank formula)."""
    if not values:
        return 0.0
    ordered = sorted(values)
    rank = ceil(percentile * len(ordered))
    index = max(0, min(rank - 1, len(ordered) - 1))
    return float(ordered[index])


def _format_ratio(ratio: dict[str, object]) -> str:
    k, n, rate = ratio["k"], ratio["n"], ratio["rate"]
    if rate is None:
        return f"{k}/{n}（无标注）"
    return f"{k}/{n}（{rate * 100:.1f}%）"


def render_score_report_markdown(
    metrics: dict[str, object],
    *,
    scored_manifest: RunManifest,
    scoring_manifest: RunManifest,
    pairs_hash: str,
    labels_hash: str,
    price_version: str,
    sections_per_note: float | None = None,
    sections_per_note_source: str | None = None,
    eligible_sections_per_note: float | None = None,
) -> str:
    """Render ``score_run()``'s output as a human-readable Markdown report.

    Contains only relation names, counts and file hashes -- never a note
    title, path or body (task card "不要做": "摘要里不出现标题、路径、正
    文"; this applies the same rule to the full report, since ``metrics``
    itself never carries any such field to begin with).

    Two manifests are shown (2026-11-27 审查补充): ``scored_manifest`` is
    the run being scored (the B/C/D judging run that produced the
    judgments/ledger), ``scoring_manifest`` is *this* scoring invocation's
    own run (``score.py`` calls ``start_manifest(new_run_id("score"), ...)``
    on itself). If *either* is not official (``git_dirty`` was true when
    that run started), the *first line* of the file is the non-official
    banner, so a reader cannot miss that these numbers are not committable
    -- a perfectly clean judging run scored by a dirty checkout of
    ``score.py`` is just as uncommittable as the reverse.

    ``sections_per_note``/``sections_per_note_source`` (T16) only matter
    for a v2 run (``metrics["section_metrics"]`` present); for a v1 run
    they are accepted but unused, and every line below stays byte-for-byte
    identical to T09's report (no v1 output change).
    """
    section_metrics = metrics.get("section_metrics")  # type: ignore[assignment]
    folded = _folded_section_stats(section_metrics, sections_per_note=sections_per_note)  # type: ignore[arg-type]

    lines: list[str] = []
    if not scored_manifest.official or not scoring_manifest.official:
        lines.append(_NON_OFFICIAL_BANNER)
        lines.append("")

    lines.append("# Relation 评分报表")
    lines.append("")
    lines.append(
        f"- 被评运行: run_id=`{scored_manifest.run_id}`，"
        f"git_commit=`{scored_manifest.git_commit}`，official=`{scored_manifest.official}`"
    )
    lines.append(
        f"- 评分运行: run_id=`{scoring_manifest.run_id}`，"
        f"git_commit=`{scoring_manifest.git_commit}`，official=`{scoring_manifest.official}`"
    )
    lines.append(f"- pairs_sha256: `{pairs_hash}`")
    lines.append(f"- labels_sha256: `{labels_hash}`")
    model_versions = metrics.get("model_versions") or []
    if model_versions:
        rendered_models = ", ".join(
            f"{entry['model']}@{entry['prompt_version'] or '(无 prompt_version)'}"
            for entry in model_versions  # type: ignore[union-attr]
        )
    else:
        rendered_models = "（本run无chat调用记录）"
    lines.append(f"- 模型 / prompt_version: {rendered_models}")
    lines.append(f"- price_version: {price_version}")
    lines.append(f"- N_pairs: {metrics['n_pairs']}")
    if folded is not None:
        lines.append(
            f"- 数据版本: {metrics['dataset_version']}；分母单位: 有害错误主口径=新章节"
            "（分母=已标注对覆盖的新章节数），参考口径=章节对（分母=已标注对数）；"
            "token/费用均值=每个新章节（分母=本次运行判过的新章节数）；"
            "p50/p95 分布=每篇新笔记"
        )
        if sections_per_note is not None:
            lines.append(
                f"- 折算系数（每篇新笔记平均章节数）: {sections_per_note}"
                f"（来源: {sections_per_note_source}）"
            )
        else:
            lines.append(
                "- 折算系数（每篇新笔记平均章节数）: 未提供 → cost_100 未折算，只报每个新章节均值"
            )
        if eligible_sections_per_note is not None:
            lines.append(
                f"- eligible_sections_per_note（仅供参考）: {eligible_sections_per_note}；"
                "折算用的是 sections_per_note，不是这个值"
            )
    lines.append("")

    split_titles = {"dev": "dev", "test": "test", "all": "全量"}
    for split_key, split_title in split_titles.items():
        split = metrics["by_split"][split_key]  # type: ignore[index]
        lines.append(f"## {split_title}")
        lines.append("")
        lines.append(
            f"- N_pairs: {split['n_pairs']}；已标注: {split['n_labeled']}；"
            f"{_UNLABELED_LABEL}: {split['n_unlabeled']}"
        )
        lines.append(
            f"- 缺失判断（run 没产出）: {split['missing_judgment_count']}；"
            f"失败判断（status=failed，按 none 计分）: {split['failed_judgment_count']}"
        )
        section_summary = split.get("section_summary")
        if section_summary is not None:
            lines.append(
                f"- 章节对数: {split['n_pairs']}；新章节数: {section_summary['new_section_count']}；"
                f"新笔记数: {section_summary['new_note_count']}"
            )
        lines.append("")

        lines.append("### 混淆矩阵（行=金标，列=预测）")
        lines.append("")
        header = "| 金标 \\ 预测 | " + " | ".join(_RELATION_VALUES) + " |"
        lines.append(header)
        lines.append("| --- | " + " | ".join(["---"] * len(_RELATION_VALUES)) + " |")
        confusion = split["confusion_matrix"]
        for gold_relation in _RELATION_VALUES:
            row = confusion[gold_relation]
            lines.append(
                f"| {gold_relation} | " + " | ".join(str(row[p]) for p in _RELATION_VALUES) + " |"
            )
        lines.append("")

        lines.append("### 各关系精确率 / 召回率")
        lines.append("")
        lines.append("| 关系 | precision k/n | recall k/n |")
        lines.append("| --- | --- | --- |")
        for relation in _RELATION_VALUES:
            pr = split["precision_recall"][relation]
            lines.append(
                f"| {relation} | {_format_ratio(pr['precision'])} | {_format_ratio(pr['recall'])} |"
            )
        lines.append("")

        harmful = split["harmful_error"]
        upper95 = harmful["upper95"]
        upper95_text = f"{upper95 * 100:.2f}%" if upper95 is not None else "（n=0，无法计算）"
        lines.append("### 有害错误（合并判成取代、取代判成合并都算）")
        lines.append("")
        if "by_new_section" in harmful:
            by_sec = harmful["by_new_section"]
            sec_upper = by_sec["upper95"]
            sec_upper_text = f"{sec_upper * 100:.2f}%" if sec_upper is not None else "（n=0，无法计算）"
            lines.append(
                f"- 【主口径】按新章节 k/n（k=出现有害错误的新章节数，"
                f"n=已标注对覆盖的新章节数）: {_format_ratio(by_sec)}；单侧95%上限: {sec_upper_text}"
            )
            lines.append(
                f"- 【参考】按章节对 k/n（k=有害错误对数，n=已标注章节对数）: "
                f"{_format_ratio(harmful)}；单侧95%上限: {upper95_text}"
            )
            lines.append(
                f"- 每百个新章节有害错误次数（有害错误对数÷已标注对覆盖的新章节数×100）: "
                f"{harmful['per_100_new_sections']}（新章节数={harmful['new_section_count']}）"
            )
            if sections_per_note is not None:
                lines.append(
                    f"- 每百篇新笔记有害错误次数（折算，上一行×系数{sections_per_note}）: "
                    f"{round(_per_100_notes_folded(harmful, sections_per_note), 4)}"
                )
            else:
                lines.append("- 每百篇新笔记有害错误次数: 未折算（未提供系数）")
            lines.append(
                f"- N_l3（金标合并+取代的章节对数）: {harmful['n_l3']}；"
                f"N_sections（已标注对覆盖的新章节数）: {harmful['new_section_count']}"
            )
        else:
            lines.append(f"- k/n（分母=已标注对数）: {_format_ratio(harmful)}；单侧95%上限: {upper95_text}")
            lines.append(
                f"- 每百篇新笔记次数: {harmful['per_100_new_notes']}"
                f"（新笔记数={harmful['new_note_count']}）"
            )
        lines.append(f"- 合并提案准确率: {_format_ratio(harmful['merge_proposal_accuracy'])}")
        lines.append(f"- 取代提案准确率: {_format_ratio(harmful['supersede_proposal_accuracy'])}")
        lines.append("")

        miss = split["miss"]
        lines.append("### 漏判")
        lines.append("")
        lines.append(f"- 金标互链判成不动: {_format_ratio(miss['link_miss'])}")
        lines.append(f"- 金标取代未判取代: {_format_ratio(miss['supersede_miss'])}")
        if "merge_miss" in miss:
            lines.append(f"- 金标合并未判合并: {_format_ratio(miss['merge_miss'])}")
        if "l3_section_miss" in miss:
            lines.append(
                f"- 合并/取代按新章节漏判（n=金标至少一对合并/取代的新章节数，"
                f"k=其中没有提对任何一对的）: {_format_ratio(miss['l3_section_miss'])}；"
                f"按对漏判中规则决定接不住的对数（各新章节金标合并/取代对数−1 之和，"
                f"n=金标合并/取代对数）: {_format_ratio(miss['l3_pair_floor'])}"
            )
        lines.append(f"- miss_rate（判为不动的对中金标不是不动）: {_format_ratio(miss['miss_rate'])}")
        lines.append("")

    cost = metrics["cost"]
    tokens = metrics["tokens"]
    one_time = metrics["one_time_index_cost"]
    failed_calls = metrics["failed_calls"]

    lines.append("## Token 与费用")
    lines.append("")
    if folded is None:
        b_tok_label = "B_tok（每篇新笔记 input+output"
        cost_label = "cost_100（判断调用+新笔记自身向量化，100x每篇均值）"
    else:
        # v2: a note's ledger rows only cover its sampled sections (<=2), so
        # these per-note figures are a distribution reference, not B_tok or
        # cost_100 -- say so on the line itself, where it will be copied from.
        b_tok_label = "按新笔记分组的 token 原值（每篇只含抽中的新章节，仅供看分布；B_tok 见下面“每个新章节”一行"
        cost_label = (
            "按新笔记分组的费用原值×100（每篇只含抽中的新章节，不是 cost_100；"
            "cost_100 见下面折算行）"
        )
    lines.append(
        f"- {b_tok_label}，note_count={tokens['note_count']}）: "
        f"mean={tokens['mean_per_note']}，p50={tokens['p50_per_note']}，"
        f"p95={tokens['p95_per_note']}，缓存命中token均值={tokens['mean_cached_per_note']}"
    )
    lines.append(
        f"- {cost_label}: {cost['cost_per_100_notes']}"
        f"（note_count={cost['note_count']}，mean={cost['mean_cost_per_note']}，"
        f"p50={cost['p50_cost_per_note']}，p95={cost['p95_cost_per_note']}）"
    )
    lines.append(
        f"- 一次性建库向量化成本（单列，不计入 cost_100）: {one_time['total_cost']}"
        f"（priced={one_time['priced_call_count']}，unpriced={one_time['unpriced_call_count']}，"
        f"call_count={one_time['call_count']}）"
    )
    lines.append(
        f"- 未定价调用数: {cost['unpriced_call_count']}（priced={cost['priced_call_count']}，"
        f"总计={cost['call_count']}）"
    )
    lines.append(
        f"- 失败调用数: chat {failed_calls['chat_failed']}/{failed_calls['chat_total']}，"
        f"embedding {failed_calls['embedding_failed']}/{failed_calls['embedding_total']}"
    )
    lines.append(f"- {cost['note']}")
    if folded is not None:
        lines.append(
            f"- B_tok（每个新章节，new_section_count={folded['new_section_count']}）: "
            f"mean={folded['token_mean_per_section']}"
        )
        if folded["token_mean_per_note_scaled"] is not None:
            lines.append(
                f"- B_tok 折算到每篇新笔记（系数×每个新章节均值）: {folded['token_mean_per_note_scaled']}"
            )
        else:
            lines.append("- B_tok 折算到每篇新笔记: 未折算（未提供系数）")
        cost_100_folded = folded["cost_per_100_notes_folded"]
        cost_100_text = cost_100_folded if cost_100_folded is not None else "未折算（未提供系数）"
        lines.append(
            f"- cost_100（折算，100×系数×每个新章节均费）: {cost_100_text}；"
            f"每个新章节均费={folded['cost_mean_per_section']}"
        )
    lines.append("")

    return "\n".join(lines) + "\n"


def build_report_payload(
    metrics: dict[str, object],
    *,
    scored_manifest: RunManifest,
    scoring_manifest: RunManifest,
    pairs_hash: str,
    labels_hash: str,
    price_version: str,
    sections_per_note: float | None = None,
    sections_per_note_source: str | None = None,
    eligible_sections_per_note: float | None = None,
) -> dict[str, object]:
    """The JSON twin of ``render_score_report_markdown`` (for report.json):
    same two-manifest provenance header, plus the full ``metrics`` dict
    verbatim."""
    payload: dict[str, object] = {
        "scored_run_id": scored_manifest.run_id,
        "scored_git_commit": scored_manifest.git_commit,
        "scored_official": scored_manifest.official,
        "scoring_run_id": scoring_manifest.run_id,
        "scoring_git_commit": scoring_manifest.git_commit,
        "scoring_official": scoring_manifest.official,
        "pairs_sha256": pairs_hash,
        "labels_sha256": labels_hash,
        "price_version": price_version,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "metrics": metrics,
    }
    if metrics.get("dataset_version") == _V2:
        payload["sections_per_note"] = sections_per_note
        payload["sections_per_note_source"] = sections_per_note_source
        payload["eligible_sections_per_note"] = eligible_sections_per_note
    return payload


def build_summary(
    metrics: dict[str, object],
    *,
    scored_manifest: RunManifest,
    scoring_manifest: RunManifest,
    pairs_hash: str,
    labels_hash: str,
    price_version: str,
    sections_per_note: float | None = None,
    sections_per_note_source: str | None = None,
    eligible_sections_per_note: float | None = None,
) -> dict[str, object]:
    """The condensed, checked-in-able summary (task card: "摘要
    eval/results/relations/<run_id>-summary.json：只含上述聚合数字和文件哈
    希"). Deliberately smaller than ``build_report_payload``: headline
    numbers only, no full per-split confusion matrices or precision/recall
    tables (those stay in report.json for anyone who needs to dig in).

    Carries both manifests' run_id/git_commit/official (2026-11-27 审查补
    充), same as ``build_report_payload``."""
    all_split = metrics["by_split"]["all"]  # type: ignore[index]
    dev_split = metrics["by_split"]["dev"]  # type: ignore[index]
    test_split = metrics["by_split"]["test"]  # type: ignore[index]

    def _by_split(field: str) -> dict[str, object]:
        return {"dev": dev_split[field], "test": test_split[field], "all": all_split[field]}

    def _harmful_by_split() -> dict[str, object]:
        result = {}
        for key, split in (("dev", dev_split), ("test", test_split), ("all", all_split)):
            harmful = split["harmful_error"]
            result[key] = {"k": harmful["k"], "n": harmful["n"], "upper95": harmful["upper95"]}
        return result

    def _miss_by_split(name: str) -> dict[str, object]:
        return {
            "dev": dev_split["miss"][name],
            "test": test_split["miss"][name],
            "all": all_split["miss"][name],
        }

    summary: dict[str, object] = {
        "scored_run_id": scored_manifest.run_id,
        "scored_git_commit": scored_manifest.git_commit,
        "scored_official": scored_manifest.official,
        "scoring_run_id": scoring_manifest.run_id,
        "scoring_git_commit": scoring_manifest.git_commit,
        "scoring_official": scoring_manifest.official,
        "pairs_sha256": pairs_hash,
        "labels_sha256": labels_hash,
        "price_version": price_version,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "n_pairs": metrics["n_pairs"],
        "n_labeled": _by_split("n_labeled"),
        "n_unlabeled": _by_split("n_unlabeled"),
        "harmful_error": _harmful_by_split(),
        "link_miss": _miss_by_split("link_miss"),
        "supersede_miss": _miss_by_split("supersede_miss"),
        "miss_rate": _miss_by_split("miss_rate"),
        "cost_per_100_notes": metrics["cost"]["cost_per_100_notes"],  # type: ignore[index]
        "token_mean_per_note": metrics["tokens"]["mean_per_note"],  # type: ignore[index]
        "one_time_index_cost_total": metrics["one_time_index_cost"]["total_cost"],  # type: ignore[index]
        "failed_calls": metrics["failed_calls"],
    }
    if metrics.get("dataset_version") != _V2:
        return summary

    # v2 additions (T16): aggregate numbers only -- no titles/paths/bodies.
    folded = _folded_section_stats(
        metrics["section_metrics"],  # type: ignore[arg-type]
        sections_per_note=sections_per_note,
    )
    per_split = {"dev": dev_split, "test": test_split, "all": all_split}

    def _v2_harmful(key: str) -> dict[str, object]:
        out = {}
        for name, split in per_split.items():
            h = split["harmful_error"]
            if key == "section":
                b = h["by_new_section"]
                out[name] = {"k": b["k"], "n": b["n"], "upper95": b["upper95"]}
            else:
                out[name] = {"k": h["k"], "n": h["n"], "upper95": h["upper95"]}
        return out

    def _ratio_kn(r: dict[str, object]) -> dict[str, object]:
        return {"k": r["k"], "n": r["n"]}

    summary.update(
        {
            "dataset_version": metrics["dataset_version"],
            "denominator_units": {
                "harmful_error_primary": "new_section（分母=已标注对覆盖的新章节数）",
                "harmful_error_reference": "section_pair（分母=已标注章节对数）",
                "token_cost_mean": "new_section（分母=本次运行判过的新章节数）",
                "token_cost_percentiles": "new_note（每篇新笔记）",
            },
            "section_pair_count": _by_split("n_pairs"),
            "new_section_count": {k: v["section_summary"]["new_section_count"] for k, v in per_split.items()},
            "new_note_count": {k: v["section_summary"]["new_note_count"] for k, v in per_split.items()},
            "n_l3": {k: v["harmful_error"]["n_l3"] for k, v in per_split.items()},
            "n_sections_labeled": {k: v["harmful_error"]["new_section_count"] for k, v in per_split.items()},
            "harmful_error_by_new_section": _v2_harmful("section"),
            "harmful_error_by_pair": _v2_harmful("pair"),
            "per_100_new_sections": {k: v["harmful_error"]["per_100_new_sections"] for k, v in per_split.items()},
            "per_100_new_notes_folded": {
                k: (
                    round(_per_100_notes_folded(v["harmful_error"], sections_per_note), 4)
                    if sections_per_note is not None
                    else None
                )
                for k, v in per_split.items()
            },
            "merge_miss": {k: _ratio_kn(v["miss"]["merge_miss"]) for k, v in per_split.items()},
            "l3_section_miss": {k: _ratio_kn(v["miss"]["l3_section_miss"]) for k, v in per_split.items()},
            "l3_pair_floor": {k: _ratio_kn(v["miss"]["l3_pair_floor"]) for k, v in per_split.items()},
            "merge_proposal_precision": {
                k: _ratio_kn(v["harmful_error"]["merge_proposal_accuracy"]) for k, v in per_split.items()
            },
            "supersede_proposal_precision": {
                k: _ratio_kn(v["harmful_error"]["supersede_proposal_accuracy"]) for k, v in per_split.items()
            },
            "sections_per_note": sections_per_note,
            "sections_per_note_source": sections_per_note_source,
            "eligible_sections_per_note": eligible_sections_per_note,
            "judged_new_section_count": folded["new_section_count"],  # type: ignore[index]
            "token_mean_per_section": folded["token_mean_per_section"],  # type: ignore[index]
            "cost_mean_per_section": folded["cost_mean_per_section"],  # type: ignore[index]
            "token_mean_per_note_scaled": folded["token_mean_per_note_scaled"],  # type: ignore[index]
            "cost_per_100_notes_folded": folded["cost_per_100_notes_folded"],  # type: ignore[index]
            # The v1-shaped "cost_per_100_notes" key above only covers each
            # note's sampled sections in a v2 run; name the one to quote.
            "cost_100_field": "cost_per_100_notes_folded",
            "cost_per_100_notes_folded_status": (
                "已折算" if sections_per_note is not None else "未折算"
            ),
        }
    )
    return summary
