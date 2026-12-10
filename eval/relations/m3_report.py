"""T24a: merge M3 ladder summaries (and guide scores) into one report.

    backend/.venv/bin/python eval/relations/m3_report.py \\
        --ladder <ladder_summary.json> [--ladder ...] \\
        [--guide-score [NAME=]<score_guide.py output> ...] \\
        --out <dir> [--summary-name <name>.json] [--summary-out <path>] [--publish]

Each ``--ladder`` is one ``m3_ladder.py`` summary: one split of one dataset
(the real sample ``replay-v2``, the revision replay ``revision-v1``, the
planted vault ``planted-v1``; dev and test are separate summaries). Each
``--guide-score`` is the saved stdout of ``score_guide.py``; only its three
count lines are read.

Writes ``<out>/report.md``: three tables, one per dataset, each with its own
columns; inside each, the dev part (marked as seen during development) and
the test part apart, the four paired comparisons under each; then the
combined figure and how many planted habits the guide recovered. Writes the
summary JSON to ``--summary-out`` (default ``<out>/m3-summary.json``). Neither
file is overwritten if it exists.

The summary holds aggregate numbers, hashes, run ids and code versions only
(no note path, title or text, and no command line), so it can be checked in.
``--publish`` copies it to ``eval/results/relations/<summary name>`` and is
refused when any ladder summary is not official. ``--summary-name`` (default
``m3-summary.json``) names the summary file, in ``<out>`` and when published,
so a later round (E3) is published beside M3's instead of over it.

E3a: a ladder run with ``--first-pass-thinking off`` or ``--request-format
v3`` is marked as such next to its run id (header table and its own block),
and its two settings go into the summary's ladder entries. A ladder at the
defaults (or from before E3a) gets no mark and no extra key: the output is
byte for byte what it was. One report holds one configuration: ladders whose
thinking setting or request format differ (missing keys count as the
defaults) are refused before anything is written, the error naming them.

Combined figure: per system, the revision replay's test split plus the
blind planted vault (``planted-v1`` test split), harmful and missed k/n with
how many new sections each part brings. The real sample is never added in.

Real sample, both splits: when its dev and test summaries are both given,
their counts are added up per system (each split was judged with the guide
extracted before its own notes entered the vault, so every labelled new
section is counted once); the parts stay listed, the dev one marked as seen.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import shutil
import sys

ROOT_DIR = Path(__file__).resolve().parents[2]
BACKEND_DIR = ROOT_DIR / "backend"
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.relations.manifest import sha256_file  # noqa: E402
from app.relations.stats import clopper_pearson_upper  # noqa: E402

LADDER_KIND = "m3-ladder-summary"
SUMMARY_KIND = "m3-summary"
REPORT_FILENAME = "report.md"
SUMMARY_FILENAME = "m3-summary.json"
PUBLISH_PATH = ROOT_DIR / "eval" / "results" / "relations" / "m3-summary.json"
DATASETS: tuple[tuple[str, str], ...] = (
    ("replay-v2", "真实样本"),
    ("revision-v1", "修订回放"),
    ("planted-v1", "小库"),
)
SPLIT_ORDER: tuple[str, ...] = ("dev", "test", "all")
SPLIT_TITLES = {"dev": "开发段（开发时看过）", "test": "测试段", "all": "全部（含开发时看过的开发段）"}
SEEN_IN_DEVELOPMENT = {"dev": True, "test": False, "all": True}
COMBINED_PARTS: tuple[str, ...] = ("revision-v1", "planted-v1")
REAL_DATASET = "replay-v2"
REAL_SPLITS: tuple[str, ...] = ("dev", "test")
SPLIT_SHORT = {"dev": "开发段", "test": "测试段"}
# Ratios of the real sample added up over its two splits (k and n summed).
_REAL_SUM_KEYS = ("harmful", "miss", "harmful_by_pair", "merge_miss", "supersede_miss", "link_miss")
SYSTEM_NAMES = {"Bplus": "B+"}
BANNER = "非正式（至少一份汇总不是正式的：试跑、工作区不干净或某次运行不是 official）"
# E3a: a ladder's first-pass thinking setting and request format (m3_ladder.py's
# --first-pass-thinking / --request-format; a summary from before E3a has
# neither key: the defaults). Only a non-default pair is written out or marked.
VARIANT_DEFAULTS: dict[str, str] = {"first_pass_thinking": "default", "request_format": "v2"}
VARIANT_CHOICES: dict[str, tuple[str, ...]] = {"first_pass_thinking": ("default", "off"), "request_format": ("v2", "v3")}
VARIANT_LABELS: dict[tuple[str, str], str] = {
    ("first_pass_thinking", "off"): "初判不带推理",
    ("request_format", "v3"): "请求格式 v3：召回原因只写哪几路",
}
_GUIDE_LINES = {
    "recovered": re.compile(r"^找回: (\d+)/(\d+)\s*$"),
    "reversed_rules": re.compile(r"^判反: (\d+) 条\s*$"),
    "extra_rules": re.compile(r"^多出: (\d+) 条\s*$"),
}
# Keys copied from a ladder summary (whitelists: nothing else reaches the output).
_INPUT_KEYS = (
    "pairs_source_sha256", "pairs_sha256", "labels_sha256", "guide_sha256", "n_pairs_source", "n_pairs",
    "new_section_count",
)
_RUN_KEYS = ("run_id", "source", "git_commit", "official", "model", "prompt_version", "judgments_sha256")
_CHECK_KEYS = (
    "judgment_count", "failed_judgments", "missing_judgments", "extra_judgments", "failed_or_missing_share",
    "chat_failed", "chat_total",
)
_BLOCK_KEYS = (
    "labeled_new_section_count", "harmful", "miss", "unlabeled_l3_proposals", "failed_judgment_count",
    "missing_judgment_count", "harmful_by_pair", "merge_miss", "supersede_miss", "link_miss", "by_file",
)
_COST_KEYS = ("judged_new_section_count", "token_mean_per_section", "cost_mean_per_section", "price_version", "failed_calls")
_COMPARE_ID_KEYS = ("a", "b", "run_a", "run_b", "compare_run_id", "compare_git_commit")
_COMPARE_NUMBER_KEYS = (
    "compare_official", "new_section_count", "labeled_new_section_count", "should_propose_new_section_count",
    "coverage", "harmful", "miss", "unlabeled_l3_proposals", "bootstrap",
)


def _name(system: str) -> str:
    return SYSTEM_NAMES.get(system, system)


def _pick(source: dict, keys: tuple[str, ...]) -> dict:
    return {key: source[key] for key in keys if key in source}


def _numbers_only(value: object) -> object:
    """Deep copy of a block that may only hold numbers, booleans and None
    (dict keys aside); anything else raises, so no text can slip through."""
    if isinstance(value, dict):
        return {str(key): _numbers_only(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_numbers_only(item) for item in value]
    if isinstance(value, (bool, int, float)) or value is None:
        return value
    raise ValueError(f"汇总里出现了不是数字的值：{type(value).__name__}")


# ---------------------------------------------------------------------------
# Inputs
# ---------------------------------------------------------------------------


def load_ladder(path: Path) -> dict:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("kind") != LADDER_KIND:
        raise ValueError(f"不是 m3_ladder.py 的汇总（kind 不是 {LADDER_KIND}）")
    if data.get("dataset_version") not in dict(DATASETS):
        raise ValueError(f"汇总的数据集不认识：{data.get('dataset_version')!r}")
    if data.get("split") not in SPLIT_ORDER:
        raise ValueError(f"汇总的段不认识：{data.get('split')!r}")
    for key, choices in VARIANT_CHOICES.items():
        if data.get(key, VARIANT_DEFAULTS[key]) not in choices:
            raise ValueError(f"汇总的 {key} 不认识：{data.get(key)!r}")
    data["_sha256"] = sha256_file(path)
    return data


def ladder_variant(ladder: dict) -> dict[str, str] | None:
    """The ladder's thinking setting and request format; ``None`` when both are the defaults."""
    variant = {key: ladder.get(key, default) for key, default in VARIANT_DEFAULTS.items()}
    return None if variant == VARIANT_DEFAULTS else variant


