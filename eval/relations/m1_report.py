"""T10: merge per-run scoring results into the M1 baseline report.

    m1_report.py --score A1=<score_dir> --score A2=<score_dir> --score B=<score_dir> \
        --out <dir> [--prices <prices.json>]

Each ``<score_dir>`` is one ``score.py`` output directory (it must hold that
run's ``report.json``). Writes ``<out>/report.md`` (the merged error
distribution report) and ``<out>/m1-baseline-summary.json`` (the
checked-in-able summary), and prints ``metrics_sha256=<hex>``. Refuses to
overwrite either output file if it already exists.

Only relation names, counts, hashes and run ids ever reach the outputs or
stdout -- never a note title, path or body (``metrics`` carries none to
begin with), and not even the path of the sections-per-note file: only its
sha256, parsed out of ``score.py``'s ``sections_per_note_source``.

``metrics_sha256`` covers nothing but the scoring numbers::

    sha256(json.dumps({system: report_json["metrics"], ...}, sort_keys=True,
                      ensure_ascii=False, separators=(",", ":")).encode("utf-8"))

so re-scoring the same judging runs with the same inputs gives the same
hash, even though every re-score has a new scoring run_id and timestamp.

Every result must be a v2 (section-pair) scoring with T10's per-section
miss keys, and all results must agree on pairs/labels hashes, price
version and folding factor -- a merged table across different inputs is
refused rather than printed.

See ``.handover/modules/relation/tasks/T10-M1基线运行与收口.md`` and
``eval/relations/m1_baseline.sh`` (which calls this after ``score.py``).
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import re
import sys

ROOT_DIR = Path(__file__).resolve().parents[2]
BACKEND_DIR = ROOT_DIR / "backend"
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.relations.contracts import L3, Relation  # noqa: E402
from app.relations.manifest import sha256_file  # noqa: E402

REPORT_FILENAME = "report.md"
SUMMARY_FILENAME = "m1-baseline-summary.json"

_RELATIONS: list[str] = [relation.value for relation in Relation]
_L3_VALUES: frozenset[str] = frozenset(relation.value for relation in L3)
_SPLITS: tuple[tuple[str, str], ...] = (("all", "全量"), ("dev", "dev"), ("test", "test"))
_BANNER = "非正式（至少一个被评运行或评分运行不是 official：工作区有未提交改动）"
_V2 = "replay-v2"
_SHA256_IN_SOURCE = re.compile(r"sha256=([0-9a-f]{64})")
METRICS_SHA256_RECIPE = (
    "sha256(json.dumps({方案名: report.json['metrics']}, sort_keys=True, ensure_ascii=False, "
    "separators=(',', ':')).encode('utf-8'))"
)

# Table 1 rows: (summary key, label). Ratios are {"k","n"} (+"upper95").
_MAIN_ROWS: tuple[tuple[str, str], ...] = (
    ("harmful_by_new_section", "误改·按新章节 k/n（主口径）"),
    ("harmful_by_new_section.upper95", "误改·按新章节 单侧95%上限"),
    ("harmful_by_pair", "误改·按对 k/n（参考）"),
    ("merge_proposal_precision", "合并提案提对 k/n"),
    ("supersede_proposal_precision", "取代提案提对 k/n"),
    ("merge_miss", "漏判·合并（按对：金标合并未判合并）"),
    ("supersede_miss", "漏判·取代（按对：金标取代未判取代）"),
    ("l3_section_miss", "漏判·合并/取代（按新章节）"),
    ("link_miss", "漏判·互链判成不动"),
    ("miss_rate", "miss_rate（判为不动的对中金标不是不动）"),
    ("failed_judgment_count", "失败判断数（按不动计分）"),
    ("missing_judgment_count", "缺失判断数（按不动计分）"),
)


def metrics_sha256(results: dict[str, dict[str, object]]) -> str:
    """sha256 over every result's ``metrics`` only (see module docstring)."""
    payload = {name: results[name]["metrics"] for name in sorted(results)}
    serialized = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def load_score_result(score_dir: Path) -> dict[str, object]:
    """Read ``<score_dir>/report.json``; adds ``report_json_sha256``."""
    report_path = Path(score_dir) / "report.json"
    if not report_path.exists():
        raise ValueError(f"评分结果缺少 report.json: {report_path}")
    payload = json.loads(report_path.read_text(encoding="utf-8"))
    payload["report_json_sha256"] = sha256_file(report_path)
    return payload


