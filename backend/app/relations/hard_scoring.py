"""T18: scoring for the M3 hard sets, and the paired comparison of two runs.

Kept apart from ``scoring.py`` on purpose: that module carries the v1 / v2
numbers M1 was published with, and its output must stay byte-for-byte the
same. This module only adds the hard-set view and imports what it reuses
from there (gold-free helpers: latest judgment per pair, ledger scoping,
per-new-section token / cost, failed calls, model versions).

Hard sets (``revision-v1``, ``planted-v1``) are section pairs whose labels
come from a program (``LabelRecord.annotator == "program"``), not a person.
A program label may accept more than one relation (``LabelRecord.accepted``;
unset means ``[label]``). Only merge / supersede are scored, and the unit is
the new section ``(new_note.note_key, new_section.section_id)``:

  - a pair's prediction is the run's last judgment for it; a failed or
    missing judgment counts as ``none`` (same as ``scoring.py``);
  - a new section is *labeled* when at least one of its pairs has a gold
    label; a pair without one never counts as right or wrong;
  - a new section *should propose* when one of its labeled pairs has an
    ``accepted`` made only of merge / supersede;
  - **harmful (误改)**: a labeled pair of the section is predicted merge /
    supersede and that prediction is not in its ``accepted``.
    k / n with n = labeled new sections, plus the one-sided 95% upper bound;
  - **miss (漏判)**: a should-propose section where no pair whose
    ``accepted`` is only merge / supersede is predicted as one of its
    ``accepted`` relations. k / n with n = should-propose new sections;
  - **unlabeled proposals**: merge / supersede predicted on a pair that has
    no gold label. Only counted, never scored.

On the real replay set (``replay-v2``, gold = the primary annotator, no
``accepted``) harmful and miss are exactly ``scoring.py``'s
``harmful_error.by_new_section`` and ``miss.l3_section_miss``: with
``accepted == [label]``, "prediction not in accepted" is "prediction differs
from gold" and "predicted one of accepted" is "predicted the gold label".
That is what lets :func:`compare_two_runs` work on all three datasets with
one definition.

Per-file view (T24a, ``cluster="candidate-note"``, off by default): the
revision replay's new sections come from few files, and sections of one file
are not independent samples. With the option on, each labeled new section is
put on the file of its labeled pair's candidate note (``candidate.note_key``;
a section whose labeled pairs name several candidate notes counts on each),
and two more numbers are reported next to the per-section ones:

  - **harmful files**: files with at least one harmful new section / files
    with at least one labeled new section (plus the one-sided 95% bound);
  - **missed files**: files where none of their should-propose new sections
    was proposed right / files with at least one should-propose new section.

With the option off nothing in the metrics, the report or the summary changes.
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone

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
from app.relations.scoring import (
    _NON_OFFICIAL_BANNER,
    _failed_call_counts,
    _latest_judgment_by_pair,
    _model_versions,
    _scope_ledger,
    _section_metrics,
)
from app.relations.stats import bootstrap_diff_ci, clopper_pearson_upper, mcnemar_exact

HARD_DATASET_VERSIONS: tuple[str, ...] = ("revision-v1", "planted-v1")
REAL_DATASET_VERSION = "replay-v2"
# Whose labels are gold on each dataset the paired comparison accepts.
GOLD_ANNOTATOR: dict[str, str] = {
    REAL_DATASET_VERSION: "primary",
    "revision-v1": "program",
    "planted-v1": "program",
}
PROGRAM_LABEL_NOTE = "标签由程序给出，不是人工标注"
UNIT_NOTE = (
    "新章节（note_key + section_id）。误改的分母=有标注的新章节数；"
    "漏判的分母=该提合并或取代的新章节数"
)
# Key for labels that carry no ``category``, in the per-category breakdown.
UNCATEGORIZED = "（未分类）"
# T24a: the optional per-file view (see the module docstring).
CLUSTER_CANDIDATE_NOTE = "candidate-note"
CLUSTER_CHOICES: tuple[str, ...] = (CLUSTER_CANDIDATE_NOTE,)
FILE_UNIT_NOTE = (
    "文件（有标注的那一对的候选笔记 candidate.note_key）。按文件误改的分母=有标注的新章节所在的文件数；"
    "按文件漏判的分母=有该提合并或取代的新章节的文件数，一个文件里该提的新章节一个都没提对才算漏判"
)
# Fixed so every comparison report is reproducible; written into the report.
BOOTSTRAP_SEED = 20261207
BOOTSTRAP_ITERS = 10000
BOOTSTRAP_CONFIDENCE = 0.95

SectionKey = tuple[str, str]


# ---------------------------------------------------------------------------
# Shared per-new-section outcome (hard-set scoring and the paired comparison)
# ---------------------------------------------------------------------------


def dataset_version_of(pairs: Sequence[CandidatePair], allowed: Sequence[str]) -> str:
    """The one ``dataset_version`` of ``pairs``; raises ``ValueError`` when
    ``pairs`` is empty, mixes versions, uses one outside ``allowed``, or has a
    pair without both section fields."""
    versions = {pair.dataset_version for pair in pairs}
    if not versions:
        raise ValueError("pairs 为空")
    if len(versions) > 1:
        raise ValueError(f"pairs 混用了多个 dataset_version: {sorted(versions)}")
    (version,) = versions
    if version not in allowed:
        raise ValueError(f"不支持的 dataset_version: {version!r}（只认 {list(allowed)}）")
    for pair in pairs:
        if pair.new_section is None or pair.candidate_section is None:
            raise ValueError(f"{version} 的 pair 缺章节字段: pair_id={pair.pair_id!r}")
    return version


def gold_labels(labels: Sequence[LabelRecord], annotator: str) -> dict[str, LabelRecord]:
    """Latest label per pair from ``annotator`` (``latest_labels``: greatest
    ``labeled_at``, a tie goes to the later record), the same resolution
    ``scoring.py`` uses for the primary annotator."""
    return {
        pair_id: record
        for (pair_id, record_annotator), record in latest_labels(labels).items()
        if record_annotator == annotator
    }


def accepted_relations(record: LabelRecord) -> frozenset[Relation]:
    """Relations counted as right on this pair (``[label]`` when unset)."""
    return frozenset(record.accepted) if record.accepted is not None else frozenset({record.label})


def predicted_relation(pair_id: str, judgment_by_pair: dict[str, PairJudgment]) -> Relation:
    """The run's prediction for one pair; failed or missing reads as ``none``."""
    judgment = judgment_by_pair.get(pair_id)
    if judgment is None or judgment.status == "failed":
        return Relation.NONE
    return judgment.relation