def _variant_label(variant: dict[str, str] | None) -> str:
    """``"（初判不带推理；…）"`` naming what differs from the defaults; ``""`` for the defaults."""
    if variant is None:
        return ""
    parts = [VARIANT_LABELS[(key, value)] for key, value in variant.items() if value != VARIANT_DEFAULTS[key]]
    return "（" + "；".join(parts) + "）"


def parse_guide_score(text: str) -> dict[str, object]:
    """The three count lines of ``score_guide.py``'s stdout (the per-habit
    lines, which name folders, are never read)."""
    found: dict[str, object] = {}
    for line in text.splitlines():
        for key, pattern in _GUIDE_LINES.items():
            match = pattern.match(line)
            if match and key not in found:
                groups = [int(group) for group in match.groups()]
                found[key] = {"k": groups[0], "n": groups[1]} if key == "recovered" else groups[0]
    missing = [key for key in _GUIDE_LINES if key not in found]
    if missing:
        raise ValueError(f"不像 score_guide.py 的输出（缺 {missing}）")
    return found


def _parse_guide_arg(raw: str) -> tuple[str | None, Path]:
    name, sep, path = raw.partition("=")
    if sep and name and path and not Path(raw).exists():
        return name, Path(path)
    return None, Path(raw)


# ---------------------------------------------------------------------------
# Summary
# ---------------------------------------------------------------------------


