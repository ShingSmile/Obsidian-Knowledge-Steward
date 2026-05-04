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

from app.benchmark.ask_answer_benchmark import (  # noqa: E402
    run_ask_answer_benchmark,
    run_ask_answer_query_parser_comparison,
    run_ask_answer_strategy_comparison,
)
from app.benchmark.ask_answer_benchmark_judge import (  # noqa: E402
    JudgeConfigOverrides,
    resolve_judge_provider_config,
)
from app.benchmark.ask_answer_benchmark_preflight import run_answer_benchmark_preflight  # noqa: E402
from app.benchmark.ask_retrieval_preflight import preflight_query_parser  # noqa: E402
from app.config import get_settings  # noqa: E402


def _build_arg_parser() -> "argparse.ArgumentParser":
    import argparse

    parser = argparse.ArgumentParser(prog="run_answer_benchmark.py")
    parser.add_argument("--mode", choices=("smoke", "full"), default="smoke")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--dataset", type=Path)
    strategy_group = parser.add_mutually_exclusive_group()
    strategy_group.add_argument(
        "--chunking-strategy",
        choices=("v1_heading", "v2_section_chunk"),
        default=None,
    )
    strategy_group.add_argument(
        "--compare-strategies",
        action="store_true",
        help="Run v1_heading and v2_section_chunk on the same selected answer cases.",
    )
    qp_group = parser.add_mutually_exclusive_group()
    qp_group.add_argument(
        "--with-query-parser",
        action="store_true",
        help="Run with query parser enabled.",
    )
    qp_group.add_argument(
        "--compare-query-parser",
        action="store_true",
        help="Run parser-off vs parser-on A/B comparison.",
    )
    parser.add_argument("--retrieval-artifact", type=Path)
    parser.add_argument(
        "--variant",
        action="append",
        choices=("hybrid", "hybrid_assembly", "hybrid_assembly_gate"),
        dest="variant_ids",
        help="Run only the selected answer benchmark variant. Repeat to select multiple variants.",
    )
    parser.add_argument("--case-limit", type=int)
    parser.add_argument("--judge", choices=("enabled", "disabled"), default="disabled")
    parser.add_argument("--judge-provider-name", default="")
    parser.add_argument("--judge-base-url", default="")
    parser.add_argument("--judge-api-key", default="")
    parser.add_argument("--judge-model", default="")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_arg_parser()
    try:
        args = parser.parse_args(argv)
        settings = get_settings()

        # Cross-group mutex: --compare-query-parser X --compare-strategies
        if args.compare_query_parser and args.compare_strategies:
            print(
                "ERROR: --compare-query-parser is mutually exclusive with --compare-strategies.",
                file=sys.stderr,
            )
            return 1

        if args.compare_query_parser or args.with_query_parser:
            preflight_query_parser(settings)

        judge_enabled = args.judge == "enabled"
        judge_provider_config = resolve_judge_provider_config(
            settings,
            JudgeConfigOverrides(
                provider_name=args.judge_provider_name or "",
                base_url=args.judge_base_url or "",
                api_key=args.judge_api_key or "",
                model=args.judge_model or "",
            ),
        )
        preflight = run_answer_benchmark_preflight(
            settings=settings,
            mode=args.mode,
            dataset_path=args.dataset,
            smoke_subset_path=(
                ROOT_DIR / "eval" / "benchmark" / "ask_answer_benchmark_smoke_cases.json"
                if args.mode == "smoke"
                else None
            ),
            judge_enabled=judge_enabled,
            judge_provider_config=judge_provider_config,
        )
        if preflight.status != "ok":
            print(f"ERROR: {preflight.message}", file=sys.stderr)
            return 1

        if args.compare_query_parser:
            result = run_ask_answer_query_parser_comparison(
                settings=settings,
                mode=args.mode,
                dataset_path=args.dataset,
                output_path=args.output,
                judge_enabled=judge_enabled,
                judge_provider_config=judge_provider_config,
                chunking_strategy=args.chunking_strategy,
                retrieval_artifact_path=args.retrieval_artifact,
                variant_ids=args.variant_ids,
                case_limit=args.case_limit,
            )
        elif args.compare_strategies:
            result = run_ask_answer_strategy_comparison(
                settings=settings,
                mode=args.mode,
                dataset_path=args.dataset,
                output_path=args.output,
                judge_enabled=judge_enabled,
                judge_provider_config=judge_provider_config,
                retrieval_artifact_path=args.retrieval_artifact,
                variant_ids=args.variant_ids,
                case_limit=args.case_limit,
            )
        elif args.with_query_parser:
            result = run_ask_answer_benchmark(
                settings=settings,
                mode=args.mode,
                dataset_path=args.dataset,
                output_path=args.output,
                judge_enabled=judge_enabled,
                judge_provider_config=judge_provider_config,
                chunking_strategy=args.chunking_strategy,
                retrieval_artifact_path=args.retrieval_artifact,
                variant_ids=args.variant_ids,
                case_limit=args.case_limit,
                use_query_parser=True,
            )
        else:
            result = run_ask_answer_benchmark(
                settings=settings,
                mode=args.mode,
                dataset_path=args.dataset,
                output_path=args.output,
                judge_enabled=judge_enabled,
                judge_provider_config=judge_provider_config,
                chunking_strategy=args.chunking_strategy,
                retrieval_artifact_path=args.retrieval_artifact,
                variant_ids=args.variant_ids,
                case_limit=args.case_limit,
            )
        return 0 if result.get("run_status") == "passed" else 1
    except (OSError, json.JSONDecodeError, RuntimeError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
