"""W11：冻结数据上的互链规则报表。只对已有的判断做后处理，不调模型。

    backend/.venv/bin/python eval/relations/link_rules_report.py \\
        --pairs <pairs.jsonl> --labels <labels.jsonl> --judgments <judgments.jsonl> \\
        [--min-confidence 0.6] [--json]

用途：对比表里“单次模型判断 + 规则”那一行；以后“再带上规范”那一行也用它出（W11 卡第 4 节）。

- 输入的格式和 `app.relations.scoring` 读的一样：`read_jsonl` 读三个文件；金标 = 每对最新的一条
  `annotator == "primary"` 标注，判断 = 每对最后一条（都用 `scoring` 里同一份函数）。
- 规则用的就是线上那份实现（`app.writeback.link_rules`）。“判成互链” = 判断状态 ok、关系是 link
  （失败的判断和评分一样当成不动）。P1 的“已有链接” = `note_links_to(new_note.content, new_note.path,
  candidate.path)` 或者反方向；按 `new_note.note_key` 把候选对分到每篇新笔记（同一篇里按 pairs 文件的顺序），
  逐篇调 `apply_link_rules`，`old_note_path` 用 `candidate.path`。
- 五个阶段：原样、加 P1、再加 P2、再加 P3、再加 P4；每个阶段分 all / dev / test 报：互链建议数和它们的
  金标构成、金标是互链的占比、“金标是互链且 P1 没命中的新笔记—旧笔记组合”还留着几个、互链建议数 ÷ 新章节数。
  另报每条规则单独命中多少对（不看顺序）。
- 只打印计数和输入文件的哈希，不打印路径、标题、正文；样本数为 0 的格子写“无”，不除以 0。

卡里没写、这里补定的：
- “组合还留着” = 这个阶段留下的互链建议里有这个组合（不要求留下的那一对正好是金标互链的那一对）；
  组合按（`new_note.note_key`，`candidate.path`）算。分母只看 P1 没命中的组合：一个组合里有任何一对 P1 命中，
  这个组合就不进分母（同一组合的各对 P1 结果相同，因为 P1 只看两篇笔记的全文）。
- P4 单独命中 = 判成互链的对里，按（新笔记，旧笔记）分组后每组多出来的对数（和 `apply_link_rules` 里 P4 同一个函数）。
- 新章节数 = 这个切分里不同的（`new_note.note_key`，`new_section.section_id`），含没有标注的对。
- 一篇新笔记的对分在两个切分里时，规则仍然按整篇算（P4 跨切分分组），只在出数时按切分拆开。
"""

from __future__ import annotations

import argparse
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
import json
from pathlib import Path
import subprocess
import sys

ROOT_DIR = Path(__file__).resolve().parents[2]
BACKEND_DIR = ROOT_DIR / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.relations.contracts import CandidatePair, LabelRecord, PairJudgment, Relation  # noqa: E402
from app.relations.jsonl import read_jsonl  # noqa: E402
from app.relations.manifest import sha256_file  # noqa: E402
from app.relations.scoring import _gold_map, _latest_judgment_by_pair  # noqa: E402
from app.writeback.jobs import git_code_version  # noqa: E402
from app.writeback.link_rules import (  # noqa: E402
    DEFAULT_LINK_MIN_CONFIDENCE,
    LINK_RELATION,
    RULE_ALREADY_LINKED,
    RULE_DIARY,
    RULE_LOW_CONFIDENCE,
    RULE_ORDER,
    RULE_SAME_OLD_NOTE,
    LinkCandidate,
    apply_link_rules,
    check_min_confidence,
    is_diary_name,
    is_low_confidence,
    note_links_to,
    same_old_note_drops,
)

SPLITS = ("all", "dev", "test")
GOLD_KINDS = (("link", "互链"), ("none", "不动"), ("merge", "合并"), ("supersede", "取代"), ("unlabeled", "没标"))
# 阶段 i 留下的 = 判成互链、且没被前 i 条规则去掉的对。
STAGES = (
    ("original", "原样"),
    ("p1", "加 P1 已有链接的不提"),
    ("p2", "再加 P2 把握低于门槛的不提"),
    ("p3", "再加 P3 流水账之间不提"),
    ("p4", "再加 P4 同一篇旧笔记只留一条"),
)
RULE_LABELS = {
    RULE_ALREADY_LINKED: "P1 已有链接",
    RULE_LOW_CONFIDENCE: "P2 把握低于门槛",
    RULE_DIARY: "P3 流水账之间",
    RULE_SAME_OLD_NOTE: "P4 同一篇旧笔记多出来的",
}
SAMPLING_NOTE = "提醒：这批数据每篇只抽了不超过 2 个章节，P4 在整篇上会合并掉更多，这里的条数不代表线上的每篇条数。"
SHA_PREFIX = 12