def _ladder_header(ladder: dict) -> dict:
    return {
        "ladder_run_id": ladder["ladder_run_id"],
        "dataset_version": ladder["dataset_version"],
        "split": ladder["split"],
        **(ladder_variant(ladder) or {}),
        "trial": ladder["trial"],
        "official": ladder["official"],
        "git_commit": ladder["git_commit"],
        "git_dirty": ladder["git_dirty"],
        "ladder_summary_sha256": ladder["_sha256"],
        "inputs": _pick(ladder["inputs"], _INPUT_KEYS),
        "same_day": {"same_utc_day": bool(ladder["same_day"]["same_utc_day"])},
        "start_days_utc": {
            system: day for system, day in ladder["same_day"]["start_days_utc"].items()
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(day))
        },
    }


def _system_block(ladder: dict, system: str) -> dict:
    run = ladder["runs"][system]
    result = ladder["results"][system]
    by_category = result.get("by_category")
    return {
        **_pick(run, _RUN_KEYS),
        "check": _numbers_only(_pick(run["check"], _CHECK_KEYS)),
        "scoring_run_id": result["scoring_run_id"],
        "scoring_git_commit": result["scoring_git_commit"],
        "scoring_official": result["scoring_official"],
        "by_split": {
            key: _numbers_only(_pick(block, _BLOCK_KEYS)) for key, block in result["by_split"].items()
        },
        # Category names are the program's own labels (e.g. "planted.dup.merge"), never note text.
        "by_category": (
            {str(name): _numbers_only(_pick(block, _BLOCK_KEYS)) for name, block in by_category.items()}
            if by_category is not None
            else None
        ),
        "judged_new_section_count": result["judged_new_section_count"],
        "token_mean_per_section": result["token_mean_per_section"],
        "cost_mean_per_section": result["cost_mean_per_section"],
        "price_version": result["price_version"],
        "failed_calls": _numbers_only(result["failed_calls"]),
    }


def _ladder_block(ladder: dict) -> dict:
    systems = list(ladder["systems"])
    link = ladder.get("link_rules")
    return {
        "ladder_run_id": ladder["ladder_run_id"],
        "split": ladder["split"],
        **(ladder_variant(ladder) or {}),
        "split_keys": list(ladder["split_keys"]),
        "seen_during_development": SEEN_IN_DEVELOPMENT[ladder["split"]],
        "official": ladder["official"],
        "systems": systems,
        "results": {system: _system_block(ladder, system) for system in systems},
        "verify": {
            system: _numbers_only(_pick(item, ("escalated_pairs", "escalated_new_sections", "changed", "incomplete", "counts")))
            for system, item in ladder["verify"].items()
        },
        "comparisons": {
            name: {
                **_pick(item, _COMPARE_ID_KEYS),
                **_numbers_only(_pick(item, _COMPARE_NUMBER_KEYS)),  # type: ignore[dict-item]
            }
            for name, item in ladder["comparisons"].items()
        },
        "link_rules": (
            {
                "judgments_run_id": link["judgments_run_id"],
                "code_version": link["code_version"],
                "stage": link["stage"],
                "by_split": _numbers_only(link["by_split"]),
            }
            if link is not None
            else None
        ),
    }


def _test_block(ladders: list[dict], dataset: str) -> tuple[dict, dict] | None:
    """(ladder, its results) for the test split of ``dataset``: a test ladder,
    or the test part of an ``all`` ladder."""
    for ladder in ladders:
        if ladder["dataset_version"] == dataset and ladder["split"] in ("test", "all"):
            return ladder, ladder["results"]
    return None


