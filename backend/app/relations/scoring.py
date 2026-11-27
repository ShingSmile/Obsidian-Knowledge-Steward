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

Design-doc cross-references (see docs/理想设计方案.md §7.5/§7.6, and the T09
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
    """
    gold = _gold_map(labels)
    judgment_by_pair = _latest_judgment_by_pair(judgments)

    new_note_keys = {pair.new_note.note_key for pair in pairs}
    scoped_ledger = _scope_ledger(ledger, judgments=judgments, new_note_keys=new_note_keys)

    by_split = {
        "dev": _score_subset([p for p in pairs if p.split == "dev"], gold, judgment_by_pair),
        "test": _score_subset([p for p in pairs if p.split == "test"], gold, judgment_by_pair),
        "all": _score_subset(list(pairs), gold, judgment_by_pair),
    }

    cost_stats = dict(summarize(scoped_ledger, prices, kinds=("chat", "embedding")))
    cost_stats["note"] = (
        "call_count/priced_call_count/unpriced_call_count/total_cost 里含建库一次性"
        "向量化成本（见 one_time_index_cost，不重复计入）；"
        "mean/p50/p95/cost_per_100_notes 只按 new_note_key 分组，"
        "已自动排除没有 new_note_key 的一次性建库调用。"
    )

    return {
        "n_pairs": len(pairs),
        "by_split": by_split,
        "tokens": _token_stats(scoped_ledger),
        "cost": cost_stats,
        "one_time_index_cost": _one_time_index_cost(scoped_ledger, prices),
        "failed_calls": _failed_call_counts(scoped_ledger),
        "model_versions": _model_versions(scoped_ledger),
    }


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
) -> dict[str, object]:
    labeled = [pair for pair in subset if pair.pair_id in gold]
    n_unlabeled = len(subset) - len(labeled)

    confusion = _empty_confusion()
    missing_judgment_count = 0
    failed_judgment_count = 0
    rows: list[tuple[Relation, Relation, str]] = []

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
        rows.append((gold_relation, pred_relation, pair.new_note.note_key))

    n_labeled = len(labeled)

    return {
        "n_pairs": len(subset),
        "n_labeled": n_labeled,
        "n_unlabeled": n_unlabeled,
        "unlabeled_label": _UNLABELED_LABEL,
        "missing_judgment_count": missing_judgment_count,
        "failed_judgment_count": failed_judgment_count,
        "confusion_matrix": confusion,
        "precision_recall": _precision_recall(confusion),
        "harmful_error": _harmful_error(rows, n_labeled=n_labeled),
        "miss": _miss_rates(confusion),
    }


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
    rows: list[tuple[Relation, Relation, str]],
    *,
    n_labeled: int,
) -> dict[str, object]:
    harmful_rows = [(g, p) for (g, p, _note) in rows if p in L3 and p != g]
    k = len(harmful_rows)

    merge_proposals = [(g, p) for (g, p, _note) in rows if p == Relation.MERGE]
    supersede_proposals = [(g, p) for (g, p, _note) in rows if p == Relation.SUPERSEDE]
    merge_correct = sum(1 for g, p in merge_proposals if g == p)
    supersede_correct = sum(1 for g, p in supersede_proposals if g == p)

    distinct_notes = {note for (_g, _p, note) in rows}
    per_100_new_notes = (k / len(distinct_notes) * 100) if distinct_notes else 0.0

    return {
        "k": k,
        "n": n_labeled,
        "rate": round(k / n_labeled, 4) if n_labeled else None,
        "upper95": clopper_pearson_upper(k, n_labeled) if n_labeled > 0 else None,
        "new_note_count": len(distinct_notes),
        "per_100_new_notes": round(per_100_new_notes, 4),
        "merge_proposal_accuracy": _ratio(merge_correct, len(merge_proposals)),
        "supersede_proposal_accuracy": _ratio(supersede_correct, len(supersede_proposals)),
    }


def _miss_rates(confusion: dict[str, dict[str, int]]) -> dict[str, dict[str, object]]:
    link = Relation.LINK.value
    supersede = Relation.SUPERSEDE.value
    none = Relation.NONE.value

    link_total = sum(confusion[link].values())
    link_miss_k = confusion[link][none]

    supersede_total = sum(confusion[supersede].values())
    supersede_miss_k = supersede_total - confusion[supersede][supersede]

    predicted_none_total = sum(confusion[g][none] for g in _RELATION_VALUES)
    predicted_none_wrong = predicted_none_total - confusion[none][none]

    return {
        "link_miss": _ratio(link_miss_k, link_total),
        "supersede_miss": _ratio(supersede_miss_k, supersede_total),
        "miss_rate": _ratio(predicted_none_wrong, predicted_none_total),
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
    """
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
        lines.append(f"- miss_rate（判为不动的对中金标不是不动）: {_format_ratio(miss['miss_rate'])}")
        lines.append("")

    cost = metrics["cost"]
    tokens = metrics["tokens"]
    one_time = metrics["one_time_index_cost"]
    failed_calls = metrics["failed_calls"]

    lines.append("## Token 与费用")
    lines.append("")
    lines.append(
        f"- B_tok（每篇新笔记 input+output，note_count={tokens['note_count']}）: "
        f"mean={tokens['mean_per_note']}，p50={tokens['p50_per_note']}，"
        f"p95={tokens['p95_per_note']}，缓存命中token均值={tokens['mean_cached_per_note']}"
    )
    lines.append(
        f"- cost_100（判断调用+新笔记自身向量化，100x每篇均值）: {cost['cost_per_100_notes']}"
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
) -> dict[str, object]:
    """The JSON twin of ``render_score_report_markdown`` (for report.json):
    same two-manifest provenance header, plus the full ``metrics`` dict
    verbatim."""
    return {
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


def build_summary(
    metrics: dict[str, object],
    *,
    scored_manifest: RunManifest,
    scoring_manifest: RunManifest,
    pairs_hash: str,
    labels_hash: str,
    price_version: str,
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

    return {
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