def _check_result_shape(name: str, result: dict[str, object]) -> None:
    metrics = result.get("metrics")
    if not isinstance(metrics, dict):
        raise ValueError(f"{name}: report.json 缺少 metrics")
    if metrics.get("dataset_version") != _V2:
        raise ValueError(f"{name}: 不是 {_V2} 的评分结果（dataset_version={metrics.get('dataset_version')!r}）")
    for split, _title in _SPLITS:
        miss = metrics["by_split"][split]["miss"]
        if "l3_section_miss" not in miss or "l3_pair_floor" not in miss:
            raise ValueError(f"{name}: {split} 缺少 l3_section_miss / l3_pair_floor（评分代码早于 T10？）")


def _source_sha256(source: object) -> str | None:
    if not isinstance(source, str):
        return None
    match = _SHA256_IN_SOURCE.search(source)
    return match.group(1) if match else None


def _common(results: dict[str, dict[str, object]], label: str, getter) -> object:  # noqa: ANN001
    """The one value every result agrees on for ``getter``; raises if not."""
    values = {name: getter(result) for name, result in results.items()}
    distinct = {json.dumps(value, sort_keys=True, ensure_ascii=False) for value in values.values()}
    if len(distinct) != 1:
        rendered = "；".join(f"{name}={json.dumps(value, ensure_ascii=False)}" for name, value in sorted(values.items()))
        raise ValueError(f"{label} 在各评分结果里不一致: {rendered}")
    return next(iter(values.values()))


def _kn(ratio: dict[str, object]) -> dict[str, object]:
    return {"k": ratio["k"], "n": ratio["n"]}


def _dataset_facts(metrics: dict[str, object], split: str) -> dict[str, object]:
    block = metrics["by_split"][split]  # type: ignore[index]
    harmful = block["harmful_error"]
    return {
        "n_pairs": block["n_pairs"],
        "n_labeled": block["n_labeled"],
        "n_unlabeled": block["n_unlabeled"],
        "new_section_count": block["section_summary"]["new_section_count"],
        "new_note_count": block["section_summary"]["new_note_count"],
        "n_sections_labeled": harmful["new_section_count"],
        "n_l3": harmful["n_l3"],
        "l3_pair_floor": _kn(block["miss"]["l3_pair_floor"]),
    }


def _main_row(metrics: dict[str, object], split: str) -> dict[str, object]:
    block = metrics["by_split"][split]  # type: ignore[index]
    harmful = block["harmful_error"]
    by_section = harmful["by_new_section"]
    miss = block["miss"]
    return {
        "harmful_by_new_section": {"k": by_section["k"], "n": by_section["n"], "upper95": by_section["upper95"]},
        "harmful_by_pair": {"k": harmful["k"], "n": harmful["n"], "upper95": harmful["upper95"]},
        "merge_proposal_precision": _kn(harmful["merge_proposal_accuracy"]),
        "supersede_proposal_precision": _kn(harmful["supersede_proposal_accuracy"]),
        "merge_miss": _kn(miss["merge_miss"]),
        "supersede_miss": _kn(miss["supersede_miss"]),
        "l3_section_miss": _kn(miss["l3_section_miss"]),
        "link_miss": _kn(miss["link_miss"]),
        "miss_rate": _kn(miss["miss_rate"]),
        "failed_judgment_count": block["failed_judgment_count"],
        "missing_judgment_count": block["missing_judgment_count"],
    }


def _error_cells(metrics: dict[str, object], split: str) -> dict[str, int]:
    """Off-diagonal confusion cells, ``"gold->pred": count``, fixed order."""
    confusion = metrics["by_split"][split]["confusion_matrix"]  # type: ignore[index]
    return {
        f"{gold}->{pred}": confusion[gold][pred]
        for gold in _RELATIONS
        for pred in _RELATIONS
        if gold != pred
    }


def _harmful_cells() -> list[str]:
    return [f"{gold}->{pred}" for gold in _RELATIONS for pred in _RELATIONS if gold != pred and pred in _L3_VALUES]


def _cost_row(metrics: dict[str, object], sections_per_note: float | None) -> dict[str, object]:
    section = metrics["section_metrics"]  # type: ignore[index]
    failed = metrics["failed_calls"]  # type: ignore[index]
    token_mean = section["token_mean_per_section"]
    cost_mean = section["cost_mean_per_section"]
    return {
        "model_versions": metrics.get("model_versions") or [],
        "judged_new_section_count": section["new_section_count"],
        "token_mean_per_section": token_mean,
        "token_mean_per_note_scaled": (
            round(sections_per_note * token_mean, 2) if sections_per_note is not None else None
        ),
        "cost_mean_per_section": cost_mean,
        "cost_per_100_notes_folded": (
            round(100 * sections_per_note * cost_mean, 6) if sections_per_note is not None else None
        ),
        "chat_failed": failed["chat_failed"],
        "chat_total": failed["chat_total"],
        "unpriced_call_count": section["cost_unpriced_call_count"],
    }


