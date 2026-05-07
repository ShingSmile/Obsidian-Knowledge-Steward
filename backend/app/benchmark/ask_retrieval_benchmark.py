from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path
from typing import Any

from app.benchmark.ask_dataset import AskBenchmarkCase, AskBenchmarkDataset, load_ask_benchmark_dataset
from app.benchmark.ask_retrieval_metrics import compute_case_mode_metrics, compute_mode_summary
from app.benchmark.ask_retrieval_modes import (
    RETRIEVAL_BENCHMARK_LIMIT,
    RetrievalBenchmarkMode,
    RetrievalBenchmarkModeError,
    run_retrieval_mode,
)
from app.config import ROOT_DIR, Settings
from app.indexing.store import connect_sqlite, initialize_index_db
from app.retrieval.strategy import ChunkingStrategy, resolve_chunking_strategy


TASK_058_V1_SCHEMA_VERSION = 1
TASK_058_V1_BENCHMARK_KIND = "ask_retrieval"
TASK_058_V1_CASE_SELECTION_RULE = "task_058_v1_headline_38"
_TASK_058_V1_ALLOWED_BUCKETS = {
    "single_hop",
    "multi_hop",
    "metadata_filter",
}
_TASK_058_V1_MODES = (
    RetrievalBenchmarkMode.FTS_ONLY,
    RetrievalBenchmarkMode.VECTOR_ONLY,
    RetrievalBenchmarkMode.HYBRID_RRF,
)
_TASK_072_COMPARISON_KIND = "chunking_strategy_ab"
_TASK_076_QUERY_PARSER_COMPARISON_KIND = "query_parser_ab"
_TASK_072_COMPARISON_STRATEGIES = (
    ChunkingStrategy.V1_HEADING,
    ChunkingStrategy.V2_SECTION_CHUNK,
)
_RETRIEVAL_METRIC_KEYS = (
    "Recall@5",
    "Recall@10",
    "NDCG@10",
    "LocatorExact@5",
    "LocatorExact@10",
    "LocatorNDCG@10",
)


def _metric_contract() -> dict[str, object]:
    return {
        "headline_match_rule": "note_path + excerpt_anchor",
        "headline_metrics": ["Recall@5", "Recall@10", "NDCG@10"],
        "locator_exact_match_rule": "note_path + heading_path + excerpt_anchor",
        "locator_exact_metrics": ["LocatorExact@5", "LocatorExact@10", "LocatorNDCG@10"],
    }


def select_task_058_v1_cases(
    dataset: AskBenchmarkDataset,
) -> tuple[list[AskBenchmarkCase], list[dict[str, str]]]:
    selected_cases: list[AskBenchmarkCase] = []
    excluded_cases: list[dict[str, str]] = []

    for case in dataset.cases:
        if case.allow_tool:
            excluded_cases.append(
                {
                    "case_id": case.case_id,
                    "bucket": case.bucket,
                    "exclusion_reason": "allow_tool=true",
                }
            )
            continue
        if case.bucket not in _TASK_058_V1_ALLOWED_BUCKETS:
            excluded_cases.append(
                {
                    "case_id": case.case_id,
                    "bucket": case.bucket,
                    "exclusion_reason": "bucket_not_in_task_058_v1",
                }
            )
            continue
        selected_cases.append(case)

    return selected_cases, excluded_cases


def build_default_output_path(results_dir: Path) -> Path:
    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    return results_dir / f"retrieval-benchmark-{timestamp}.json"


def write_retrieval_benchmark_result(result: dict[str, Any], output_path: Path) -> Path:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return output_path


def _strategy_config(strategy: ChunkingStrategy) -> dict[str, object]:
    return {
        "chunking_strategy": strategy.value,
        "retrieval_modes": [mode.value for mode in _TASK_058_V1_MODES],
        "case_selection_rule": TASK_058_V1_CASE_SELECTION_RULE,
        "top_k": RETRIEVAL_BENCHMARK_LIMIT,
    }