def section_key(pair: CandidatePair) -> SectionKey:
    assert pair.new_section is not None  # dataset_version_of checked this
    return (pair.new_note.note_key, pair.new_section.section_id)


@dataclass(frozen=True)
class SectionOutcome:
    """One run's result on one new section (see the module docstring)."""

    labeled: bool
    harmful: bool
    should_propose: bool
    missed: bool
    unlabeled_l3_proposals: int


def section_outcomes(
    pairs: Sequence[CandidatePair],
    gold: dict[str, LabelRecord],
    judgment_by_pair: dict[str, PairJudgment],
) -> dict[SectionKey, SectionOutcome]:
    """Outcome per new section, in first-appearance order of ``pairs``."""
    grouped: dict[SectionKey, list[CandidatePair]] = {}
    for pair in pairs:
        grouped.setdefault(section_key(pair), []).append(pair)

    outcomes: dict[SectionKey, SectionOutcome] = {}
    for key, members in grouped.items():
        labeled = harmful = should_propose = hit = False
        unlabeled_l3 = 0
        for pair in members:
            predicted = predicted_relation(pair.pair_id, judgment_by_pair)
            record = gold.get(pair.pair_id)
            if record is None:
                if predicted in L3:
                    unlabeled_l3 += 1
                continue
            labeled = True
            accepted = accepted_relations(record)
            if predicted in L3 and predicted not in accepted:
                harmful = True
            if accepted <= L3:
                should_propose = True
                if predicted in accepted:
                    hit = True
        outcomes[key] = SectionOutcome(
            labeled=labeled,
            harmful=harmful,
            should_propose=should_propose,
            missed=should_propose and not hit,
            unlabeled_l3_proposals=unlabeled_l3,
        )
    return outcomes


def _ratio(k: int, n: int) -> dict[str, object]:
    return {"k": k, "n": n, "rate": round(k / n, 4) if n else None}


def summarize_outcomes(outcomes: dict[SectionKey, SectionOutcome]) -> dict[str, object]:
    """Harmful / miss k-n and the unlabeled-proposal count over ``outcomes``."""
    labeled = [outcome for outcome in outcomes.values() if outcome.labeled]
    should_propose = [outcome for outcome in labeled if outcome.should_propose]
    harmful_k = sum(1 for outcome in labeled if outcome.harmful)
    miss_k = sum(1 for outcome in should_propose if outcome.missed)
    harmful = _ratio(harmful_k, len(labeled))
    harmful["upper95"] = clopper_pearson_upper(harmful_k, len(labeled)) if labeled else None
    return {
        "new_section_count": len(outcomes),
        "labeled_new_section_count": len(labeled),
        "should_propose_new_section_count": len(should_propose),
        "harmful": harmful,
        "miss": _ratio(miss_k, len(should_propose)),
        "unlabeled_l3_proposals": sum(outcome.unlabeled_l3_proposals for outcome in outcomes.values()),
    }


@dataclass(frozen=True)
class FileOutcome:
    """One run's result on one file of the per-file view (module docstring)."""

    harmful: bool
    should_propose: bool
    missed: bool