def combined_test(ladders: list[dict]) -> dict:
    """Revision replay test split + blind planted vault, per system."""
    found = {dataset: _test_block(ladders, dataset) for dataset in COMBINED_PARTS}
    missing = [f"{dataset} test" for dataset, block in found.items() if block is None]
    if missing:
        return {"complete": False, "missing": missing, "parts": {}, "systems": {}}
    parts = {}
    for dataset, (ladder, results) in found.items():  # type: ignore[misc]
        first = next(iter(results.values()))["by_split"]["test"]
        parts[dataset] = {
            "ladder_run_id": ladder["ladder_run_id"],
            "labeled_new_section_count": first["labeled_new_section_count"],
            "should_propose_new_section_count": first["miss"]["n"],
        }
    common = [
        system for system in found[COMBINED_PARTS[0]][1]  # type: ignore[index]
        if all(system in found[dataset][1] for dataset in COMBINED_PARTS)  # type: ignore[index]
    ]
    systems = {}
    for system in common:
        blocks = {dataset: found[dataset][1][system]["by_split"]["test"] for dataset in COMBINED_PARTS}  # type: ignore[index]
        harm_k = sum(block["harmful"]["k"] for block in blocks.values())
        harm_n = sum(block["harmful"]["n"] for block in blocks.values())
        miss_k = sum(block["miss"]["k"] for block in blocks.values())
        miss_n = sum(block["miss"]["n"] for block in blocks.values())
        systems[system] = {
            "harmful": {"k": harm_k, "n": harm_n, "upper95": clopper_pearson_upper(harm_k, harm_n) if harm_n else None},
            "miss": {"k": miss_k, "n": miss_n},
            "parts": {
                dataset: {"harmful": {"k": block["harmful"]["k"], "n": block["harmful"]["n"]},
                          "miss": {"k": block["miss"]["k"], "n": block["miss"]["n"]}}
                for dataset, block in blocks.items()
            },
        }
    return {"complete": True, "missing": [], "parts": parts, "systems": systems}


def _sum_ratio(blocks: list[dict], key: str) -> dict | None:
    if not all(isinstance(block.get(key), dict) for block in blocks):
        return None
    return {"k": sum(block[key]["k"] for block in blocks), "n": sum(block[key]["n"] for block in blocks)}


def real_both_splits(ladders: list[dict]) -> dict | None:
    """The real sample's dev and test splits added up, per system.

    ``None`` when the real sample is absent or came as one ``all`` summary
    (nothing to add up). Each split was judged with the guide extracted
    before its own notes entered the vault, so the sum counts every labelled
    new section once. Token and cost per new section are the two splits'
    means weighted by how many new sections each judged.
    """
    real = {ladder["split"]: ladder for ladder in ladders if ladder["dataset_version"] == REAL_DATASET}
    if not real or "all" in real:
        return None
    missing = [f"{REAL_DATASET} {split}" for split in REAL_SPLITS if split not in real]
    if missing:
        return {"complete": False, "missing": missing, "parts": {}, "systems": {}, "verify": {}}
    parts = {}
    for split in REAL_SPLITS:
        first = next(iter(real[split]["results"].values()))["by_split"][split]
        parts[split] = {
            "ladder_run_id": real[split]["ladder_run_id"],
            "seen_during_development": SEEN_IN_DEVELOPMENT[split],
            "labeled_new_section_count": first["labeled_new_section_count"],
            "should_propose_new_section_count": first["miss"]["n"],
        }
    systems = {}
    for system in real[REAL_SPLITS[0]]["results"]:
        if not all(system in real[split]["results"] for split in REAL_SPLITS):
            continue
        results = [real[split]["results"][system] for split in REAL_SPLITS]
        blocks = [result["by_split"][split] for result, split in zip(results, REAL_SPLITS)]
        item: dict = {}
        for key in _REAL_SUM_KEYS:
            ratio = _sum_ratio(blocks, key)
            if ratio is not None:
                item[key] = ratio
        harmful = item["harmful"]
        harmful["upper95"] = clopper_pearson_upper(harmful["k"], harmful["n"]) if harmful["n"] else None
        judged = sum(result["judged_new_section_count"] for result in results)
        item["judged_new_section_count"] = judged
        for key, digits in (("token_mean_per_section", 2), ("cost_mean_per_section", 6)):
            total = sum(result[key] * result["judged_new_section_count"] for result in results)
            item[key] = round(total / judged, digits) if judged else None
        item["parts"] = {
            split: {"harmful": {"k": block["harmful"]["k"], "n": block["harmful"]["n"]},
                    "miss": {"k": block["miss"]["k"], "n": block["miss"]["n"]}}
            for split, block in zip(REAL_SPLITS, blocks)
        }
        systems[system] = item
    verify = {}
    for system in real[REAL_SPLITS[0]]["verify"]:
        if not all(system in real[split]["verify"] for split in REAL_SPLITS):
            continue
        items = [real[split]["verify"][system] for split in REAL_SPLITS]
        verify[system] = {
            "escalated_pairs": _sum_ratio(items, "escalated_pairs"),
            "escalated_new_sections": _sum_ratio(items, "escalated_new_sections"),
            "changed": sum(item["changed"] for item in items),
            "incomplete": sum(item["incomplete"] for item in items),
        }
    return {"complete": True, "missing": [], "parts": parts, "systems": systems, "verify": _numbers_only(verify)}