def _build_initial_strategy_result(
    *,
    dataset_version: int,
    selected_cases: list[AskBenchmarkCase],
    excluded_cases: list[dict[str, str]],
    resolved_strategy: ChunkingStrategy,
    rerank_enabled: bool = False,
    rerank_config: dict[str, object] | None = None,
    rerank_status: str | None = None,
) -> dict[str, Any]:
    selected_case_count = len(selected_cases)
    result: dict[str, Any] = {
        "schema_version": TASK_058_V1_SCHEMA_VERSION,
        "benchmark_kind": TASK_058_V1_BENCHMARK_KIND,
        "run_status": "passed",
        "chunking_strategy": resolved_strategy.value,
        "effective_strategy_config": _strategy_config(resolved_strategy),
        "metric_contract": _metric_contract(),
        "dataset_version": dataset_version,
        "dataset_schema_version": dataset_version,
        "selected_case_count": selected_case_count,
        "selected_case_ids": [case.case_id for case in selected_cases],
        "excluded_cases": excluded_cases,
        "modes": {
            mode.value: {
                "status": "pending",
                "selected_case_count": selected_case_count,
            }
            for mode in _TASK_058_V1_MODES
        },
        "cases": [
            {
                "case_id": case.case_id,
                "bucket": case.bucket,
                "user_query": case.user_query,
                "expected_locators": [locator.to_dict() for locator in case.expected_relevant_locators],
                "mode_results": [],
            }
            for case in selected_cases
        ],
    }
    if rerank_enabled or rerank_config is not None:
        cfg = rerank_config or {
            "rerank_provider": "huggingface",
            "rerank_model": "BAAI/bge-reranker-v2-m3",
            "rerank_top_k": 50,
        }
        result["rerank_enabled"] = True
        result["rerank_provider"] = cfg.get("rerank_provider", "huggingface")
        result["rerank_model"] = cfg.get("rerank_model", "BAAI/bge-reranker-v2-m3")
        result["rerank_top_k"] = cfg.get("rerank_top_k", 50)
        if rerank_status is not None or "rerank_status" not in result:
            result["rerank_status"] = rerank_status
    return result


def _compute_bucket_mode_summary(
    *,
    selected_cases: list[AskBenchmarkCase],
    case_metrics: list[dict[str, object]],
) -> dict[str, dict[str, float]]:
    metrics_by_bucket: dict[str, list[dict[str, object]]] = {}
    for case, metrics in zip(selected_cases, case_metrics, strict=True):
        metrics_by_bucket.setdefault(case.bucket, []).append(metrics)
    return {
        bucket: compute_mode_summary(bucket_metrics)
        for bucket, bucket_metrics in sorted(metrics_by_bucket.items())
    }


def _extract_parser_metadata(response: Any) -> dict[str, Any]:
    """Extract query parser metadata from a RetrievalSearchResponse."""
    metadata: dict[str, Any] = {}
    qp_status = getattr(response, "query_parser_status", None)
    if qp_status is not None:
        metadata["query_parser_status"] = qp_status
    qp_latency = getattr(response, "query_parser_latency_ms", None)
    if qp_latency is not None:
        metadata["query_parser_latency_ms"] = qp_latency
    structured_query = getattr(response, "structured_query", None)
    if structured_query is not None:
        if hasattr(structured_query, "model_dump"):
            metadata["structured_query"] = structured_query.model_dump(mode="json")
        elif isinstance(structured_query, dict):
            metadata["structured_query"] = structured_query
    routing_decisions = getattr(response, "routing_decisions", None)
    if routing_decisions is not None:
        if hasattr(routing_decisions, "model_dump"):
            metadata["routing_decisions"] = routing_decisions.model_dump(mode="json")
        elif isinstance(routing_decisions, dict):
            metadata["routing_decisions"] = routing_decisions
    return metadata