def file_outcomes(
    pairs: Sequence[CandidatePair],
    gold: dict[str, LabelRecord],
    judgment_by_pair: dict[str, PairJudgment],
) -> dict[str, FileOutcome]:
    """Outcome per file (``candidate.note_key`` of a labeled pair), built from
    :func:`section_outcomes`; files in first-appearance order of ``pairs``."""
    sections = section_outcomes(pairs, gold, judgment_by_pair)
    files_of_section: dict[SectionKey, list[str]] = {}
    for pair in pairs:
        if pair.pair_id in gold:
            files = files_of_section.setdefault(section_key(pair), [])
            if pair.candidate.note_key not in files:
                files.append(pair.candidate.note_key)

    per_file: dict[str, list[SectionOutcome]] = {}
    for key, files in files_of_section.items():
        for file_key in files:
            per_file.setdefault(file_key, []).append(sections[key])

    outcomes: dict[str, FileOutcome] = {}
    for file_key, members in per_file.items():
        should = [outcome for outcome in members if outcome.should_propose]
        outcomes[file_key] = FileOutcome(
            harmful=any(outcome.harmful for outcome in members),
            should_propose=bool(should),
            missed=bool(should) and all(outcome.missed for outcome in should),
        )
    return outcomes


def summarize_file_outcomes(outcomes: dict[str, FileOutcome]) -> dict[str, object]:
    """Harmful / missed file counts over ``outcomes`` (every file is labeled)."""
    should_propose = [outcome for outcome in outcomes.values() if outcome.should_propose]
    harmful_k = sum(1 for outcome in outcomes.values() if outcome.harmful)
    harmful = _ratio(harmful_k, len(outcomes))
    harmful["upper95"] = clopper_pearson_upper(harmful_k, len(outcomes)) if outcomes else None
    return {
        "labeled_file_count": len(outcomes),
        "should_propose_file_count": len(should_propose),
        "harmful": harmful,
        "miss": _ratio(sum(1 for outcome in should_propose if outcome.missed), len(should_propose)),
    }


def display_system(system: str) -> str:
    """Report spelling of a system name (data uses ``Bplus``)."""
    return "B+" if system == "Bplus" else system


def run_system(manifest: RunManifest, judgments: Sequence[PairJudgment]) -> str:
    """The system a run's judgments came from (falls back to its manifest)."""
    systems = sorted({judgment.system for judgment in judgments})
    if len(systems) == 1:
        return systems[0]
    if systems:
        return "混合:" + ",".join(systems)
    return str(manifest.config.get("system") or "未知")


def check_run_dataset(manifest: RunManifest, dataset_version: str) -> None:
    """A run whose manifest records a different dataset is refused."""
    recorded = manifest.config.get("dataset_version")
    if recorded is not None and recorded != dataset_version:
        raise ValueError(
            f"运行 {manifest.run_id} 的 dataset_version={recorded!r}，和 pairs 的 {dataset_version!r} 不一致"
        )


def _official_banner(*manifests: RunManifest) -> list[str]:
    if all(manifest.official for manifest in manifests):
        return []
    return [_NON_OFFICIAL_BANNER, ""]


def _format_ratio(ratio: dict[str, object]) -> str:
    k, n, rate = ratio["k"], ratio["n"], ratio["rate"]
    if rate is None:
        return f"{k}/{n}（分母为 0）"
    return f"{k}/{n}（{rate * 100:.1f}%）"  # type: ignore[operator]


def _format_upper(upper: object) -> str:
    return f"{upper * 100:.2f}%" if upper is not None else "（n=0，无法计算）"  # type: ignore[operator]


# ---------------------------------------------------------------------------
# Hard-set scoring (score_hard.py)
# ---------------------------------------------------------------------------


def _score_subset(
    subset: Sequence[CandidatePair],
    gold: dict[str, LabelRecord],
    judgment_by_pair: dict[str, PairJudgment],
    cluster: str | None = None,
) -> dict[str, object]:
    labeled = [pair for pair in subset if pair.pair_id in gold]
    missing = sum(1 for pair in labeled if pair.pair_id not in judgment_by_pair)
    failed = sum(
        1
        for pair in labeled
        if pair.pair_id in judgment_by_pair and judgment_by_pair[pair.pair_id].status == "failed"
    )
    result: dict[str, object] = {
        "n_pairs": len(subset),
        "n_labeled_pairs": len(labeled),
        "n_unlabeled_pairs": len(subset) - len(labeled),
        "missing_judgment_count": missing,
        "failed_judgment_count": failed,
    }
    result.update(summarize_outcomes(section_outcomes(subset, gold, judgment_by_pair)))
    if cluster is not None:
        result["by_file"] = summarize_file_outcomes(file_outcomes(subset, gold, judgment_by_pair))
    return result


def _category_of(record: LabelRecord) -> str:
    return record.category if record.category is not None else UNCATEGORIZED