def _require_one_variant(ladders: list[dict]) -> None:
    """One report holds one configuration: every ladder's first-pass thinking setting and request
    format (missing keys: the defaults) must be the same, so no total ever adds runs with and
    without thinking together. Otherwise ``ValueError`` naming which ladders differ."""
    groups: dict[tuple[tuple[str, str], ...], list[str]] = {}
    for ladder in ladders:
        variant = tuple((key, ladder.get(key, default)) for key, default in VARIANT_DEFAULTS.items())
        groups.setdefault(variant, []).append(str(ladder["ladder_run_id"]))
    if len(groups) > 1:
        parts = [
            "、".join(ids) + "（" + "，".join(f"{key}={value}" for key, value in variant) + "）"
            for variant, ids in groups.items()
        ]
        raise ValueError("一份报表只能装同一套配置（初判的思考档位和请求格式），这几份汇总不一样：" + "；".join(parts))


def build_m3_summary(ladders: list[dict], guide_scores: list[dict] | None = None) -> dict:
    """The checked-in-able summary; ``render_m3_report_markdown`` renders exactly this."""
    if not ladders:
        raise ValueError("没有汇总")
    _require_one_variant(ladders)
    seen: dict[tuple[str, str], str] = {}
    for ladder in ladders:
        key = (ladder["dataset_version"], ladder["split"])
        if key in seen:
            raise ValueError(f"{key[0]} 的 {key[1]} 段给了两份汇总")
        seen[key] = ladder["ladder_run_id"]
    for dataset, _title in DATASETS:
        splits = {split for (name, split) in seen if name == dataset}
        if "all" in splits and len(splits) > 1:
            raise ValueError(f"{dataset} 既有 all 的汇总又有分段的汇总")
    ordered = sorted(
        ladders, key=lambda item: ([d for d, _t in DATASETS].index(item["dataset_version"]), SPLIT_ORDER.index(item["split"]))
    )
    return {
        "kind": SUMMARY_KIND,
        "official": all(ladder["official"] is True for ladder in ordered),
        "ladders": [_ladder_header(ladder) for ladder in ordered],
        "tables": {
            dataset: [_ladder_block(ladder) for ladder in ordered if ladder["dataset_version"] == dataset]
            for dataset, _title in DATASETS
        },
        "real_both_splits": real_both_splits(ordered),
        "combined_test": combined_test(ordered),
        "guide_scores": list(guide_scores or []),
    }


# ---------------------------------------------------------------------------
# report.md
# ---------------------------------------------------------------------------


def _kn(ratio: dict | None) -> str:
    if ratio is None:
        return "-"
    k, n = ratio["k"], ratio["n"]
    return f"{k}/{n}" if not n else f"{k}/{n}（{k / n * 100:.1f}%）"


def _upper(value: object) -> str:
    return "-（n=0）" if value is None else f"{value * 100:.2f}%"  # type: ignore[operator]


def _short(value: object) -> str:
    return f"`{str(value)[:12]}`" if value else "-"