class ReportError(Exception):
    """输入文件不存在或读不了。消息里只有参数名和原因，不带内容。"""


# ---------------------------------------------------------------- 算


@dataclass(frozen=True)
class _Row:
    """一个候选对在报表里用得到的东西（不含路径、标题、正文）。"""

    split: str
    note_key: str
    section: tuple[str, str | None]
    combo: tuple[str, str]
    gold: str  # GOLD_KINDS 的键之一
    is_link: bool
    confidence: float | None
    already_linked: bool
    diary: bool
    dropped_by: str | None  # 只对 is_link 的对有意义


def _ratio(k: int, n: int) -> dict[str, object]:
    return {"k": k, "n": n, "rate": round(k / n, 4) if n else None}


def evaluate(
    pairs: Sequence[CandidatePair],
    labels: Sequence[LabelRecord],
    judgments: Sequence[PairJudgment],
    *,
    min_confidence: float = DEFAULT_LINK_MIN_CONFIDENCE,
) -> dict[str, object]:
    """纯函数：三份输入 → 报表的全部数字（结构见 `--json` 的输出）。"""
    min_confidence = check_min_confidence(min_confidence)
    gold = _gold_map(labels)
    judgment_by_pair = _latest_judgment_by_pair(judgments)

    linked_cache: dict[tuple[str, str], bool] = {}

    def already_linked(pair: CandidatePair) -> bool:
        key = (pair.new_note.note_key, pair.candidate.path)
        if key not in linked_cache:
            linked_cache[key] = note_links_to(pair.new_note.content, pair.new_note.path, pair.candidate.path) or (
                note_links_to(pair.candidate.content, pair.candidate.path, pair.new_note.path)
            )
        return linked_cache[key]

    by_note: dict[str, list[CandidatePair]] = {}
    for pair in pairs:
        by_note.setdefault(pair.new_note.note_key, []).append(pair)

    rows: list[_Row] = []
    for note_key, note_pairs in by_note.items():
        candidates = []
        for pair in note_pairs:
            judgment = judgment_by_pair.get(pair.pair_id)
            ok = judgment is not None and judgment.status == "ok"
            candidates.append(
                LinkCandidate(
                    relation=judgment.relation.value if ok else Relation.NONE.value,
                    new_note_path=pair.new_note.path,
                    old_note_path=pair.candidate.path,
                    confidence=judgment.confidence if ok else None,
                    already_linked=already_linked(pair),
                )
            )
        result = apply_link_rules(candidates, min_confidence=min_confidence)
        for pair, candidate, dropped_by in zip(note_pairs, candidates, result.dropped_by):
            label = gold.get(pair.pair_id)
            rows.append(
                _Row(
                    split=pair.split,
                    note_key=note_key,
                    section=(note_key, pair.new_section.section_id if pair.new_section is not None else None),
                    combo=(note_key, pair.candidate.path),
                    gold=label.label.value if label is not None else "unlabeled",
                    is_link=candidate.relation == LINK_RELATION,
                    confidence=candidate.confidence,
                    already_linked=candidate.already_linked,
                    diary=is_diary_name(candidate.new_note_path) and is_diary_name(candidate.old_note_path),
                    dropped_by=dropped_by,
                )
            )

    samples = {}
    stages = {name: {} for name, _label in STAGES}
    rule_hits = {}
    for split in SPLITS:
        subset = [row for row in rows if split == "all" or row.split == split]
        sections = len({row.section for row in subset})
        samples[split] = {"pairs": len(subset), "new_sections": sections}
        links = [row for row in subset if row.is_link]
        open_combos = _unlinked_gold_link_combos(subset)
        for index, (name, _label) in enumerate(STAGES):
            removed = set(RULE_ORDER[:index])
            kept = [row for row in links if row.dropped_by not in removed]
            stages[name][split] = _stage_figures(kept, sections, open_combos)
        rule_hits[split] = _rule_hits_alone(links, min_confidence)

    return {
        "min_confidence": min_confidence,
        "samples": samples,
        "stages": [
            {"name": name, "label": label, "splits": stages[name]} for name, label in STAGES
        ],
        "rule_hits_alone": rule_hits,
        "note": SAMPLING_NOTE,
    }