def _category_subsets(
    pairs: Sequence[CandidatePair], gold: dict[str, LabelRecord]
) -> dict[str, list[CandidatePair]]:
    """Pairs scored under each category: that category's labeled pairs, plus
    the unlabeled pairs of the new sections those labeled pairs sit in (so
    unlabeled proposals are counted per category too). A labeled pair of
    another category is never part of this category's view."""
    sections_by_category: dict[str, set[SectionKey]] = {}
    for pair in pairs:
        record = gold.get(pair.pair_id)
        if record is not None:
            sections_by_category.setdefault(_category_of(record), set()).add(section_key(pair))

    ordered = sorted(category for category in sections_by_category if category != UNCATEGORIZED)
    if UNCATEGORIZED in sections_by_category:
        ordered.append(UNCATEGORIZED)

    subsets: dict[str, list[CandidatePair]] = {}
    for category in ordered:
        sections = sections_by_category[category]
        members: list[CandidatePair] = []
        for pair in pairs:
            record = gold.get(pair.pair_id)
            if record is not None:
                if _category_of(record) == category:
                    members.append(pair)
            elif section_key(pair) in sections:
                members.append(pair)
        subsets[category] = members
    return subsets


def score_hard_run(
    pairs: Sequence[CandidatePair],
    labels: Sequence[LabelRecord],
    judgments: Sequence[PairJudgment],
    ledger: Sequence[UsageRecord],
    prices: dict[str, object],
    *,
    cluster: str | None = None,
) -> dict[str, object]:
    """Score one run on a hard set; see the module docstring for the rules.

    Raises ``ValueError`` unless every pair is a ``revision-v1`` or
    ``planted-v1`` section pair (one dataset only). Gold is the latest
    ``annotator == "program"`` label per pair; other annotators are ignored.
    Token and cost are per judged new section (``scoring._section_metrics``),
    over the ledger rows ``scoring._scope_ledger`` keeps for this run.
    ``cluster="candidate-note"`` adds the per-file view (``by_file`` in every
    split and category, ``cluster`` at the top); ``None`` leaves the result
    exactly as before.
    """
    if cluster is not None and cluster not in CLUSTER_CHOICES:
        raise ValueError(f"不支持的 cluster: {cluster!r}（只认 {list(CLUSTER_CHOICES)}）")
    dataset_version = dataset_version_of(pairs, HARD_DATASET_VERSIONS)
    gold = gold_labels(labels, "program")
    judgment_by_pair = _latest_judgment_by_pair(judgments)
    scoped_ledger = _scope_ledger(
        ledger, judgments=judgments, new_note_keys={pair.new_note.note_key for pair in pairs}
    )

    by_split = {
        "all": _score_subset(list(pairs), gold, judgment_by_pair, cluster),
        "dev": _score_subset([p for p in pairs if p.split == "dev"], gold, judgment_by_pair, cluster),
        "test": _score_subset([p for p in pairs if p.split == "test"], gold, judgment_by_pair, cluster),
    }
    by_category = {
        category: _score_subset(subset, gold, judgment_by_pair, cluster)
        for category, subset in _category_subsets(pairs, gold).items()
    }
    metrics: dict[str, object] = {
        "dataset_version": dataset_version,
        "label_source": "program",
        "n_pairs": len(pairs),
        "by_split": by_split,
        "by_category": by_category,
        "section_metrics": _section_metrics(pairs, judgment_by_pair, scoped_ledger, prices),
        "failed_calls": _failed_call_counts(scoped_ledger),
        "model_versions": _model_versions(scoped_ledger),
    }
    if cluster is not None:
        metrics["cluster"] = {"by": cluster, "unit": FILE_UNIT_NOTE}
    return metrics


def _hard_header(
    metrics: dict[str, object],
    *,
    scored_manifest: RunManifest,
    scored_system: str,
    scoring_manifest: RunManifest,
    pairs_hash: str,
    labels_hash: str,
    price_version: str,
) -> dict[str, object]:
    return {
        "dataset_version": metrics["dataset_version"],
        "label_source": "program",
        "label_source_note": PROGRAM_LABEL_NOTE,
        "denominator_unit": UNIT_NOTE,
        "scored_run_id": scored_manifest.run_id,
        "scored_system": scored_system,
        "scored_git_commit": scored_manifest.git_commit,
        "scored_official": scored_manifest.official,
        "scoring_run_id": scoring_manifest.run_id,
        "scoring_git_commit": scoring_manifest.git_commit,
        "scoring_official": scoring_manifest.official,
        "pairs_sha256": pairs_hash,
        "labels_sha256": labels_hash,
        "price_version": price_version,
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }


def build_hard_report_payload(metrics: dict[str, object], **header: object) -> dict[str, object]:
    """report.json: the provenance header plus the full metrics."""
    payload = _hard_header(metrics, **header)  # type: ignore[arg-type]
    payload["metrics"] = metrics
    return payload