def build_m1_summary(
    results: dict[str, dict[str, object]],
    *,
    currency: str | None = None,
) -> dict[str, object]:
    """The checked-in-able summary; ``render_m1_report_markdown`` renders
    exactly this dict, so the two never disagree."""
    if not results:
        raise ValueError("没有评分结果")
    for name, result in results.items():
        _check_result_shape(name, result)
    names = sorted(results)

    pairs_sha256 = _common(results, "pairs_sha256", lambda r: r.get("pairs_sha256"))
    labels_sha256 = _common(results, "labels_sha256", lambda r: r.get("labels_sha256"))
    price_version = _common(results, "price_version", lambda r: r.get("price_version"))
    sections_per_note = _common(results, "sections_per_note", lambda r: r.get("sections_per_note"))
    eligible = _common(results, "eligible_sections_per_note", lambda r: r.get("eligible_sections_per_note"))
    source_sha256 = _common(
        results, "sections_per_note 来源文件哈希", lambda r: _source_sha256(r.get("sections_per_note_source"))
    )
    dataset = {
        split: _common(results, f"{split} 数据规模", lambda r, s=split: _dataset_facts(r["metrics"], s))
        for split, _title in _SPLITS
    }

    runs = {
        name: {
            "scored_run_id": results[name]["scored_run_id"],
            "scored_git_commit": results[name]["scored_git_commit"],
            "scored_official": results[name]["scored_official"],
            "scoring_run_id": results[name]["scoring_run_id"],
            "scoring_git_commit": results[name]["scoring_git_commit"],
            "scoring_official": results[name]["scoring_official"],
            "report_json_sha256": results[name].get("report_json_sha256"),
        }
        for name in names
    }
    for field in ("scored_run_id", "scoring_run_id"):
        ids = [run[field] for run in runs.values()]
        if len(set(ids)) != len(ids):
            raise ValueError(f"{field} 有重复，各方案的运行无法区分: {sorted(ids)}")
    official = all(run["scored_official"] is True and run["scoring_official"] is True for run in runs.values())

    return {
        "kind": "m1-baseline-summary",
        "official": official,
        "systems": names,
        "runs": runs,
        "pairs_sha256": pairs_sha256,
        "labels_sha256": labels_sha256,
        "price_version": price_version,
        "currency": currency,
        "sections_per_note": sections_per_note,
        "eligible_sections_per_note": eligible,
        "sections_per_note_source_sha256": source_sha256,
        "metrics_sha256": metrics_sha256(results),
        "metrics_sha256_recipe": METRICS_SHA256_RECIPE,
        "dataset": dataset,
        "main_table": {
            name: {split: _main_row(results[name]["metrics"], split) for split, _t in _SPLITS} for name in names
        },
        "harmful_cells": _harmful_cells(),
        "error_distribution": {
            name: {split: _error_cells(results[name]["metrics"], split) for split, _t in _SPLITS} for name in names
        },
        "cost": {name: _cost_row(results[name]["metrics"], sections_per_note) for name in names},  # type: ignore[arg-type]
    }


def _fmt_kn(ratio: dict[str, object]) -> str:
    k, n = ratio["k"], ratio["n"]
    if not n:
        return f"{k}/{n}"
    return f"{k}/{n}（{k / n * 100:.1f}%）"  # type: ignore[operator]


def _fmt_upper(value: object) -> str:
    return "—（n=0）" if value is None else f"{value * 100:.2f}%"  # type: ignore[operator]


def _fmt_value(value: object) -> str:
    return "未折算（无系数）" if value is None else str(value)


def _main_cell(row: dict[str, object], key: str) -> str:
    if key == "harmful_by_new_section.upper95":
        return _fmt_upper(row["harmful_by_new_section"]["upper95"])  # type: ignore[index]
    value = row[key]
    if isinstance(value, dict):
        return _fmt_kn(value)
    return str(value)


