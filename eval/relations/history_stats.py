"""E0b 修改历史统计：给库的 git 仓库，出“入库后又被改”和“成批进来”的计数（只读，只打印计数和数字）。

    backend/.venv/bin/python eval/relations/history_stats.py --repo <库的 git 仓库> [--since 2026-06-01] [--config <回放配置>]

谱系用 `app.relations.timeline.build_lineage`（只走主线、改名连续、一次新增超过 `BULK_IMPORT_THRESHOLD` 篇算批量导入），
排除目录照回放配置里的 `exclude_dirs`（读法同 `eval/relations/build_pool.py::_load_exclude_dirs`，匹配规则同
`timeline._excluded_by_dir`：任一层目录名等于排除名，且看这篇笔记待过的所有路径）。只打印计数、比例和平均数，
不打印笔记的路径、标题、正文、文件夹名。

每组数先全部历史、再 `--since` 之后（按“新增时间”不早于 `--since` 当天 0 点 UTC 算；没给 `--since` 就没有第二组）：

1. 入库后 24 小时内又被改过的笔记数 ÷ 新增的笔记数；这些被改过的笔记，24 小时内平均再改几次、7 天内平均再改几次
   （按提交数）。批量导入的提交里新增的笔记另列一行，不和单篇 / 小批新增的混在一起。
2. 成批进来：批量导入的提交数、它们新增的笔记数、全部新增的笔记数、最大的一次新增多少篇。

卡里没写、这里补定的：
- “被改”= 新增之后的提交里，这篇笔记的内容（blob）和上一个版本不同。纯改名（内容一字未变）不算被改；改名同时
  改了内容的算一次（Obsidian 先建再写再改名的习惯，`build_lineage` 也把改名提交当版本）。
- 24 小时、7 天都从新增提交的提交时间算起，含端点；“7 天内平均再改几次”包含 24 小时内的那几次，
  分母都是“24 小时内被改过的笔记数”（同一批笔记，两个窗口可比）。
- 删除不算被改；已删除的笔记照样计入新增（它们是入库过的）。
- 没带 `--config` 就不排除任何目录（不去猜 `data/private/` 下的默认位置），并在输出里写明排除目录个数，
  避免和带配置的数混着看；被排除的笔记数单独报，不进任何一组。
- 观察期不足的笔记（新增时间 + 24 小时 / 7 天晚于仓库里最后一次提交）仍留在分母里，不剔除（剔除会让数字更好看），
  只在每行后面报出个数，由读的人判断。
- 一次新增数的最大值按“新增提交”分组数，含不到批量门槛的小批；`--since` 只留新增时间在其后的笔记。
- 仓库里没有笔记，或某一行分母为 0 时，比例和平均写“没有数”，不写 0。
"""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys

ROOT_DIR = Path(__file__).resolve().parents[2]
BACKEND_DIR = ROOT_DIR / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.relations.timeline import (  # noqa: E402
    BULK_IMPORT_THRESHOLD,
    NoteLineage,
    _excluded_by_dir,
    _lineage_paths,
    build_lineage,
)

WINDOW_SHORT = timedelta(hours=24)
WINDOW_LONG = timedelta(days=7)


def _load_exclude_dirs(config_path: Path) -> list[str]:
    data = json.loads(config_path.read_text(encoding="utf-8"))
    exclude_dirs = data.get("exclude_dirs", [])
    if not isinstance(exclude_dirs, list):
        raise ValueError(f"{config_path}: 'exclude_dirs' must be a list")
    return [str(item) for item in exclude_dirs]


def content_edit_times(lineage: NoteLineage) -> list[datetime]:
    """新增之后每次“内容变了”的提交时间（和上一个版本 blob 不同；纯改名不算）。"""
    times: list[datetime] = []
    previous = lineage.versions[0].blob if lineage.versions else None
    for version in lineage.versions[1:]:
        if version.blob != previous:
            times.append(version.time)
        previous = version.blob
    return times


def _edit_stats(notes: list[NoteLineage], last_commit_time: datetime | None) -> dict[str, object]:
    """一组笔记（新增的）的“入库后又被改”计数。"""
    edited = 0
    short_total = 0
    long_total = 0
    short_unobserved = 0
    long_unobserved = 0
    for note in notes:
        edits = content_edit_times(note)
        short = sum(1 for t in edits if t - note.first_add_time <= WINDOW_SHORT)
        long = sum(1 for t in edits if t - note.first_add_time <= WINDOW_LONG)
        if short > 0:
            edited += 1
            short_total += short
            long_total += long
        if last_commit_time is not None:
            if note.first_add_time + WINDOW_SHORT > last_commit_time:
                short_unobserved += 1
            if note.first_add_time + WINDOW_LONG > last_commit_time:
                long_unobserved += 1
    return {
        "added": len(notes),
        "edited_24h": edited,
        "mean_edits_24h": (short_total / edited) if edited else None,
        "mean_edits_7d": (long_total / edited) if edited else None,
        "unobserved_24h": short_unobserved,
        "unobserved_7d": long_unobserved,
    }