def build_hard_summary(metrics: dict[str, object], **header: object) -> dict[str, object]:
    """The condensed summary: headline counts only (no per-pair data)."""

    def _headline(subset: dict[str, object]) -> dict[str, object]:
        harmful = subset["harmful"]
        headline = {
            "labeled_new_section_count": subset["labeled_new_section_count"],
            "harmful": {"k": harmful["k"], "n": harmful["n"], "upper95": harmful["upper95"]},  # type: ignore[index]
            "miss": {"k": subset["miss"]["k"], "n": subset["miss"]["n"]},  # type: ignore[index]
            "unlabeled_l3_proposals": subset["unlabeled_l3_proposals"],
            "failed_judgment_count": subset["failed_judgment_count"],
            "missing_judgment_count": subset["missing_judgment_count"],
        }
        by_file = subset.get("by_file")
        if by_file is not None:
            file_harmful, file_miss = by_file["harmful"], by_file["miss"]  # type: ignore[index]
            headline["by_file"] = {
                "labeled_file_count": by_file["labeled_file_count"],  # type: ignore[index]
                "should_propose_file_count": by_file["should_propose_file_count"],  # type: ignore[index]
                "harmful": {"k": file_harmful["k"], "n": file_harmful["n"], "upper95": file_harmful["upper95"]},
                "miss": {"k": file_miss["k"], "n": file_miss["n"]},
            }
        return headline

    section_metrics = metrics["section_metrics"]
    summary = _hard_header(metrics, **header)  # type: ignore[arg-type]
    summary.update(
        {
            "n_pairs": metrics["n_pairs"],
            "by_split": {name: _headline(s) for name, s in metrics["by_split"].items()},  # type: ignore[union-attr]
            "by_category": {name: _headline(s) for name, s in metrics["by_category"].items()},  # type: ignore[union-attr]
            "judged_new_section_count": section_metrics["new_section_count"],  # type: ignore[index]
            "token_mean_per_section": section_metrics["token_mean_per_section"],  # type: ignore[index]
            "cost_mean_per_section": section_metrics["cost_mean_per_section"],  # type: ignore[index]
            "failed_calls": metrics["failed_calls"],
        }
    )
    if "cluster" in metrics:
        summary["cluster"] = metrics["cluster"]
    return summary


def render_hard_report_markdown(
    metrics: dict[str, object],
    *,
    scored_manifest: RunManifest,
    scored_system: str,
    scoring_manifest: RunManifest,
    pairs_hash: str,
    labels_hash: str,
    price_version: str,
) -> str:
    """report.md. Counts, hashes and run ids only -- never a title, path or
    any note text (``metrics`` carries none)."""
    lines = _official_banner(scored_manifest, scoring_manifest)
    lines.append("# 难例评分报表（只算合并和取代）")
    lines.append("")
    lines.append(f"- 数据集: {metrics['dataset_version']}")
    lines.append(f"- 标签来源: 程序（annotator=program）。{PROGRAM_LABEL_NOTE}")
    lines.append(f"- 分母单位: {UNIT_NOTE}")
    if "cluster" in metrics:
        lines.append(f"- 按文件口径（--cluster {metrics['cluster']['by']}）: {FILE_UNIT_NOTE}")  # type: ignore[index]
    lines.append(
        f"- 被评运行: run_id=`{scored_manifest.run_id}`，方案={display_system(scored_system)}，"
        f"git_commit=`{scored_manifest.git_commit}`，official=`{scored_manifest.official}`"
    )
    lines.append(
        f"- 评分运行: run_id=`{scoring_manifest.run_id}`，"
        f"git_commit=`{scoring_manifest.git_commit}`，official=`{scoring_manifest.official}`"
    )
    lines.append(f"- pairs_sha256: `{pairs_hash}`")
    lines.append(f"- labels_sha256: `{labels_hash}`")
    model_versions = metrics.get("model_versions") or []
    rendered_models = (
        ", ".join(
            f"{entry['model']}@{entry['prompt_version'] or '(无 prompt_version)'}"
            for entry in model_versions  # type: ignore[union-attr]
        )
        if model_versions
        else "（本run无chat调用记录）"
    )
    lines.append(f"- 模型 / prompt_version: {rendered_models}")
    lines.append(f"- price_version: {price_version}")
    lines.append(f"- 章节对数: {metrics['n_pairs']}")
    lines.append("")

    for key, title in (("all", "全部"), ("dev", "dev"), ("test", "test")):
        subset = metrics["by_split"][key]  # type: ignore[index]
        lines.append(f"## {title}")
        lines.append("")
        lines.extend(_subset_lines(subset))
        lines.append("")

    by_category = metrics["by_category"]
    per_file = "cluster" in metrics
    lines.append("## 按 category")
    lines.append("")
    if by_category:
        header_row = (
            "| category | 有标注的新章节 | 误改 k/n | 误改单侧95%上限 | 该提的新章节 | 漏判 k/n | 对无标注候选提合并/取代 |"
        )
        rule_row = "| --- | --- | --- | --- | --- | --- | --- |"
        if per_file:
            header_row += " 按文件误改 k/n | 按文件漏判 k/n |"
            rule_row += " --- | --- |"
        lines.append(header_row)
        lines.append(rule_row)
        for category, subset in by_category.items():  # type: ignore[union-attr]
            row = (
                f"| {category} | {subset['labeled_new_section_count']} | {_format_ratio(subset['harmful'])} | "
                f"{_format_upper(subset['harmful']['upper95'])} | {subset['should_propose_new_section_count']} | "
                f"{_format_ratio(subset['miss'])} | {subset['unlabeled_l3_proposals']} |"
            )
            if per_file:
                by_file = subset["by_file"]
                row += f" {_format_ratio(by_file['harmful'])} | {_format_ratio(by_file['miss'])} |"
            lines.append(row)
    else:
        lines.append("（没有程序标注）")
    lines.append("")

    section_metrics = metrics["section_metrics"]
    failed_calls = metrics["failed_calls"]
    lines.append("## Token 与费用（每个新章节）")
    lines.append("")
    lines.append(
        f"- 本次运行判过的新章节数: {section_metrics['new_section_count']}；"  # type: ignore[index]
        f"token 均值: {section_metrics['token_mean_per_section']}；"  # type: ignore[index]
        f"费用均值: {section_metrics['cost_mean_per_section']}"  # type: ignore[index]
    )
    lines.append(
        f"- token 总数: {section_metrics['token_total']}；费用总数: {section_metrics['cost_total']}；"  # type: ignore[index]
        f"已定价调用: {section_metrics['cost_priced_call_count']}，"  # type: ignore[index]
        f"未定价调用: {section_metrics['cost_unpriced_call_count']}（未定价的不计入费用）"  # type: ignore[index]
    )
    lines.append(
        f"- 失败调用数: chat {failed_calls['chat_failed']}/{failed_calls['chat_total']}，"  # type: ignore[index]
        f"embedding {failed_calls['embedding_failed']}/{failed_calls['embedding_total']}"  # type: ignore[index]
    )
    lines.append("")
    return "\n".join(lines) + "\n"