def render_m1_report_markdown(summary: dict[str, object]) -> str:
    names: list[str] = summary["systems"]  # type: ignore[assignment]
    runs = summary["runs"]
    lines: list[str] = []
    if not summary["official"]:
        lines += [_BANNER, ""]

    lines += ["# M1 基线评分合并报表", ""]
    lines.append(f"- pairs_sha256: `{summary['pairs_sha256']}`")
    lines.append(f"- labels_sha256: `{summary['labels_sha256']}`")
    currency = summary.get("currency")
    lines.append(f"- 价格表版本: {summary['price_version']}" + (f"（币种 {currency}）" if currency else ""))
    spn = summary["sections_per_note"]
    if spn is None:
        lines.append("- 折算系数 sections_per_note: 未提供（token / cost_100 不折算）")
    else:
        source_sha = summary["sections_per_note_source_sha256"]
        source_text = f"来源文件 sha256=`{source_sha}`" if source_sha else "命令行直接给定数值"
        lines.append(f"- 折算系数 sections_per_note: {spn}（{source_text}）；折算用这个值")
    if summary["eligible_sections_per_note"] is not None:
        lines.append(
            f"- eligible_sections_per_note: {summary['eligible_sections_per_note']}（仅供参考，不用于折算）"
        )
    lines.append(f"- metrics_sha256: `{summary['metrics_sha256']}`（{summary['metrics_sha256_recipe']}；不含时间戳和评分运行号）")
    lines.append("")

    lines += ["## 运行", ""]
    lines.append("| 方案 | 被评运行 run_id | git_commit | official | 评分运行 run_id | git_commit | official |")
    lines.append("| --- | --- | --- | --- | --- | --- | --- |")
    for name in names:
        run = runs[name]  # type: ignore[index]
        lines.append(
            f"| {name} | `{run['scored_run_id']}` | `{run['scored_git_commit']}` | {run['scored_official']} "
            f"| `{run['scoring_run_id']}` | `{run['scoring_git_commit']}` | {run['scoring_official']} |"
        )
    lines.append("")

    lines += ["## 数据规模（三个方案一致）", ""]
    lines.append(
        "| 切分 | 章节对数 | 已标注 | 未标注 | 新章节数 | 新笔记数 | 已标注对覆盖的新章节数 | N_l3（金标合并+取代对数） "
        "| 规则下限（按对合并/取代漏判中接不住的对数） |"
    )
    lines.append("| --- | --- | --- | --- | --- | --- | --- | --- | --- |")
    for split, title in _SPLITS:
        facts = summary["dataset"][split]  # type: ignore[index]
        lines.append(
            f"| {title} | {facts['n_pairs']} | {facts['n_labeled']} | {facts['n_unlabeled']} "
            f"| {facts['new_section_count']} | {facts['new_note_count']} | {facts['n_sections_labeled']} "
            f"| {facts['n_l3']} | {_fmt_kn(facts['l3_pair_floor'])} |"
        )
    lines.append("")
    lines.append(
        "规则下限：每个新章节最多一个合并或取代对象，金标有 m≥2 对合并/取代的章节按对算至少漏 m−1 对，"
        "任何方案都接不住；这些对已含在“漏判·合并 / 取代（按对）”里。"
    )
    lines.append("")

    lines += ["## 表一 主表", ""]
    lines.append(
        "k/n 后括号为百分比；n=0 只写 0/0。误改 = 预测为合并或取代且与金标不同。"
        "按新章节：k=出现误改的新章节数，n=已标注对覆盖的新章节数。"
        "漏判·合并/取代（按新章节）：n=金标至少一对合并/取代的新章节数，k=其中没有提对任何一对的。"
        "失败和缺失的判断按“不动”计分。"
    )
    lines.append("")
    for split, title in _SPLITS:
        lines += [f"### {title}", ""]
        lines.append("| 指标 | " + " | ".join(names) + " |")
        lines.append("| --- | " + " | ".join(["---"] * len(names)) + " |")
        for key, label in _MAIN_ROWS:
            cells = [_main_cell(summary["main_table"][name][split], key) for name in names]  # type: ignore[index]
            lines.append(f"| {label} | " + " | ".join(cells) + " |")
        lines.append("")

    harmful_cells = set(summary["harmful_cells"])  # type: ignore[arg-type]
    lines += ["## 表二 错误分布（混淆矩阵非对角格，单位：章节对）", ""]
    lines.append("“算误改”= 预测为合并或取代（且与金标不同）。")
    lines.append("")
    for split, title in _SPLITS:
        lines += [f"### {title}", ""]
        lines.append("| 金标 → 预测 | 算误改 | " + " | ".join(names) + " |")
        lines.append("| --- | --- | " + " | ".join(["---"] * len(names)) + " |")
        first = summary["error_distribution"][names[0]][split]  # type: ignore[index]
        for cell in first:
            gold, pred = cell.split("->")
            counts = [str(summary["error_distribution"][name][split][cell]) for name in names]  # type: ignore[index]
            mark = "是" if cell in harmful_cells else ""
            lines.append(f"| {gold} → {pred} | {mark} | " + " | ".join(counts) + " |")
        totals = [str(sum(summary["error_distribution"][name][split].values())) for name in names]  # type: ignore[index]
        harmful_totals = [
            str(sum(v for c, v in summary["error_distribution"][name][split].items() if c in harmful_cells))  # type: ignore[index]
            for name in names
        ]
        lines.append("| 合计（非对角） |  | " + " | ".join(totals) + " |")
        lines.append("| 其中算误改 | 是 | " + " | ".join(harmful_totals) + " |")
        lines.append("")

    cost_unit = f"（{currency}）" if currency else ""
    lines += ["## 表三 token 与费用", ""]
    lines.append(
        f"| 方案 | 模型@prompt_version | 判过的新章节数 | token 每个新章节均值 | token 折算到每篇 "
        f"| 费用每个新章节均值{cost_unit} | cost_100 折算值{cost_unit} | 失败调用（chat 失败/总数） | 未定价调用数 |"
    )
    lines.append("| --- | --- | --- | --- | --- | --- | --- | --- | --- |")
    for name in names:
        cost = summary["cost"][name]  # type: ignore[index]
        models = ", ".join(
            f"{entry['model']}@{entry['prompt_version'] or '-'}" for entry in cost["model_versions"]
        ) or "无模型调用"
        lines.append(
            f"| {name} | {models} | {cost['judged_new_section_count']} | {cost['token_mean_per_section']} "
            f"| {_fmt_value(cost['token_mean_per_note_scaled'])} | {cost['cost_mean_per_section']} "
            f"| {_fmt_value(cost['cost_per_100_notes_folded'])} | {cost['chat_failed']}/{cost['chat_total']} "
            f"| {cost['unpriced_call_count']} |"
        )
    lines.append("")
    lines.append(
        "- token 只算判断调用（input+output），分母 = 本次运行判过的新章节数；折算到每篇 = × sections_per_note。"
    )
    lines.append(
        "- cost_100 折算值 = 100 × sections_per_note × 每个新章节均费（判断调用 + 新笔记自身向量化，"
        "不含一次性建库向量化）。"
    )
    lines.append("- 新章节向量化 token：不全，不报（不计入上表 token）。")
    lines.append("- 规则方案没有模型调用，token 与判断费用为 0。")
    lines.append("")
    return "\n".join(lines) + "\n"