def _run_ask_retrieval_benchmark_on_connection(
    *,
    connection: Any,
    settings: Settings,
    dataset_version: int,
    selected_cases: list[AskBenchmarkCase],
    excluded_cases: list[dict[str, str]],
    chunking_strategy: ChunkingStrategy | str | None = None,
    request_metadata: dict[str, object] | None = None,
    branch_pool_size: int | None = None,
    rerank_enabled: bool = False,
) -> dict[str, Any]:
    resolved_strategy = resolve_chunking_strategy(
        settings=settings,
        chunking_strategy=chunking_strategy,
    )
    result = _build_initial_strategy_result(
        dataset_version=dataset_version,
        selected_cases=selected_cases,
        excluded_cases=excluded_cases,
        resolved_strategy=resolved_strategy,
        rerank_enabled=rerank_enabled,
        rerank_status="ok" if rerank_enabled else None,
    )

    completed_modes: list[str] = []
    case_metrics_by_mode: dict[str, list[dict[str, object]]] = {}

    for mode_index, mode in enumerate(_TASK_058_V1_MODES):
        mode_key = mode.value
        mode_case_metrics: list[dict[str, object]] = []
        pending_mode_results: list[dict[str, object]] = []
        try:
            for case_index, case in enumerate(selected_cases):
                retrieval_limit = branch_pool_size if branch_pool_size is not None else RETRIEVAL_BENCHMARK_LIMIT
                response = run_retrieval_mode(
                    connection=connection,
                    query=case.user_query,
                    settings=settings,
                    mode=mode,
                    chunking_strategy=resolved_strategy,
                    request_metadata=request_metadata,
                    limit=retrieval_limit,
                    rerank_override=rerank_enabled,
                )
                candidates = response.candidates
                case_metrics = compute_case_mode_metrics(case.expected_relevant_locators, candidates)
                mode_case_metrics.append(case_metrics)
                pending_mode_results.append(
                    {
                        "mode": mode_key,
                        "top_k": RETRIEVAL_BENCHMARK_LIMIT,
                        "retrieved_candidates": [
                            candidate.model_dump(mode="json", exclude_none=True) for candidate in candidates
                        ],
                        **case_metrics,
                    }
                )
                # Populate parser metadata on the case record (first mode only)
                if mode_index == 0 and request_metadata and request_metadata.get("use_query_parser"):
                    parser_meta = _extract_parser_metadata(response)
                    result["cases"][case_index].update(parser_meta)
        except RetrievalBenchmarkModeError as exc:
            result["run_status"] = "failed"
            for completed_mode in completed_modes:
                result["modes"][completed_mode]["status"] = "completed_before_failure"
                result["modes"][completed_mode]["failure_reason"] = (
                    f"mode completed before benchmark stopped on {mode_key} failure"
                )
            result["modes"][mode_key]["status"] = "failed"
            result["modes"][mode_key]["failure_reason"] = str(exc)
            for remaining_mode in _TASK_058_V1_MODES[mode_index + 1 :]:
                result["modes"][remaining_mode.value]["status"] = "not_run"
                result["modes"][remaining_mode.value]["failure_reason"] = "benchmark stopped after mode failure"
            break

        for case_record, mode_result in zip(result["cases"], pending_mode_results, strict=True):
            case_record["mode_results"].append(mode_result)

        completed_modes.append(mode_key)
        case_metrics_by_mode[mode_key] = mode_case_metrics

    if result["run_status"] == "passed":
        for mode_key, case_metrics in case_metrics_by_mode.items():
            result["modes"][mode_key]["status"] = "passed"
            result["modes"][mode_key]["summary_metrics"] = compute_mode_summary(case_metrics)
            result["modes"][mode_key]["bucket_summary_metrics"] = _compute_bucket_mode_summary(
                selected_cases=selected_cases,
                case_metrics=case_metrics,
            )

    return result


def run_ask_retrieval_benchmark(
    settings: Settings,
    dataset_path: Path | None = None,
    output_path: Path | None = None,
    chunking_strategy: ChunkingStrategy | str | None = None,
    request_metadata: dict[str, object] | None = None,
    *,
    branch_pool_size: int | None = None,
    rerank_enabled: bool = False,
) -> dict[str, Any]:
    dataset = load_ask_benchmark_dataset(dataset_path)
    selected_cases, excluded_cases = select_task_058_v1_cases(dataset)
    if not selected_cases:
        raise RuntimeError("Task 058 retrieval benchmark selected zero eligible cases.")

    initialized_db_path = initialize_index_db(settings.index_db_path, settings=settings)
    connection = connect_sqlite(initialized_db_path)

    try:
        result = _run_ask_retrieval_benchmark_on_connection(
            connection=connection,
            settings=settings,
            dataset_version=dataset.schema_version,
            selected_cases=selected_cases,
            excluded_cases=excluded_cases,
            chunking_strategy=chunking_strategy,
            request_metadata=request_metadata,
            branch_pool_size=branch_pool_size,
            rerank_enabled=rerank_enabled,
        )
    finally:
        connection.close()

    artifact_path = output_path or build_default_output_path(ROOT_DIR / "eval" / "results")
    write_retrieval_benchmark_result(result, artifact_path)
    return result