def _subset_lines(subset: dict[str, object]) -> list[str]:
    harmful = subset["harmful"]
    lines = [
        f"- 章节对数: {subset['n_pairs']}；有标注: {subset['n_labeled_pairs']}；无标注: {subset['n_unlabeled_pairs']}",
        f"- 新章节数: {subset['new_section_count']}；有标注的新章节数: {subset['labeled_new_section_count']}；"
        f"该提合并或取代的新章节数: {subset['should_propose_new_section_count']}",
        f"- 已标注对中缺失判断（run 没产出）: {subset['missing_judgment_count']}；"
        f"失败判断（status=failed）: {subset['failed_judgment_count']}（都按 none 计）",
        f"- 误改（有标注的对被判成合并或取代，且不在 accepted 里）: {_format_ratio(harmful)}；"  # type: ignore[arg-type]
        f"单侧95%上限: {_format_upper(harmful['upper95'])}",  # type: ignore[index]
        f"- 漏判（该提的新章节里，没有一对被判成 accepted 里的关系）: {_format_ratio(subset['miss'])}",  # type: ignore[arg-type]
        f"- 对没有标注的候选提了合并或取代（只计数，不算对错）: {subset['unlabeled_l3_proposals']}",
    ]
    by_file = subset.get("by_file")
    if by_file is not None:
        lines.append(
            f"- 按文件: 有标注的文件数: {by_file['labeled_file_count']}；"  # type: ignore[index]
            f"有该提新章节的文件数: {by_file['should_propose_file_count']}"  # type: ignore[index]
        )
        lines.append(
            f"- 按文件误改（出现误改的文件）: {_format_ratio(by_file['harmful'])}；"  # type: ignore[index]
            f"单侧95%上限: {_format_upper(by_file['harmful']['upper95'])}"  # type: ignore[index]
        )
        lines.append(
            f"- 按文件漏判（该提的新章节一个都没提对的文件）: {_format_ratio(by_file['miss'])}"  # type: ignore[index]
        )
    return lines


# ---------------------------------------------------------------------------
# Paired comparison of two runs (compare_runs.py)
# ---------------------------------------------------------------------------


