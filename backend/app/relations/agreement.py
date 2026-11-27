"""T09: inter-annotator agreement (backend/app/relations/agreement.py).

``agreement()`` compares the primary annotator's labels against the second
annotator's labels on whichever pairs both annotators labeled (design doc
§7.3: "抽 50-100 对，请另一位同学独立标注，算一致率... 这个数字是系统成绩
的参照上限"). It reports:
  - the raw agreement rate (k/n over the pairs both annotators labeled);
  - Cohen's kappa (chance-corrected agreement);
  - the full primary x second confusion matrix;
  - agreement stratified by the primary annotator's label (task card: "按
    作者标签分层的一致率" -- design doc §7.3 ties the primary label to
    author intent, so this reads as "how well does the second annotator
    reproduce the author's intent, broken down by what that intent was").

Like ``scoring.score_run``, this is a pure function over in-memory label
records; ``render_agreement_markdown`` layers file-hash provenance on top
for ``eval/relations/agreement.py`` to write out, plus its own run's
manifest (2026-11-27 审查补充: ``agreement.py`` calls
``start_manifest(new_run_id("agreement"), ...)`` on itself the same way
``score.py`` does, so an agreement report is just as traceable/non-official
-flaggable as a score report).
"""
from __future__ import annotations

from collections.abc import Sequence

from app.relations.contracts import LabelRecord, Relation, RunManifest
from app.relations.jsonl import latest_labels

_RELATION_VALUES: list[str] = [relation.value for relation in Relation]
_NON_OFFICIAL_BANNER = "非正式（工作区有未提交改动）"


def agreement(primary: Sequence[LabelRecord], second: Sequence[LabelRecord]) -> dict[str, object]:
    """Compare two annotators' labels; see module docstring for the numbers.

    ``primary``/``second`` are each a single annotator's raw label stream
    (``latest_labels()`` resolves re-labels within each one independently,
    then only records whose ``annotator`` field matches the expected role
    are kept -- a record with the wrong annotator value is dropped rather
    than silently mixed in).
    """
    primary_map = _label_map(primary, annotator="primary")
    second_map = _label_map(second, annotator="second")

    primary_ids = set(primary_map)
    second_ids = set(second_map)
    common_ids = sorted(primary_ids & second_ids)
    n_common = len(common_ids)

    confusion = _empty_confusion()
    agree_k = 0
    for pair_id in common_ids:
        primary_label = primary_map[pair_id].label
        second_label = second_map[pair_id].label
        confusion[primary_label.value][second_label.value] += 1
        if primary_label == second_label:
            agree_k += 1

    stratified: dict[str, dict[str, object]] = {}
    for relation in Relation:
        stratum_ids = [pid for pid in common_ids if primary_map[pid].label == relation]
        matched = sum(1 for pid in stratum_ids if second_map[pid].label == relation)
        stratified[relation.value] = _ratio(matched, len(stratum_ids))

    return {
        "n_primary": len(primary_map),
        "n_second": len(second_map),
        "n_common": n_common,
        "primary_only_count": len(primary_ids - second_ids),
        "second_only_count": len(second_ids - primary_ids),
        "raw_agreement": _ratio(agree_k, n_common),
        "cohen_kappa": _cohen_kappa(confusion, n_common),
        "confusion_matrix": confusion,
        "stratified_by_primary_label": stratified,
    }


def _label_map(records: Sequence[LabelRecord], *, annotator: str) -> dict[str, LabelRecord]:
    resolved = latest_labels(records)
    return {
        pair_id: record
        for (pair_id, record_annotator), record in resolved.items()
        if record_annotator == annotator
    }


def _empty_confusion() -> dict[str, dict[str, int]]:
    return {primary: {second: 0 for second in _RELATION_VALUES} for primary in _RELATION_VALUES}


def _cohen_kappa(confusion: dict[str, dict[str, int]], n: int) -> float | None:
    if n == 0:
        return None

    observed = sum(confusion[v][v] for v in _RELATION_VALUES) / n
    expected = 0.0
    for value in _RELATION_VALUES:
        primary_marginal = sum(confusion[value][second] for second in _RELATION_VALUES) / n
        second_marginal = sum(confusion[primary][value] for primary in _RELATION_VALUES) / n
        expected += primary_marginal * second_marginal

    if expected >= 1.0:
        # Degenerate: both annotators always pick the same single category,
        # so there is no disagreement possible to correct for by chance.
        return 1.0 if observed >= 1.0 else 0.0
    return round((observed - expected) / (1.0 - expected), 6)