def _unlinked_gold_link_combos(rows: Sequence[_Row]) -> set[tuple[str, str]]:
    """金标是互链的对所在的（新笔记，旧笔记）组合里，P1 没命中的那些。"""
    linked = {row.combo for row in rows if row.already_linked}
    return {row.combo for row in rows if row.gold == "link"} - linked


def _stage_figures(kept: Sequence[_Row], sections: int, open_combos: set[tuple[str, str]]) -> dict[str, object]:
    gold = Counter(row.gold for row in kept)
    kept_combos = {row.combo for row in kept}
    return {
        "suggestions": len(kept),
        "gold": {key: gold.get(key, 0) for key, _label in GOLD_KINDS},
        "gold_link_share": _ratio(gold.get("link", 0), len(kept)),
        "unlinked_gold_combos_kept": _ratio(len(open_combos & kept_combos), len(open_combos)),
        "per_new_section": round(len(kept) / sections, 4) if sections else None,
    }


def _rule_hits_alone(links: Sequence[_Row], min_confidence: float) -> dict[str, int]:
    """每条规则单独命中多少对（只看判成互链的对，不看顺序）。P4 单独算时按（新笔记，旧笔记）分组。"""
    groups: dict[tuple[str, str], list[_Row]] = {}
    for row in links:
        groups.setdefault(row.combo, []).append(row)
    p4 = 0
    for group in groups.values():
        candidates = [
            LinkCandidate(
                relation=LINK_RELATION, new_note_path="", old_note_path="", confidence=row.confidence,
                already_linked=False,
            )
            for row in group
        ]
        p4 += len(same_old_note_drops(candidates, range(len(candidates))))
    return {
        RULE_ALREADY_LINKED: sum(1 for row in links if row.already_linked),
        RULE_LOW_CONFIDENCE: sum(1 for row in links if is_low_confidence(row.confidence, min_confidence)),
        RULE_DIARY: sum(1 for row in links if row.diary),
        RULE_SAME_OLD_NOTE: p4,
    }


# ---------------------------------------------------------------- 读文件、头部


def load_inputs(pairs_path: Path, labels_path: Path, judgments_path: Path) -> tuple[list, list, list]:
    loaded = []
    for name, path, model in (
        ("--pairs", pairs_path, CandidatePair),
        ("--labels", labels_path, LabelRecord),
        ("--judgments", judgments_path, PairJudgment),
    ):
        if not path.is_file():
            raise ReportError(f"{name} 指定的文件不存在")
        try:
            loaded.append(read_jsonl(path, model))
        except (OSError, ValueError) as exc:
            raise ReportError(f"{name} 指定的文件读不了（{type(exc).__name__}）") from exc
    return loaded[0], loaded[1], loaded[2]