def _paired_table(
    errors_a: list[bool], errors_b: list[bool], *, seed: int, iters: int
) -> dict[str, object]:
    """2x2 table, exact McNemar p and bootstrap CI of rate(A) - rate(B) for
    one 0/1 error per new section, paired by index."""
    n = len(errors_a)
    both_wrong = sum(1 for a, b in zip(errors_a, errors_b) if a and b)
    only_a = sum(1 for a, b in zip(errors_a, errors_b) if a and not b)
    only_b = sum(1 for a, b in zip(errors_a, errors_b) if b and not a)
    both_right = n - both_wrong - only_a - only_b
    k_a = both_wrong + only_a
    k_b = both_wrong + only_b
    ci: list[float] | None = None
    if n:
        lower, upper = bootstrap_diff_ci(
            [int(e) for e in errors_a],
            [int(e) for e in errors_b],
            iters=iters,
            seed=seed,
            confidence=BOOTSTRAP_CONFIDENCE,
        )
        ci = [lower, upper]
    return {
        "n": n,
        "a": _ratio(k_a, n),
        "b": _ratio(k_b, n),
        "table": {
            "both_wrong": both_wrong,
            "only_a_wrong": only_a,
            "only_b_wrong": only_b,
            "both_right": both_right,
        },
        "mcnemar_p": mcnemar_exact(only_a, only_b),
        "rate_diff_a_minus_b": round((k_a - k_b) / n, 4) if n else None,
        "bootstrap_ci_a_minus_b": ci,
    }


def compare_two_runs(
    pairs: Sequence[CandidatePair],
    labels: Sequence[LabelRecord],
    judgments_a: Sequence[PairJudgment],
    judgments_b: Sequence[PairJudgment],
    *,
    seed: int = BOOTSTRAP_SEED,
    iters: int = BOOTSTRAP_ITERS,
) -> dict[str, object]:
    """Paired comparison of runs A and B on the same pairs.

    Works on ``replay-v2`` (gold = primary) and the two hard sets (gold =
    program). Per new section, both runs get the same two outcomes as hard-set
    scoring: harmful (over labeled new sections) and missed (over
    should-propose new sections only). Each gets a 2x2 table, the exact
    McNemar p (discordant cells ``only_a_wrong`` / ``only_b_wrong``) and a
    bootstrap CI of the rate difference A - B with a fixed seed. Pairs a run
    has no judgment for (or a failed one) count as ``none``; how many each run
    is missing is reported.
    """
    dataset_version = dataset_version_of(pairs, tuple(GOLD_ANNOTATOR))
    annotator = GOLD_ANNOTATOR[dataset_version]
    gold = gold_labels(labels, annotator)
    by_pair_a = _latest_judgment_by_pair(judgments_a)
    by_pair_b = _latest_judgment_by_pair(judgments_b)
    outcomes_a = section_outcomes(pairs, gold, by_pair_a)
    outcomes_b = section_outcomes(pairs, gold, by_pair_b)

    # labeled / should_propose depend on gold only, so A and B agree on them.
    labeled_keys = [key for key, outcome in outcomes_a.items() if outcome.labeled]
    should_keys = [key for key in labeled_keys if outcomes_a[key].should_propose]

    def _failed(by_pair: dict[str, PairJudgment]) -> int:
        return sum(
            1 for pair in pairs if pair.pair_id in by_pair and by_pair[pair.pair_id].status == "failed"
        )

    pair_ids = {pair.pair_id for pair in pairs}
    return {
        "dataset_version": dataset_version,
        "label_source": annotator,
        "new_section_count": len(outcomes_a),
        "labeled_new_section_count": len(labeled_keys),
        "should_propose_new_section_count": len(should_keys),
        "coverage": {
            "n_pairs": len(pairs),
            "missing_a": len(pair_ids - by_pair_a.keys()),
            "missing_b": len(pair_ids - by_pair_b.keys()),
            "failed_a": _failed(by_pair_a),
            "failed_b": _failed(by_pair_b),
        },
        "harmful": _paired_table(
            [outcomes_a[key].harmful for key in labeled_keys],
            [outcomes_b[key].harmful for key in labeled_keys],
            seed=seed,
            iters=iters,
        ),
        "miss": _paired_table(
            [outcomes_a[key].missed for key in should_keys],
            [outcomes_b[key].missed for key in should_keys],
            seed=seed,
            iters=iters,
        ),
        "unlabeled_l3_proposals": {
            "a": sum(outcome.unlabeled_l3_proposals for outcome in outcomes_a.values()),
            "b": sum(outcome.unlabeled_l3_proposals for outcome in outcomes_b.values()),
        },
        "bootstrap": {"seed": seed, "iters": iters, "confidence": BOOTSTRAP_CONFIDENCE},
    }


def _run_header(manifest: RunManifest, system: str) -> dict[str, object]:
    return {
        "run_id": manifest.run_id,
        "system": system,
        "system_display": display_system(system),
        "git_commit": manifest.git_commit,
        "official": manifest.official,
    }


def build_compare_payload(
    result: dict[str, object],
    *,
    manifest_a: RunManifest,
    system_a: str,
    manifest_b: RunManifest,
    system_b: str,
    compare_manifest: RunManifest,
    pairs_hash: str,
    labels_hash: str,
) -> dict[str, object]:
    """compare.json: both runs' id / system / code version, then the result."""
    return {
        "run_a": _run_header(manifest_a, system_a),
        "run_b": _run_header(manifest_b, system_b),
        "compare_run_id": compare_manifest.run_id,
        "compare_git_commit": compare_manifest.git_commit,
        "compare_official": compare_manifest.official,
        "pairs_sha256": pairs_hash,
        "labels_sha256": labels_hash,
        "denominator_unit": UNIT_NOTE,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "result": result,
    }


