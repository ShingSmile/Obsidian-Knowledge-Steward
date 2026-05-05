from __future__ import annotations

from pathlib import Path
import json
import sys


ROOT_DIR = Path(__file__).resolve().parents[2]
BACKEND_DIR = ROOT_DIR / "backend"
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.benchmark.ask_retrieval_benchmark import (  # noqa: E402
    run_ask_retrieval_benchmark,
    run_ask_retrieval_rerank_comparison,
    run_ask_retrieval_strategy_comparison,
)
from app.benchmark.ask_retrieval_preflight import (  # noqa: E402
    check_rerank_provider_preflight,
    run_local_retrieval_preflight,
)
from app.config import get_settings  # noqa: E402


def _build_arg_parser() -> "argparse.ArgumentParser":
    import argparse

    parser = argparse.ArgumentParser(prog="run_retrieval_benchmark.py")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--dataset", type=Path)
    parser.add_argument(
        "--rerank",
        action="store_true",
        help="Enable rerank on the selected single strategy.",
    )
    parser.add_argument(
        "--chunking-strategy",
        choices=("v1_heading", "v2_section_chunk"),
        default=None,
        help="Chunking strategy for single-strategy or --compare-rerank mode.",
    )
    strategy_group = parser.add_mutually_exclusive_group()
    strategy_group.add_argument(
        "--compare-strategies",
        action="store_true",
        help="Run v1_heading and v2_section_chunk on the same selected retrieval cases.",
    )
    strategy_group.add_argument(
        "--compare-rerank",
        action="store_true",
        help="Run baseline and +rerank on the same selected strategy.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_arg_parser()
    try:
        args = parser.parse_args(argv)
        settings = get_settings()
        preflight = run_local_retrieval_preflight(settings=settings)
        if preflight.status != "ok":
            print(f"ERROR: {preflight.message}", file=sys.stderr)
            return 1

        if args.rerank or args.compare_rerank:
            rerank_preflight = check_rerank_provider_preflight()
            if rerank_preflight.status != "ok":
                print(f"ERROR: {rerank_preflight.message}", file=sys.stderr)
                return 1

        if args.rerank and args.compare_rerank:
            print("ERROR: --rerank and --compare-rerank are mutually exclusive", file=sys.stderr)
            return 1

        if args.compare_strategies and args.chunking_strategy is not None:
            print("ERROR: --chunking-strategy cannot be used with --compare-strategies", file=sys.stderr)
            return 1

        if args.compare_rerank:
            result = run_ask_retrieval_rerank_comparison(
                settings=settings,
                dataset_path=args.dataset,
                output_path=args.output,
                chunking_strategy=args.chunking_strategy,
            )
        elif args.compare_strategies:
            result = run_ask_retrieval_strategy_comparison(
                settings=settings,
                dataset_path=args.dataset,
                output_path=args.output,
            )
        else:
            result = run_ask_retrieval_benchmark(
                settings=settings,
                dataset_path=args.dataset,
                output_path=args.output,
                chunking_strategy=args.chunking_strategy,
                rerank_enabled=args.rerank,
            )
        return 0 if result.get("run_status") == "passed" else 1
    except (OSError, json.JSONDecodeError, RuntimeError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