def build_chunking_strategy_comparison_result(
    *,
    dataset_version: int,
    excluded_cases: list[dict[str, str]],
    strategy_results: dict[ChunkingStrategy | str, dict[str, Any]],
) -> dict[str, Any]:
    normalized_results = {
        _normalize_strategy_key(strategy): result
        for strategy, result in strategy_results.items()
    }
    missing_strategies = [
        strategy.value
        for strategy in _TASK_072_COMPARISON_STRATEGIES
        if strategy not in normalized_results
    ]
    if missing_strategies:
        raise ValueError(f"Missing comparison result for strategies: {', '.join(missing_strategies)}")

    baseline_result = normalized_results[ChunkingStrategy.V1_HEADING]
    candidate_result = normalized_results[ChunkingStrategy.V2_SECTION_CHUNK]
    selected_case_ids = _extract_selected_case_ids(baseline_result)
    candidate_case_ids = _extract_selected_case_ids(candidate_result)
    if selected_case_ids != candidate_case_ids:
        raise ValueError("Chunking strategy comparison requires the same selected case IDs for v1 and v2.")

    run_status = (
        "passed"
        if all(result.get("run_status") == "passed" for result in normalized_results.values())
        else "failed"
    )
    return {
        "schema_version": TASK_058_V1_SCHEMA_VERSION,
        "benchmark_kind": TASK_058_V1_BENCHMARK_KIND,
        "comparison_kind": _TASK_072_COMPARISON_KIND,
        "run_status": run_status,
        "dataset_version": dataset_version,
        "dataset_schema_version": dataset_version,
        "selected_case_count": len(selected_case_ids),
        "selected_case_ids": selected_case_ids,
        "excluded_cases": excluded_cases,
        "chunking_strategies": [strategy.value for strategy in _TASK_072_COMPARISON_STRATEGIES],
        "metric_contract": _metric_contract(),
        "effective_strategy_config": {
            strategy.value: _strategy_config(strategy)
            for strategy in _TASK_072_COMPARISON_STRATEGIES
        },
        "strategy_results": {
            strategy.value: normalized_results[strategy]
            for strategy in _TASK_072_COMPARISON_STRATEGIES
        },
        "aggregate_deltas": _compute_strategy_deltas(
            baseline_result=baseline_result,
            candidate_result=candidate_result,
        ),
    }


def run_ask_retrieval_strategy_comparison(
    settings: Settings,
    dataset_path: Path | None = None,
    output_path: Path | None = None,
) -> dict[str, Any]:
    dataset = load_ask_benchmark_dataset(dataset_path)
    selected_cases, excluded_cases = select_task_058_v1_cases(dataset)
    if not selected_cases:
        raise RuntimeError("Task 058 retrieval benchmark selected zero eligible cases.")

    initialized_db_path = initialize_index_db(settings.index_db_path, settings=settings)
    connection = connect_sqlite(initialized_db_path)

    try:
        strategy_results = {
            strategy: _run_ask_retrieval_benchmark_on_connection(
                connection=connection,
                settings=settings,
                dataset_version=dataset.schema_version,
                selected_cases=selected_cases,
                excluded_cases=excluded_cases,
                chunking_strategy=strategy,
            )
            for strategy in _TASK_072_COMPARISON_STRATEGIES
        }
        result = build_chunking_strategy_comparison_result(
            dataset_version=dataset.schema_version,
            excluded_cases=excluded_cases,
            strategy_results=strategy_results,
        )
    finally:
        connection.close()

    artifact_path = output_path or build_default_output_path(ROOT_DIR / "eval" / "results")
    write_retrieval_benchmark_result(result, artifact_path)
    return result


_RERANK_AB_KIND = "rerank_ab"