def _main_table(dataset: str, block: dict, key: str) -> list[str]:
    extra: list[tuple[str, str]] = []
    if dataset == "replay-v2":
        extra = [("合并漏判（按对）", "merge_miss"), ("取代漏判（按对）", "supersede_miss"), ("互链判成不动", "link_miss")]
    elif dataset == "revision-v1":
        extra = [("按文件误改", "by_file.harmful"), ("按文件漏判", "by_file.miss")]
    header = ["方案", "运行编号", "正式", "误改 k/n", "上限", "漏判 k/n", *[label for label, _k in extra],
              "没标注的提了", "失败/缺的判断", "token/新章节", "费用/新章节", "失败调用"]
    lines = ["| " + " | ".join(header) + " |", "| " + " | ".join(["---"] * len(header)) + " |"]
    for system in block["systems"]:
        result = block["results"][system]
        numbers = result["by_split"][key]
        cells = [_name(system), f"`{result['run_id']}`", "是" if result["official"] else "否",
                 _kn(numbers["harmful"]), _upper(numbers["harmful"]["upper95"]), _kn(numbers["miss"])]
        for _label, path in extra:
            value = numbers
            for part in path.split("."):
                value = value.get(part) if isinstance(value, dict) else None
            cells.append(_kn(value))
        calls = result["failed_calls"]
        cells += [
            str(numbers["unlabeled_l3_proposals"]),
            f"{numbers['failed_judgment_count']}/{numbers['missing_judgment_count']}",
            str(result["token_mean_per_section"]),
            str(result["cost_mean_per_section"]),
            f"{calls['chat_failed']}/{calls['chat_total']}",
        ]
        lines.append("| " + " | ".join(cells) + " |")
    return lines


def _category_table(block: dict, per_file: bool) -> list[str]:
    systems = block["systems"]
    categories: list[str] = []
    for system in systems:
        for name in block["results"][system]["by_category"] or {}:
            if name not in categories:
                categories.append(name)
    if not categories:
        return []
    lines = ["按类别（误改 k/n · 漏判 k/n" + ("；按文件误改 · 按文件漏判" if per_file else "") + "）：", ""]
    lines.append("| 类别 | " + " | ".join(_name(system) for system in systems) + " |")
    lines.append("| --- | " + " | ".join(["---"] * len(systems)) + " |")
    for name in categories:
        cells = []
        for system in systems:
            numbers = (block["results"][system]["by_category"] or {}).get(name)
            if numbers is None:
                cells.append("-")
                continue
            cell = f"{_kn(numbers['harmful'])} · {_kn(numbers['miss'])}"
            if per_file and numbers.get("by_file"):
                cell += f"；{_kn(numbers['by_file']['harmful'])} · {_kn(numbers['by_file']['miss'])}"
            cells.append(cell)
        lines.append(f"| {name} | " + " | ".join(cells) + " |")
    return lines + [""]