def render_compare_markdown(
    result: dict[str, object],
    *,
    manifest_a: RunManifest,
    system_a: str,
    manifest_b: RunManifest,
    system_b: str,
    compare_manifest: RunManifest,
    pairs_hash: str,
    labels_hash: str,
) -> str:
    """compare.md. Counts, hashes and run ids only."""
    name_a, name_b = display_system(system_a), display_system(system_b)
    if result["label_source"] == "program":
        source = f"程序（annotator=program）。{PROGRAM_LABEL_NOTE}"
    else:
        source = f"人工标注（annotator={result['label_source']}）"
    bootstrap = result["bootstrap"]
    coverage = result["coverage"]

    lines = _official_banner(manifest_a, manifest_b, compare_manifest)
    lines.append("# 两次运行配对比较")
    lines.append("")
    lines.append(f"- 数据集: {result['dataset_version']}")
    lines.append(f"- 金标来源: {source}")
    lines.append(f"- 分母单位: {UNIT_NOTE}")
    for label, manifest, name in (("A", manifest_a, name_a), ("B", manifest_b, name_b)):
        lines.append(
            f"- 运行 {label}: run_id=`{manifest.run_id}`，方案={name}，"
            f"代码版本 git_commit=`{manifest.git_commit}`，official=`{manifest.official}`"
        )
    lines.append(
        f"- 比较运行: run_id=`{compare_manifest.run_id}`，"
        f"git_commit=`{compare_manifest.git_commit}`，official=`{compare_manifest.official}`"
    )
    lines.append(f"- pairs_sha256: `{pairs_hash}`")
    lines.append(f"- labels_sha256: `{labels_hash}`")
    lines.append(
        f"- 自助法: 随机种子={bootstrap['seed']}，重抽次数={bootstrap['iters']}，"  # type: ignore[index]
        f"置信水平={bootstrap['confidence']}"  # type: ignore[index]
    )
    lines.append(
        f"- 新章节数: {result['new_section_count']}；有标注的新章节数: {result['labeled_new_section_count']}；"
        f"该提合并或取代的新章节数: {result['should_propose_new_section_count']}"
    )
    lines.append(
        f"- 判断覆盖: 章节对 {coverage['n_pairs']}；"  # type: ignore[index]
        f"A 缺 {coverage['missing_a']} 对、失败 {coverage['failed_a']} 对；"  # type: ignore[index]
        f"B 缺 {coverage['missing_b']} 对、失败 {coverage['failed_b']} 对（缺的和失败的都按 none 算）"  # type: ignore[index]
    )
    lines.append(
        f"- 对没有标注的候选提了合并或取代（只计数）: A {result['unlabeled_l3_proposals']['a']}，"  # type: ignore[index]
        f"B {result['unlabeled_l3_proposals']['b']}"  # type: ignore[index]
    )
    lines.append("")

    for key, title in (
        ("harmful", "误改（按新章节，分母=有标注的新章节数）"),
        ("miss", "漏判（只在该提合并或取代的新章节上算）"),
    ):
        table = result[key]
        cells = table["table"]  # type: ignore[index]
        lines.append(f"## {title}")
        lines.append("")
        lines.append(f"- A（{name_a}）: {_format_ratio(table['a'])}；B（{name_b}）: {_format_ratio(table['b'])}")  # type: ignore[index]
        lines.append("")
        lines.append(f"| 四格表（n={table['n']}） | 两个都错 | 只有 A 错 | 只有 B 错 | 两个都对 |")  # type: ignore[index]
        lines.append("| --- | --- | --- | --- | --- |")
        lines.append(
            f"| 新章节数 | {cells['both_wrong']} | {cells['only_a_wrong']} | "
            f"{cells['only_b_wrong']} | {cells['both_right']} |"
        )
        lines.append("")
        lines.append(f"- 精确 McNemar p 值（只有 A 错 vs 只有 B 错）: {table['mcnemar_p']:.4g}")  # type: ignore[index]
        ci = table["bootstrap_ci_a_minus_b"]  # type: ignore[index]
        diff = table["rate_diff_a_minus_b"]  # type: ignore[index]
        if ci is None:
            lines.append("- 比率差（A−B）: 分母为 0，不计算")
        else:
            lines.append(
                f"- 比率差（A−B）: {diff:.4f}；自助法 {bootstrap['confidence'] * 100:.0f}% 区间: "  # type: ignore[index]
                f"[{ci[0]:.4f}, {ci[1]:.4f}]"
            )
        lines.append("")
    return "\n".join(lines) + "\n"
