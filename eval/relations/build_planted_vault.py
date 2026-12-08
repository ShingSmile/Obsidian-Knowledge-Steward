"""T20a CLI: check a planted-habit world, or build its vault, answer key and exam cases.

    backend/.venv/bin/python eval/relations/build_planted_vault.py --world <world dir> \\
        (--out <dir> | --check-only) [--seed N] [--history-per-slot K] [--start-date YYYY-MM-DD]

World format: ``eval/relations/planted/README.md``. ``--check-only`` lists
every rule the world breaks (which unit, which rule) and exits 1 if there is
any. With ``--out`` the world is checked first (nothing is built if it breaks a
rule), then ``<out>/vault`` (git repository), ``planted.json``, ``cases.json``
and ``build_stats.json`` are written and the built vault is self-checked with
the T21a history scan; a failed self-check exits 3 and leaves ``<out>`` for
inspection. ``<out>`` must be missing or empty.

Stdout carries counts, the HEAD commit and the two files' sha256 -- never which
slot got which habit (that is only in ``planted.json``). Note counts are notes
ever added per kind, not notes at HEAD, which merges would make habit-dependent.
"""
from __future__ import annotations

import argparse
from datetime import date
from pathlib import Path
import sys

ROOT_DIR = Path(__file__).resolve().parents[2]
BACKEND_DIR = ROOT_DIR / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.relations.planted import (  # noqa: E402
    DEFAULT_HISTORY_PER_SLOT,
    DEFAULT_SEED,
    DEFAULT_START_DATE,
    build_planted_vault,
    check_world,
)

EXIT_INVALID_WORLD = 1
EXIT_USAGE = 2
EXIT_SELF_CHECK_FAILED = 3


def _positive_int(text: str) -> int:
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return value


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="build_planted_vault.py",
        description="Check a planted-habit world, or build its vault, answer key and exam cases (T20a).",
    )
    parser.add_argument("--world", type=Path, required=True, help="World directory (world.json + units/).")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--out", type=Path, help="Output directory (missing or empty).")
    mode.add_argument("--check-only", action="store_true", help="Only check the world against the README rules.")
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED, help=f"Default {DEFAULT_SEED}.")
    parser.add_argument(
        "--history-per-slot",
        type=_positive_int,
        default=DEFAULT_HISTORY_PER_SLOT,
        help=f"Units of each duplicate / version slot that go into the history. Default {DEFAULT_HISTORY_PER_SLOT}.",
    )
    parser.add_argument(
        "--start-date",
        type=date.fromisoformat,
        default=DEFAULT_START_DATE,
        help=f"First possible commit day, YYYY-MM-DD. Default {DEFAULT_START_DATE.isoformat()}.",
    )
    return parser


def _joined(pairs: dict) -> str:
    return "，".join(f"{key} {value}" for key, value in pairs.items())


def main(argv: list[str] | None = None) -> int:
    args = _build_arg_parser().parse_args(argv)
    world, violations = check_world(args.world, history_per_slot=args.history_per_slot)
    for violation in violations:
        print(violation)
    print(f"原料校验：违反 {len(violations)} 条")
    if violations:
        if not args.check_only:
            print("原料不合规，不建库。")
        return EXIT_INVALID_WORLD
    if args.check_only:
        return 0
    assert world is not None

    out: Path = args.out
    if out.exists() and any(out.iterdir()):
        print(f"输出目录不是空的：{out}", file=sys.stderr)
        return EXIT_USAGE
    result = build_planted_vault(
        world, out, seed=args.seed, history_per_slot=args.history_per_slot, start_date=args.start_date
    )
    stats = result.stats
    slots = "，".join(f"{slot} {c['history_units']}/{c['cases']}" for slot, c in stats["slots"].items())
    print(f"笔记数（历史里新增过的，按类别）：{_joined(stats['notes_by_kind'])}")
    print(f"提交数：{stats['commits']}")
    print(f"各槽（进历史的单元/考题）：{slots}")
    print(
        f"习惯（槽数）：重复槽 {_joined(stats['habits']['duplicate'])}；"
        f"数值槽 {_joined(stats['habits']['new_version'])}"
    )
    print(f"考题（按答案）：{_joined(stats['cases_by_category'])}")
    print(f"HEAD：{result.head}")
    print(f"planted.json sha256：{stats['sha256']['planted.json']}")
    print(f"cases.json sha256：{stats['sha256']['cases.json']}")
    for violation in result.violations:
        print(f"自检违反：{violation}")
    print(f"自检：违反 {len(result.violations)} 条")
    return EXIT_SELF_CHECK_FAILED if result.violations else 0


if __name__ == "__main__":
    raise SystemExit(main())