def _comparison_table(block: dict) -> list[str]:
    if not block["comparisons"]:
        return ["配对比较：这一批没有可比的两组方案。", ""]
    lines = [
        "配对比较（按新章节配对；精确 McNemar；自助法 95% 区间）：",
        "",
        "| A 对 B | 误改 A | 误改 B | 只有A错/只有B错 | p | A−B [区间] | 漏判 A | 漏判 B | 只有A错/只有B错 | p | A−B [区间] |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for item in block["comparisons"].values():
        cells = [f"{_name(item['a'])} 对 {_name(item['b'])}"]
        for metric in ("harmful", "miss"):
            table = item[metric]
            ci = table["bootstrap_ci_a_minus_b"]
            diff = "-（n=0）" if ci is None else f"{table['rate_diff_a_minus_b']:.4f} [{ci[0]:.4f}, {ci[1]:.4f}]"
            cells += [
                _kn(table["a"]), _kn(table["b"]),
                f"{table['table']['only_a_wrong']}/{table['table']['only_b_wrong']}",
                f"{table['mcnemar_p']:.4g}", diff,
            ]
        lines.append("| " + " | ".join(cells) + " |")
    return lines + [""]


def _verify_lines(block: dict) -> list[str]:
    lines = []
    for system, item in block["verify"].items():
        lines.append(
            f"- {_name(system)}：送去的对 {_kn(item['escalated_pairs'])}，新章节 {_kn(item['escalated_new_sections'])}；"
            f"改判 {item['changed']}，没交结果 {item['incomplete']}"
        )
    return lines + ([""] if lines else [])


def _real_total_lines(total: dict | None) -> list[str]:
    if total is None:
        return []
    lines = ["### 两段合计（开发段开发时看过；每一段用的是它入库之前提取的规范）", ""]
    if not total["complete"]:
        return lines + [f"缺 {'、'.join(total['missing'])} 的汇总，不出合计。", ""]
    lines.append(
        "构成：" + "；".join(
            f"{SPLIT_SHORT[split]}有标注的新章节 {part['labeled_new_section_count']} 个、"
            f"该提的 {part['should_propose_new_section_count']} 个"
            for split, part in total["parts"].items()
        )
    )
    header = ["方案", "误改 k/n", "上限", "漏判 k/n", "误改（按对）", "合并漏判（按对）", "取代漏判（按对）", "互链判成不动",
              "token/新章节", "费用/新章节"]
    lines += ["", "| " + " | ".join(header) + " |", "| " + " | ".join(["---"] * len(header)) + " |"]
    for system, item in total["systems"].items():
        cells = [
            _name(system), _kn(item["harmful"]), _upper(item["harmful"]["upper95"]), _kn(item["miss"]),
            _kn(item.get("harmful_by_pair")), _kn(item.get("merge_miss")), _kn(item.get("supersede_miss")),
            _kn(item.get("link_miss")), str(item["token_mean_per_section"]), str(item["cost_mean_per_section"]),
        ]
        lines.append("| " + " | ".join(cells) + " |")
    lines.append("")
    for system, item in total["verify"].items():
        lines.append(
            f"- {_name(system)}：送去的对 {_kn(item['escalated_pairs'])}，新章节 {_kn(item['escalated_new_sections'])}；"
            f"改判 {item['changed']}，没交结果 {item['incomplete']}"
        )
    return lines + ([""] if total["verify"] else [])


def render_m3_report_markdown(summary: dict) -> str:
    lines: list[str] = []
    if not summary["official"]:
        lines += [BANNER, ""]
    lines += ["# M3 汇总报表", ""]
    lines += [
        "误改 = 有标注的新章节里出现误改的个数 / 有标注的新章节数（附单侧 95% 上限）；"
        "漏判 = 该提合并或取代的新章节里一个都没提对的个数 / 该提的新章节数。只算合并和取代。",
        "",
        "| 汇总 | 数据集 | 段 | 正式 | 代码版本 | pairs（切出） | labels | 规范 | 章节对 | 新章节 | 模型运行同一天 |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for ladder in summary["ladders"]:
        inputs = ladder["inputs"]
        lines.append(
            f"| `{ladder['ladder_run_id']}`{_variant_label(ladder_variant(ladder))} | {ladder['dataset_version']} | {ladder['split']} "
            f"| {'是' if ladder['official'] else '否'} | {_short(ladder['git_commit'])} | {_short(inputs.get('pairs_sha256'))} "
            f"| {_short(inputs.get('labels_sha256'))} | {_short(inputs.get('guide_sha256'))} | {inputs.get('n_pairs')} "
            f"| {inputs.get('new_section_count')} | {'是' if ladder['same_day']['same_utc_day'] else '否（只比同一天的）'} |"
        )
    lines.append("")

    for number, (dataset, title) in enumerate(DATASETS, start=1):
        lines += [f"## {'一二三'[number - 1]}、{title}（{dataset}）", ""]
        blocks = summary["tables"][dataset]
        if not blocks:
            lines += ["（没有这一套数据的汇总）", ""]
            continue
        for block in blocks:
            key = block["split_keys"][0]
            lines += [
                f"### {SPLIT_TITLES[block['split']]}", "",
                f"汇总 `{block['ladder_run_id']}`{_variant_label(ladder_variant(block))}", "",
            ]
            lines += _main_table(dataset, block, key) + [""]
            if dataset != "replay-v2":
                lines += _category_table(block, per_file=dataset == "revision-v1")
            lines += _verify_lines(block)
            link = block["link_rules"]
            if link is not None:
                figures = link["by_split"][key]
                lines += [
                    f"互链规则之后（B+ 的判断，运行 `{link['judgments_run_id']}`）：每个新章节 "
                    f"{figures['L_spec']['per_new_section']} 条（{figures['L_spec']['suggestions']}/"
                    f"{figures['L_spec']['new_sections']}）【L_spec】；金标是互链 {_kn(figures['Lp_spec'])}【Lp_spec】",
                    "",
                ]
            lines += _comparison_table(block)
        if dataset == REAL_DATASET:
            lines += _real_total_lines(summary.get("real_both_splits"))

    combined = summary["combined_test"]
    lines += ["## 合计：修订回放测试段 + 盲测库（真实样本不并进来）", ""]
    if not combined["complete"]:
        lines += [f"缺 {'、'.join(combined['missing'])} 的汇总，不出合计。", ""]
    else:
        parts = combined["parts"]
        lines.append(
            "构成：" + "；".join(
                f"{dataset} 有标注的新章节 {part['labeled_new_section_count']} 个、该提的 {part['should_propose_new_section_count']} 个"
                for dataset, part in parts.items()
            )
        )
        lines += ["", "| 方案 | 误改 k/n | 上限 | 漏判 k/n |", "| --- | --- | --- | --- |"]
        for system, item in combined["systems"].items():
            lines.append(f"| {_name(system)} | {_kn(item['harmful'])} | {_upper(item['harmful']['upper95'])} | {_kn(item['miss'])} |")
        lines.append("")

    lines += ["## 规范找回几条", ""]
    if not summary["guide_scores"]:
        lines += ["（没有给规范评分）", ""]
    for score in summary["guide_scores"]:
        lines.append(
            f"- {score['name']}：找回 {_kn(score['recovered'])}，判反 {score['reversed_rules']} 条，"
            f"多出 {score['extra_rules']} 条（评分输出 sha256 {_short(score['sha256'])}）"
        )
    if summary["guide_scores"]:
        lines.append("")
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="m3_report.py", description="T24a: merge M3 ladder summaries.")
    parser.add_argument("--ladder", type=Path, action="append", required=True, help="ladder_summary.json (repeatable)")
    parser.add_argument(
        "--guide-score", action="append", default=[], metavar="[NAME=]PATH",
        help="saved stdout of score_guide.py (repeatable)",
    )
    parser.add_argument("--out", type=Path, required=True, help="output dir for report.md")
    parser.add_argument(
        "--summary-name", default=SUMMARY_FILENAME,
        help=f"file name of the summary json, in <out> and when published (default {SUMMARY_FILENAME})",
    )
    parser.add_argument("--summary-out", type=Path, default=None, help="summary json; default <out>/<summary name>")
    parser.add_argument(
        "--publish", action="store_true",
        help="copy the summary to eval/results/relations/<summary name> (default m3-summary.json)",
    )
    return parser


def _summary_name_problem(name: str) -> str | None:
    """``--summary-name`` must be a bare ``*.json`` file name (no directory part)."""
    if not name or Path(name).name != name or name in (".", "..") or "\\" in name or not name.endswith(".json"):
        return f"--summary-name 只能是一个 .json 文件名，不带目录：{name!r}"
    return None


def main(argv: list[str] | None = None) -> int:
    args = _build_arg_parser().parse_args(argv)
    try:
        problem = _summary_name_problem(args.summary_name)
        if problem is not None:
            raise ValueError(problem)
        publish_path = PUBLISH_PATH.with_name(args.summary_name)
        ladders = [load_ladder(path) for path in args.ladder]
        if args.publish:
            unofficial = [ladder["ladder_run_id"] for ladder in ladders if ladder.get("official") is not True]
            if unofficial:
                raise ValueError(f"--publish 只发布正式的汇总，这些不是：{', '.join(unofficial)}")
        guide_scores = []
        for index, raw in enumerate(args.guide_score, start=1):
            name, path = _parse_guide_arg(raw)
            parsed = parse_guide_score(path.read_text(encoding="utf-8"))
            guide_scores.append({"name": name or f"规范评分{index}", "sha256": sha256_file(path), **parsed})
        summary = build_m3_summary(ladders, guide_scores)
        markdown = render_m3_report_markdown(summary)

        report_path = args.out / REPORT_FILENAME
        summary_path = args.summary_out or (args.out / args.summary_name)
        for path in (report_path, summary_path):
            if path.exists():
                raise ValueError(f"输出文件已存在，拒绝覆盖: {path}")
        args.out.mkdir(parents=True, exist_ok=True)
        report_path.write_text(markdown, encoding="utf-8")
        summary_path.parent.mkdir(parents=True, exist_ok=True)
        summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"official={summary['official']} ladders={len(ladders)} -> {report_path}, {summary_path}")
        if args.publish:
            publish_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(summary_path, publish_path)
            print(f"已发布: {publish_path}")
        return 0
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
