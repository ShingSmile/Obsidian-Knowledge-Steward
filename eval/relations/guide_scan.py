"""T21a CLI: scan a Markdown vault's git history into ``scan.json``.

    backend/.venv/bin/python eval/relations/guide_scan.py --repo <git repo> \\
        (--until <commit> | --before <YYYY-MM-DD>) [--config replay_config.json] --out <dir>

Writes ``<out>/scan.json`` (folder overview, overlap events, summary by
folder pair; see ``app.relations.guide.scan``). Read-only against ``--repo``.

Privacy: stdout carries counts only -- the cutoff's short hash, commit /
note / folder / event counts, the counts by "what happened afterwards",
elapsed time and peak memory. Paths, titles and note text go to
``scan.json`` alone, in the directory the caller chose.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import resource
import sys
import time

ROOT_DIR = Path(__file__).resolve().parents[2]
BACKEND_DIR = ROOT_DIR / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.relations.guide.scan import commit_before, scan_history  # noqa: E402


def _load_exclude_dirs(config_path: Path) -> list[str]:
    """``exclude_dirs`` from a replay config (same format and check as ``build_pool.py``)."""
    data = json.loads(config_path.read_text(encoding="utf-8"))
    exclude_dirs = data.get("exclude_dirs", [])
    if not isinstance(exclude_dirs, list):
        raise ValueError("--config: 'exclude_dirs' must be a list")
    return [str(item) for item in exclude_dirs]


def _parse_before(text: str) -> datetime:
    """An ISO date or date-time; without a zone it is UTC (``2025-12-01`` = that day's 00:00 UTC)."""
    moment = datetime.fromisoformat(text)
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=timezone.utc)


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="guide_scan.py",
        description="Model-free history scan of a git repository of Markdown notes (T21a).",
    )
    parser.add_argument("--repo", type=Path, required=True, help="Git repository to scan (read only).")
    cutoff = parser.add_mutually_exclusive_group(required=True)
    cutoff.add_argument("--until", help="Cutoff commit (inclusive).")
    cutoff.add_argument(
        "--before",
        help="Cutoff = last first-parent commit of HEAD whose commit time is before this date (UTC if no zone).",
    )
    parser.add_argument("--config", type=Path, default=None, help="Replay config JSON whose 'exclude_dirs' to use.")
    parser.add_argument("--out", type=Path, required=True, help="Directory to write scan.json into.")
    return parser


def _peak_mb(who: int) -> float:
    return resource.getrusage(who).ru_maxrss / 1024  # ru_maxrss is in KiB on Linux


def main(argv: list[str] | None = None) -> int:
    args = _build_arg_parser().parse_args(argv)
    started = time.monotonic()

    repo: Path = args.repo
    exclude_dirs = _load_exclude_dirs(args.config) if args.config else []
    until = args.until if args.until else commit_before(repo, _parse_before(args.before))
    scan = scan_history(repo, until=until, exclude_dirs=exclude_dirs)

    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "scan.json").write_text(scan.to_json(), encoding="utf-8")

    counts = scan.counts
    groups = scan.summary()
    after = {
        "new_deleted": sum(row.new_deleted for row in groups),
        "old_deleted": sum(row.old_deleted for row in groups),
        "old_absorbed_new": sum(row.old_absorbed_new for row in groups),
        "old_links_new": sum(row.old_links_new for row in groups),
        "new_links_old": sum(row.new_links_old for row in groups),
        "old_moved": sum(row.old_moved for row in groups),
        "both_alive": sum(row.both_alive for row in groups),
        "numbers_differ": sum(row.numbers_differ for row in groups),
    }
    print(f"截止提交 (until): {scan.until_commit[:8]}")
    print(f"扫过的提交 (commits_scanned): {counts.commits_scanned}，其中改动笔记的: {counts.commits_with_note_changes}")
    print(f"截止时笔记数 (notes_at_cutoff): {counts.notes_at_cutoff}")
    print(f"截止时文件夹数 (folders_at_cutoff): {counts.folders_at_cutoff}")
    print(
        f"新增笔记 (notes_added): {counts.notes_added}，"
        f"入库时有合格章节的: {counts.notes_added_with_eligible_sections}"
    )
    print(f"重合事件 (events): {counts.events}，文件夹对分组数: {len(groups)}")
    print("之后发生了什么（事件计数）:")
    for name, value in after.items():
        print(f"  {name}: {value}")
    print(f"跳过: 读不出的 blob {counts.unreadable_blobs}，解析失败的笔记 {counts.unparsable_notes}")
    print(f"用时: {time.monotonic() - started:.1f} s")
    print(
        f"内存峰值: 本进程 {_peak_mb(resource.RUSAGE_SELF):.1f} MB，"
        f"git 子进程 {_peak_mb(resource.RUSAGE_CHILDREN):.1f} MB"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