def build_rerank_comparison_result(
    *,
    dataset_version: int,
    excluded_cases: list[dict[str, str]],
    baseline_result: dict[str, Any],
    rerank_result: dict[str, Any],
) -> dict[str, Any]:
    baseline_case_ids = _extract_selected_case_ids(baseline_result)
    rerank_case_ids = _extract_selected_case_ids(rerank_result)
    if baseline_case_ids != rerank_case_ids:
        raise ValueError(
            "Rerank comparison requires the same selected case IDs "
            "for baseline and rerank passes."
        )

    run_status = (
        "passed"
        if baseline_result.get("run_status") == "passed"
        and rerank_result.get("run_status") == "passed"
        else "failed"
    )
    return {
        "schema_version": TASK_058_V1_SCHEMA_VERSION,
        "benchmark_kind": TASK_058_V1_BENCHMARK_KIND,
        "comparison_kind": _RERANK_AB_KIND,
        "run_status": run_status,
        "dataset_version": dataset_version,
        "dataset_schema_version": dataset_version,
        "selected_case_count": len(baseline_case_ids),
        "selected_case_ids": baseline_case_ids,
        "excluded_cases": excluded_cases,
        "strategy_results": [
            {
                "variant": "baseline",
                **{k: v for k, v in baseline_result.items() if k != "excluded_cases"},
            },
            {
                "variant": "rerank",
                **{k: v for k, v in rerank_result.items() if k != "excluded_cases"},
            },
        ],
    }


def run_ask_retrieval_rerank_comparison(
    settings: Settings,
    dataset_path: Path | None = None,
    output_path: Path | None = None,
    chunking_strategy: ChunkingStrategy | str | None = None,
) -> dict[str, Any]:
    dataset = load_ask_benchmark_dataset(dataset_path)
    selected_cases, excluded_cases = select_task_058_v1_cases(dataset)
    if not selected_cases:
        raise RuntimeError("Task 058 retrieval benchmark selected zero eligible cases.")

    initialized_db_path = initialize_index_db(settings.index_db_path, settings=settings)
    connection = connect_sqlite(initialized_db_path)

    try:
        baseline_result = _run_ask_retrieval_benchmark_on_connection(
            connection=connection,
            settings=settings,
            dataset_version=dataset.schema_version,
            selected_cases=selected_cases,
            excluded_cases=excluded_cases,
            chunking_strategy=chunking_strategy,
            rerank_enabled=False,
        )
        rerank_result = _run_ask_retrieval_benchmark_on_connection(
            connection=connection,
            settings=settings,
            dataset_version=dataset.schema_version,
            selected_cases=selected_cases,
            excluded_cases=excluded_cases,
            chunking_strategy=chunking_strategy,
            rerank_enabled=True,
        )
        result = build_rerank_comparison_result(
            dataset_version=dataset.schema_version,
            excluded_cases=excluded_cases,
            baseline_result=baseline_result,
            rerank_result=rerank_result,
        )
    finally:
        connection.close()

    artifact_path = output_path or build_default_output_path(ROOT_DIR / "eval" / "results")
    write_retrieval_benchmark_result(result, artifact_path)
    return result


def _normalize_strategy_key(strategy: ChunkingStrategy | str) -> ChunkingStrategy:
    if isinstance(strategy, ChunkingStrategy):
        return strategy
    return ChunkingStrategy(strategy)


def _extract_selected_case_ids(result: dict[str, Any]) -> list[str]:
    selected_case_ids = result.get("selected_case_ids")
    if not isinstance(selected_case_ids, list):
        raise ValueError("retrieval benchmark result must contain selected_case_ids list")
    return [str(case_id) for case_id in selected_case_ids]