def git_worktree_dirty(root: Path) -> bool | None:
    """工作区有没有未提交的改动（含没跟踪的文件，不含忽略的）；拿不到时为 None。"""
    try:
        completed = subprocess.run(
            ["git", "status", "--porcelain"], cwd=root, capture_output=True, text=True, timeout=30, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0:
        return None
    return bool(completed.stdout.strip())


def build_report(
    pairs_path: Path,
    labels_path: Path,
    judgments_path: Path,
    *,
    min_confidence: float = DEFAULT_LINK_MIN_CONFIDENCE,
    code_version: Callable[[], str | None] | None = None,
    worktree_dirty: Callable[[], bool | None] | None = None,
) -> dict[str, object]:
    """读三个文件、算、加上头部。`code_version` / `worktree_dirty` 默认看本仓库的 git（测试里换掉）。"""
    min_confidence = check_min_confidence(min_confidence)
    pairs, labels, judgments = load_inputs(pairs_path, labels_path, judgments_path)
    figures = evaluate(pairs, labels, judgments, min_confidence=min_confidence)
    code_version_fn = code_version if code_version is not None else (lambda: git_code_version(ROOT_DIR))
    dirty_fn = worktree_dirty if worktree_dirty is not None else (lambda: git_worktree_dirty(ROOT_DIR))
    header = {
        "code_version": code_version_fn() or None,
        "worktree_dirty": dirty_fn(),
        "inputs_sha256": {
            "pairs": sha256_file(pairs_path)[:SHA_PREFIX],
            "labels": sha256_file(labels_path)[:SHA_PREFIX],
            "judgments": sha256_file(judgments_path)[:SHA_PREFIX],
        },
        "run_id": judgments_path.resolve().parent.name,
    }
    return {**header, **figures}


# ---------------------------------------------------------------- 画


def _share(ratio: dict[str, object]) -> str:
    if not ratio["n"]:
        return "无"
    return f"{ratio['k']}/{ratio['n']}（{ratio['rate'] * 100:.1f}%）"


def _per_section(value: float | None) -> str:
    return "无" if value is None else f"{value:.2f}"


def render_report(report: dict[str, object]) -> list[str]:
    dirty = {True: "有", False: "没有", None: "未知"}[report["worktree_dirty"]]
    sha = report["inputs_sha256"]
    samples = report["samples"]
    lines = [
        "互链规则报表（冻结数据，W11）",
        f"代码版本：{report['code_version'] or '未知'}；工作区有没有未提交的改动：{dirty}",
        f"输入的 sha256（前 {SHA_PREFIX} 位）：pairs {sha['pairs']}；labels {sha['labels']}；judgments {sha['judgments']}",
        f"判断运行：{report['run_id']}",
        f"门槛：{report['min_confidence']:g}",
        "样本：" + "；".join(
            f"{split} {samples[split]['pairs']} 对、{samples[split]['new_sections']} 个新章节" for split in SPLITS
        ),
        "",
        "一、逐步加规则（只看判成互链的对；金标构成按 互链/不动/合并/取代/没标）",
    ]
    for stage in report["stages"]:
        lines.append(f"【{stage['label']}】")
        for split in SPLITS:
            figures = stage["splits"][split]
            gold = "、".join(f"{label} {figures['gold'][key]}" for key, label in GOLD_KINDS)
            lines.append(
                f"  {split}：互链建议 {figures['suggestions']} 对（金标 {gold}）；"
                f"金标是互链 {_share(figures['gold_link_share'])}；"
                f"金标是互链且没有链接的组合还留着 {_share(figures['unlinked_gold_combos_kept'])}；"
                f"每个新章节 {_per_section(figures['per_new_section'])} 条"
            )
    lines += ["", "二、每条规则单独命中多少对（只看判成互链的对，不看顺序）"]
    for split in SPLITS:
        hits = report["rule_hits_alone"][split]
        lines.append("  " + f"{split}：" + "；".join(f"{RULE_LABELS[rule]} {hits[rule]}" for rule in RULE_ORDER))
    lines += ["", report["note"]]
    return lines


# ---------------------------------------------------------------- 命令行


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="link_rules_report.py",
        description="冻结数据上的互链规则报表（W11）：对已有的判断套四条规则，逐步出数。只打印计数，不打印笔记内容。",
    )
    parser.add_argument("--pairs", type=Path, required=True, help="pairs.jsonl（CandidatePair）")
    parser.add_argument("--labels", type=Path, required=True, help="标注 jsonl（LabelRecord；金标取 primary）")
    parser.add_argument("--judgments", type=Path, required=True, help="判断 jsonl（PairJudgment）；所在目录名当作运行号")
    parser.add_argument(
        "--min-confidence", type=float, default=DEFAULT_LINK_MIN_CONFIDENCE, help="P2 的门槛（0 到 1，默认 0.6）"
    )
    parser.add_argument("--json", action="store_true", help="按 JSON 打印同样的内容")
    return parser


def main(
    argv: Iterable[str] | None = None,
    *,
    code_version: Callable[[], str | None] | None = None,
    worktree_dirty: Callable[[], bool | None] | None = None,
) -> int:
    args = _build_arg_parser().parse_args(None if argv is None else list(argv))
    try:
        check_min_confidence(args.min_confidence)
    except ValueError:
        print("报表没有生成：--min-confidence 要在 0 到 1 之间", file=sys.stderr)
        return 2
    try:
        report = build_report(
            args.pairs,
            args.labels,
            args.judgments,
            min_confidence=args.min_confidence,
            code_version=code_version,
            worktree_dirty=worktree_dirty,
        )
    except ReportError as exc:
        print(f"报表没有生成：{exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        for line in render_report(report):
            print(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