def _parse_score_arg(raw: str) -> tuple[str, Path]:
    name, sep, path = raw.partition("=")
    if not sep or not name or not path:
        raise argparse.ArgumentTypeError(f"--score 需要 NAME=DIR 形式: {raw!r}")
    return name, Path(path)


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="m1_report.py")
    parser.add_argument(
        "--score",
        action="append",
        type=_parse_score_arg,
        required=True,
        metavar="NAME=DIR",
        help="one scoring result: system name and its score.py output dir (repeatable)",
    )
    parser.add_argument("--out", type=Path, required=True, help="output dir for report.md and the summary json")
    parser.add_argument("--prices", type=Path, default=None, help="prices.json (only for its currency; version must match)")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(argv)
    try:
        results: dict[str, dict[str, object]] = {}
        for name, score_dir in args.score:
            if name in results:
                raise ValueError(f"--score 重复的方案名: {name}")
            results[name] = load_score_result(score_dir)

        currency = None
        if args.prices is not None:
            prices = json.loads(args.prices.read_text(encoding="utf-8"))
            currency = prices.get("currency")
            versions = {str(result.get("price_version")) for result in results.values()}
            if versions != {str(prices.get("version"))}:
                raise ValueError(f"--prices 版本 {prices.get('version')!r} 与评分结果的 price_version {sorted(versions)} 不一致")

        summary = build_m1_summary(results, currency=currency)
        markdown = render_m1_report_markdown(summary)

        report_path = args.out / REPORT_FILENAME
        summary_path = args.out / SUMMARY_FILENAME
        for path in (report_path, summary_path):
            if path.exists():
                raise ValueError(f"输出文件已存在，拒绝覆盖: {path}")
        args.out.mkdir(parents=True, exist_ok=True)
        report_path.write_text(markdown, encoding="utf-8")
        summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

        print(f"metrics_sha256={summary['metrics_sha256']}")
        print(
            f"official={summary['official']} "
            + " ".join(
                f"{name}:scored_official={run['scored_official']},scoring_official={run['scoring_official']}"
                for name, run in summary["runs"].items()  # type: ignore[union-attr]
            )
        )
        print(f"-> {report_path}, {summary_path}")
        return 0
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
