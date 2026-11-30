"""T04 CLI: clone the author's vault and build the replay pool.

Clones (or updates) a local copy of the author's notes vault, reconstructs
every markdown note's git lineage on that clone's mainline, classifies each
note into the replay pool or an exclusion reason (T11 rework: now including
any dot-prefixed directory at any depth, e.g. a hidden/plugin folder --
never authored vault content), stratified-samples 64 of the eligible ones
by month, splits them 70/30 into dev/test by first-add time, and writes
``pool.jsonl`` + ``pool_report.md`` + a run manifest under
``<out>`` (``--out``, for a trial run) or else ``data/private/replay/<version>/``.

The vault clone itself (``--clone-dir``, default: T11 rework --
``shared_dir()/vault-clone``) is a resource shared across every dataset
version -- ``--out`` never redirects it, only where this run's own
``pool.jsonl``/``pool_report.md``/manifest land.

Privacy: this script's stdout and ``pool_report.md`` only ever contain
counts, note_keys, commit hashes and dates -- never a note's title, path or
body text. The clone itself (and the private ``pool.jsonl``, which does
carry each selected note's path) stays under ``data/private/`` and is never
printed.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import subprocess
import sys

ROOT_DIR = Path(__file__).resolve().parents[2]
BACKEND_DIR = ROOT_DIR / "backend"
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.relations import (  # noqa: E402
    append_jsonl,
    finish_manifest,
    new_run_id,
    replay_dir,
    shared_dir,
    start_manifest,
)
from app.relations.timeline import (  # noqa: E402
    build_lineage,
    classify_notes,
    select_pool,
)

UTC = timezone.utc

DEFAULT_SOURCE = "git@github.com:ShingSmile/everyday.git"
DEFAULT_WINDOW_START = datetime(2025, 12, 1, tzinfo=UTC)
DEFAULT_WINDOW_END = datetime(2026, 11, 27, tzinfo=UTC)  # exclusive upper bound -> through 2026-11-26
DEFAULT_N = 64
DEFAULT_SEED = 20261126
DEFAULT_MIN_CHARS = 200

# Safety guards (task card: "先停下，把计数写进汇报，不要自行调整阈值或窗口").
# Deliberately *not* CLI flags: there is no override for them, only for the
# dataset parameters above.
MIN_POOL_SIZE = 64
MAX_BULK_IMPORT_COMMITS = 20

_REASON_LABELS: dict[str, str] = {
    "bulk_import": "批量导入 (bulk_import)",
    "out_of_window": "窗口外 (out_of_window)",
    "excluded_dir": "结构目录 (excluded_dir)",
    "dot_dir": "点开头目录 (dot_dir)",
    "no_creation_version": "无可取版本 (no_creation_version)",
    "too_short": "正文过短 (too_short)",
}


def _run_git(*args: str, cwd: Path | None = None) -> str:
    result = subprocess.run(
        ["git", *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        cwd=cwd,
        check=True,
    )
    return result.stdout


def ensure_clone(source: str, dest: Path) -> str:
    """Clone (if missing) or fetch+sync (if present) ``dest`` from ``source``.

    Always ends with ``dest`` checked out, detached, at the remote's
    default branch tip, and returns that HEAD commit. Every git call here
    runs with ``cwd=dest`` (or targets ``dest`` for the initial clone) --
    this never touches any other checkout.
    """
    if not (dest / ".git").exists():
        dest.parent.mkdir(parents=True, exist_ok=True)
        _run_git("clone", source, str(dest))

    _run_git("fetch", "origin", cwd=dest)
    remote_info = _run_git("remote", "show", "origin", cwd=dest)
    default_branch: str | None = None
    for line in remote_info.splitlines():
        line = line.strip()
        if line.startswith("HEAD branch:"):
            default_branch = line.split(":", 1)[1].strip()
            break
    if not default_branch:
        raise RuntimeError("ensure_clone: could not determine the remote's default branch")

    _run_git("checkout", "--detach", f"origin/{default_branch}", cwd=dest)
    return _run_git("rev-parse", "HEAD", cwd=dest).strip()


def _load_exclude_dirs(config_path: Path) -> list[str]:
    data = json.loads(config_path.read_text(encoding="utf-8"))
    exclude_dirs = data.get("exclude_dirs", [])
    if not isinstance(exclude_dirs, list):
        raise ValueError(f"{config_path}: 'exclude_dirs' must be a list")
    return [str(item) for item in exclude_dirs]


def _parse_window_start(text: str) -> datetime:
    return datetime.strptime(text, "%Y-%m-%d").replace(tzinfo=UTC)


def _parse_window_end(text: str) -> datetime:
    """Inclusive on the given calendar day: the day after it, at midnight UTC."""
    return datetime.strptime(text, "%Y-%m-%d").replace(tzinfo=UTC) + timedelta(days=1)


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="build_pool.py",
        description="Clone the author's vault and build the T04 replay pool (new-note timeline + dev/test split).",
    )
    parser.add_argument("--source", default=DEFAULT_SOURCE, help="Git URL to clone the author's vault from.")
    parser.add_argument(
        "--clone-dir",
        type=Path,
        default=None,
        help="Where to clone/update the vault (default: shared_dir()/vault-clone, shared across versions).",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="Path to replay_config.json (default: <replay root>/replay_config.json).",
    )
    parser.add_argument("--version", default="v1", help="Replay dataset version sub-directory (default: v1).")
    parser.add_argument(
        "--out",
        type=Path,
        default=None,
        help="Directory to write pool.jsonl / pool_report.md / this run's manifest to "
        "(default: replay_dir(version)). For a trial run only -- the vault clone always "
        "comes from --clone-dir / shared_dir(), never from --out.",
    )
    parser.add_argument("--n", type=int, default=DEFAULT_N, help="Pool size to sample (default: 64).")
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED, help="Sampling seed (default: 20261126).")
    parser.add_argument(
        "--min-chars", type=int, default=DEFAULT_MIN_CHARS, help="Minimum body length after stripping frontmatter."
    )
    parser.add_argument(
        "--window-start",
        type=_parse_window_start,
        default=DEFAULT_WINDOW_START,
        metavar="YYYY-MM-DD",
        help="Inclusive window start date (default: 2025-12-01).",
    )
    parser.add_argument(
        "--window-end",
        type=_parse_window_end,
        default=DEFAULT_WINDOW_END,
        metavar="YYYY-MM-DD",
        help="Inclusive window end date (default: 2026-11-26).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(argv)

    version = args.version
    clone_dir: Path = args.clone_dir or (shared_dir() / "vault-clone")
    config_path: Path = args.config or (replay_dir(version).parent / "replay_config.json")
    out_dir: Path = args.out if args.out is not None else replay_dir(version)

    run_id = new_run_id("pool")
    manifest = start_manifest(
        run_id,
        argv=sys.argv[1:] if argv is None else list(argv),
        inputs=[config_path],
        config={
            "source": args.source,
            "clone_dir": str(clone_dir),
            "version": version,
            "out_dir": str(out_dir),
            "window_start": args.window_start.isoformat(),
            "window_end": args.window_end.isoformat(),
            "n": args.n,
            "seed": args.seed,
            "min_chars": args.min_chars,
        },
    )

    exclude_dirs = _load_exclude_dirs(config_path)

    print(f"克隆/更新中: {clone_dir}")
    head_commit = ensure_clone(args.source, clone_dir)
    print(f"克隆 HEAD: {head_commit}")

    lineages = build_lineage(clone_dir)
    classified = classify_notes(
        lineages,
        clone_dir,
        window=(args.window_start, args.window_end),
        exclude_dirs=exclude_dirs,
        min_chars=args.min_chars,
    )

    reason_counts: dict[str, int] = {}
    for item in classified:
        reason_counts[item.reason] = reason_counts.get(item.reason, 0) + 1
    eligible_count = reason_counts.get("eligible", 0)
    bulk_import_commits = {
        item.lineage.first_add_commit for item in classified if item.reason == "bulk_import"
    }

    print(f"合格池大小: {eligible_count}")
    print(f"批量导入提交数: {len(bulk_import_commits)}")
    print("各排除原因计数:")
    for reason, label in _REASON_LABELS.items():
        print(f"  {label}: {reason_counts.get(reason, 0)}")

    if eligible_count < MIN_POOL_SIZE:
        print(
            f"STOP: 合格池大小 {eligible_count} 少于下限 {MIN_POOL_SIZE}，"
            "按任务卡要求停止，不写 pool.jsonl / pool_report.md / manifest.json。"
        )
        return 1
    if len(bulk_import_commits) > MAX_BULK_IMPORT_COMMITS:
        print(
            f"STOP: 识别出的批量导入提交数 {len(bulk_import_commits)} 超过上限 {MAX_BULK_IMPORT_COMMITS}，"
            "按任务卡要求停止，不写 pool.jsonl / pool_report.md / manifest.json。"
        )
        return 1

    pool = select_pool(
        lineages,
        clone_dir,
        window=(args.window_start, args.window_end),
        exclude_dirs=exclude_dirs,
        min_chars=args.min_chars,
        n=args.n,
        seed=args.seed,
    )
    dev_count = sum(1 for entry in pool if entry.split == "dev")
    test_count = sum(1 for entry in pool if entry.split == "test")
    print(f"入选: {len(pool)} (dev={dev_count}, test={test_count})")

    out_dir.mkdir(parents=True, exist_ok=True)
    pool_path = out_dir / "pool.jsonl"
    if pool_path.exists():
        pool_path.unlink()  # append_jsonl() appends; start from a clean file for a fresh run.
    append_jsonl(pool_path, pool)

    report_path = out_dir / "pool_report.md"
    report_path.write_text(
        _render_report(
            run_id=run_id,
            head_commit=head_commit,
            window=(args.window_start, args.window_end),
            eligible_count=eligible_count,
            reason_counts=reason_counts,
            bulk_import_commit_count=len(bulk_import_commits),
            pool=pool,
        ),
        encoding="utf-8",
    )

    manifest_path = out_dir / "runs" / run_id / "manifest.json"
    finish_manifest(manifest, outputs=[pool_path, report_path], write_to=manifest_path)

    print(f"写入: {pool_path}")
    print(f"写入: {report_path}")
    print(f"写入: {manifest_path}")
    return 0


def _render_report(
    *,
    run_id: str,
    head_commit: str,
    window: tuple[datetime, datetime],
    eligible_count: int,
    reason_counts: dict[str, int],
    bulk_import_commit_count: int,
    pool: list,
) -> str:
    dev_count = sum(1 for entry in pool if entry.split == "dev")
    test_count = sum(1 for entry in pool if entry.split == "test")
    lines = [
        "# T04 回放池报告",
        "",
        f"- 运行: {run_id}",
        f"- 克隆 HEAD: {head_commit}",
        f"- 窗口: {window[0].date().isoformat()} ~ {(window[1] - timedelta(days=1)).date().isoformat()}（含两端)",
        f"- 合格池大小: {eligible_count}",
        f"- 批量导入提交数: {bulk_import_commit_count}",
        f"- 入选: {len(pool)} (dev={dev_count}, test={test_count})",
        "",
        "## 排除原因计数",
        "",
        "| 原因 | 计数 |",
        "|---|---|",
    ]
    for reason, label in _REASON_LABELS.items():
        lines.append(f"| {label} | {reason_counts.get(reason, 0)} |")
    lines += [
        "",
        "## 入选清单",
        "",
        "（只列 note_key、提交号与日期；不含标题、路径或正文）",
        "",
        "| note_key | split | first_add_time | first_add_commit | content_commit | snapshot_commit |",
        "|---|---|---|---|---|---|",
    ]
    for entry in pool:
        lines.append(
            f"| {entry.note_key} | {entry.split} | {entry.first_add_time.isoformat()} "
            f"| {entry.first_add_commit[:7]} | {entry.content_commit[:7]} | {entry.snapshot_commit[:7]} |"
        )
    lines.append("")
    return "\n".join(lines)


if __name__ == "__main__":
    raise SystemExit(main())