def _bulk_stats(notes: list[NoteLineage]) -> dict[str, int]:
    per_commit = Counter(note.first_add_commit for note in notes)
    bulk_commits = {note.first_add_commit for note in notes if note.bulk_import}
    return {
        "bulk_commits": len(bulk_commits),
        "bulk_notes": sum(1 for note in notes if note.bulk_import),
        "added": len(notes),
        "max_per_commit": max(per_commit.values(), default=0),
    }


def compute_stats(
    lineages: dict[str, NoteLineage],
    *,
    exclude_dirs: list[str],
    since: datetime | None,
) -> dict[str, object]:
    """纯函数：谱系 -> 统计数。`since` 为 None 时不做筛选。"""
    kept = [n for n in lineages.values() if not _excluded_by_dir(_lineage_paths(n), exclude_dirs)]
    excluded_notes = len(lineages) - len(kept)
    moments = [n.first_add_time for n in kept]
    for note in kept:
        moments.extend(v.time for v in note.versions)
    last_commit_time = max(moments) if moments else None
    if since is not None:
        kept = [n for n in kept if n.first_add_time >= since]
    plain = [n for n in kept if not n.bulk_import]
    bulk = [n for n in kept if n.bulk_import]
    return {
        "excluded_notes": excluded_notes,
        "plain": _edit_stats(plain, last_commit_time),
        "bulk_notes_edit": _edit_stats(bulk, last_commit_time),
        "bulk": _bulk_stats(kept),
    }


def _ratio(numerator: int, denominator: int) -> str:
    if denominator == 0:
        return f"{numerator} / {denominator}（没有数）"
    return f"{numerator} / {denominator} = {numerator / denominator * 100:.2f}%"


def _mean(value: float | None) -> str:
    return "没有数" if value is None else f"{value:.2f}"


def _edit_lines(label: str, stats: dict[str, object]) -> list[str]:
    return [
        f"{label}：新增 {stats['added']} 篇，24 小时内又被改过 {_ratio(stats['edited_24h'], stats['added'])}",
        f"{label}：被改过的笔记平均 24 小时内再改 {_mean(stats['mean_edits_24h'])} 次，7 天内再改 {_mean(stats['mean_edits_7d'])} 次（按提交数）",
        f"{label}：观察期不足 24 小时的 {stats['unobserved_24h']} 篇，不足 7 天的 {stats['unobserved_7d']} 篇（仍在分母里）",
    ]


def render(result: dict[str, object], title: str) -> list[str]:
    lines = [title]
    lines.extend(_edit_lines("单篇或小批新增", result["plain"]))
    lines.extend(_edit_lines("批量导入新增", result["bulk_notes_edit"]))
    bulk = result["bulk"]
    lines.append(
        f"成批进来：批量导入的提交 {bulk['bulk_commits']} 个（一次新增超过 {BULK_IMPORT_THRESHOLD} 篇），"
        f"它们新增 {bulk['bulk_notes']} 篇，全部新增 {bulk['added']} 篇，最大的一次新增 {bulk['max_per_commit']} 篇"
    )
    return lines


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="history_stats.py",
        description="E0b 修改历史统计：入库后又被改、成批进来（只打印计数和数字，不打印路径、标题、正文）。",
    )
    parser.add_argument("--repo", type=Path, required=True, help="库的 git 仓库（只读）。")
    parser.add_argument("--since", default=None, help="再报一组：新增时间不早于这天 0 点（UTC）的笔记，格式 2026-06-01。")
    parser.add_argument("--config", type=Path, default=None, help="回放配置（读 exclude_dirs）；不给就不排除目录。")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_arg_parser().parse_args(argv)
    since = datetime.strptime(args.since, "%Y-%m-%d").replace(tzinfo=timezone.utc) if args.since else None
    exclude_dirs = _load_exclude_dirs(args.config) if args.config else []
    lineages = build_lineage(args.repo)
    print(f"笔记 {len(lineages)} 篇；排除目录 {len(exclude_dirs)} 个" + ("" if args.config else "（没给 --config，不排除）"))
    first = compute_stats(lineages, exclude_dirs=exclude_dirs, since=None)
    print(f"被排除目录挡掉的笔记：{first['excluded_notes']} 篇")
    print()
    for line in render(first, "一、全部历史"):
        print(line)
    if since is not None:
        print()
        second = compute_stats(lineages, exclude_dirs=exclude_dirs, since=since)
        for line in render(second, f"二、{args.since} 之后新增的"):
            print(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