def _compute_strategy_deltas(
    *,
    baseline_result: dict[str, Any],
    candidate_result: dict[str, Any],
) -> dict[str, dict[str, float]]:
    deltas: dict[str, dict[str, float]] = {}
    baseline_modes = baseline_result.get("modes", {})
    candidate_modes = candidate_result.get("modes", {})
    if not isinstance(baseline_modes, dict) or not isinstance(candidate_modes, dict):
        return deltas

    for mode in _TASK_058_V1_MODES:
        mode_key = mode.value
        baseline_summary = baseline_modes.get(mode_key, {}).get("summary_metrics")
        candidate_summary = candidate_modes.get(mode_key, {}).get("summary_metrics")
        if not isinstance(baseline_summary, dict) or not isinstance(candidate_summary, dict):
            continue
        deltas[mode_key] = {
            metric: float(candidate_summary.get(metric, 0.0)) - float(baseline_summary.get(metric, 0.0))
            for metric in _RETRIEVAL_METRIC_KEYS
        }
    return deltas


def build_query_parser_comparison_result(
    *,
    dataset_version: int,
    excluded_cases: list[dict[str, str]],
    parser_off_result: dict[str, Any],
    parser_on_result: dict[str, Any],
) -> dict[str, Any]:
    selected_case_ids = _extract_selected_case_ids(parser_off_result)
    parser_on_case_ids = _extract_selected_case_ids(parser_on_result)
    if selected_case_ids != parser_on_case_ids:
        raise ValueError("Query parser comparison requires the same selected case IDs for both passes.")

    run_status = (
        "passed"
        if parser_off_result.get("run_status") == "passed"
        and parser_on_result.get("run_status") == "passed"
        else "failed"
    )
    return {
        "schema_version": TASK_058_V1_SCHEMA_VERSION,
        "benchmark_kind": TASK_058_V1_BENCHMARK_KIND,
        "comparison_kind": _TASK_076_QUERY_PARSER_COMPARISON_KIND,
        "run_status": run_status,
        "dataset_version": dataset_version,
        "dataset_schema_version": dataset_version,
        "selected_case_count": len(selected_case_ids),
        "selected_case_ids": selected_case_ids,
        "excluded_cases": excluded_cases,
        "metric_contract": _metric_contract(),
        "child_results": {
            "parser_off": parser_off_result,
            "parser_on": parser_on_result,
        },
        "aggregate_deltas": _compute_query_parser_deltas(
            parser_off_result=parser_off_result,
            parser_on_result=parser_on_result,
        ),
    }


def _compute_query_parser_deltas(
    *,
    parser_off_result: dict[str, Any],
    parser_on_result: dict[str, Any],
) -> dict[str, dict[str, float]]:
    return _compute_strategy_deltas(
        baseline_result=parser_off_result,
        candidate_result=parser_on_result,
    )


def run_ask_retrieval_query_parser_comparison(
    settings: Settings,
    dataset_path: Path | None = None,
    output_path: Path | None = None,
    *,
    chunking_strategy: ChunkingStrategy | str | None = None,
    branch_pool_size: int | None = None,
) -> dict[str, Any]:
    dataset = load_ask_benchmark_dataset(dataset_path)
    selected_cases, excluded_cases = select_task_058_v1_cases(dataset)
    if not selected_cases:
        raise RuntimeError("Task 058 retrieval benchmark selected zero eligible cases.")

    initialized_db_path = initialize_index_db(settings.index_db_path, settings=settings)
    connection = connect_sqlite(initialized_db_path)

    try:
        parser_off_result = _run_ask_retrieval_benchmark_on_connection(
            connection=connection,
            settings=settings,
            dataset_version=dataset.schema_version,
            selected_cases=selected_cases,
            excluded_cases=excluded_cases,
            chunking_strategy=chunking_strategy,
            request_metadata=None,
            branch_pool_size=branch_pool_size,
        )
        parser_on_result = _run_ask_retrieval_benchmark_on_connection(
            connection=connection,
            settings=settings,
            dataset_version=dataset.schema_version,
            selected_cases=selected_cases,
            excluded_cases=excluded_cases,
            chunking_strategy=chunking_strategy,
            request_metadata={"use_query_parser": True},
            branch_pool_size=branch_pool_size,
        )
        result = build_query_parser_comparison_result(
            dataset_version=dataset.schema_version,
            excluded_cases=excluded_cases,
            parser_off_result=parser_off_result,
            parser_on_result=parser_on_result,
        )
    finally:
        connection.close()

    artifact_path = output_path or build_default_output_path(ROOT_DIR / "eval" / "results")
    write_retrieval_benchmark_result(result, artifact_path)
    return result