def _ratio(k: int, n: int) -> dict[str, object]:
    return {"k": k, "n": n, "rate": round(k / n, 4) if n else None}


def _format_ratio(ratio: dict[str, object]) -> str:
    k, n, rate = ratio["k"], ratio["n"], ratio["rate"]
    if rate is None:
        return f"{k}/{n}（无标注）"
    return f"{k}/{n}（{rate * 100:.1f}%）"


def render_agreement_markdown(
    result: dict[str, object],
    *,
    scoring_manifest: RunManifest,
    pairs_total: int,
    pairs_hash: str,
    primary_hash: str,
    second_hash: str,
    orphan_second_count: int = 0,
) -> str:
    """Render ``agreement()``'s output as Markdown. Contains only relation
    names, counts and file hashes -- no pair_id, note title, path or body
    (task card: 摘要/报表 must never leak those).

    ``scoring_manifest`` is this ``agreement.py`` invocation's own run
    (2026-11-27 审查补充; there is no separate "被评运行" here the way
    ``score.py`` has one -- agreement compares two annotators, not a
    system run). If it is not official, the *first line* is the same
    non-official banner ``score.py``'s report uses.
    """
    lines: list[str] = []
    if not scoring_manifest.official:
        lines.append(_NON_OFFICIAL_BANNER)
        lines.append("")

    lines.append("# Relation 一致率报表")
    lines.append("")
    lines.append(
        f"- 评分运行: run_id=`{scoring_manifest.run_id}`，"
        f"git_commit=`{scoring_manifest.git_commit}`，official=`{scoring_manifest.official}`"
    )
    lines.append(f"- pairs_sha256: `{pairs_hash}`")
    lines.append(f"- primary_labels_sha256: `{primary_hash}`")
    lines.append(f"- second_labels_sha256: `{second_hash}`")
    lines.append(
        f"- 候选对总数（N_pairs）: {pairs_total}；其中第二标注覆盖（N_second）: {result['n_second']}"
    )
    if orphan_second_count:
        lines.append(f"- 警告: 第二标注中有 {orphan_second_count} 对不在候选对集合内")
    lines.append(
        f"- primary 标注数: {result['n_primary']}；"
        f"仅 primary 标注（second 未覆盖）: {result['primary_only_count']}；"
        f"仅 second 标注（primary 未覆盖，不计入一致率分母）: {result['second_only_count']}"
    )
    lines.append("")

    lines.append("## 原始一致率")
    lines.append("")
    lines.append(f"- 一致 k/n（分母=两人都标注的对数）: {_format_ratio(result['raw_agreement'])}")
    kappa = result["cohen_kappa"]
    kappa_text = f"{kappa:.4f}" if kappa is not None else "（n=0，无法计算）"
    lines.append(f"- Cohen's kappa: {kappa_text}")
    lines.append("")

    lines.append("## 两人混淆矩阵（行=primary，列=second）")
    lines.append("")
    header = "| primary \\ second | " + " | ".join(_RELATION_VALUES) + " |"
    lines.append(header)
    lines.append("| --- | " + " | ".join(["---"] * len(_RELATION_VALUES)) + " |")
    confusion = result["confusion_matrix"]
    for primary_relation in _RELATION_VALUES:
        row = confusion[primary_relation]  # type: ignore[index]
        lines.append(
            f"| {primary_relation} | " + " | ".join(str(row[v]) for v in _RELATION_VALUES) + " |"
        )
    lines.append("")

    lines.append("## 按作者标签（primary 标注）分层的一致率")
    lines.append("")
    lines.append("| primary 标签 | second 一致 k/n |")
    lines.append("| --- | --- |")
    stratified = result["stratified_by_primary_label"]
    for relation in _RELATION_VALUES:
        lines.append(f"| {relation} | {_format_ratio(stratified[relation])} |")  # type: ignore[index]
    lines.append("")

    return "\n".join(lines) + "\n"
