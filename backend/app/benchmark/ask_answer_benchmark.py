from __future__ import annotations

from dataclasses import replace
from datetime import datetime
import json
import subprocess
from pathlib import Path
from time import perf_counter
from typing import Any, Literal, Sequence
from uuid import uuid4

from app.benchmark.ask_answer_benchmark_judge import (
    JUDGE_PROMPT_VERSION,
    JudgeCitation,
    JudgeInput,
    JudgeProviderConfig,
    JudgeScore,
    aggregate_judge_scores,
    judge_score_to_payload,
    score_answer_with_judge,
)
from app.benchmark.ask_answer_benchmark_scoring import (
    aggregate_answer_benchmark_variant_scores,
    build_rule_score_payload,
    build_rule_variant_aggregate_payload,
    score_answer_benchmark_case,
)
from app.benchmark.ask_answer_benchmark_variants import (
    ANSWER_BENCHMARK_VARIANTS,
    AskAnswerBenchmarkVariant,
    build_answer_benchmark_metadata,
    load_answer_benchmark_smoke_case_ids,
    resolve_answer_benchmark_variants,
    resolve_answer_benchmark_prompt_version,
)
from app.benchmark.ask_dataset import AskBenchmarkCase, AskBenchmarkDataset, load_ask_benchmark_dataset
from app.config import ROOT_DIR, Settings
from app.contracts.workflow import WorkflowAction, WorkflowInvokeRequest
from app.graphs.ask_graph import invoke_ask_graph
from app.retrieval.strategy import ChunkingStrategy, RetrievalMode, resolve_chunking_strategy


ANSWER_BENCHMARK_SCHEMA_VERSION = 1
ANSWER_BENCHMARK_KIND = "ask_answer"
ANSWER_BENCHMARK_MODES = ("smoke", "full")
ANSWER_BENCHMARK_SMOKE_SUBSET_VERSION = 1
ANSWER_BENCHMARK_RETRIEVAL_STRATEGY = RetrievalMode.HYBRID_RRF.value
TASK_073_COMPARISON_KIND = "chunking_strategy_ab"
TASK_076_ANSWER_QUERY_PARSER_COMPARISON_KIND = "query_parser_ab"
TASK_073_COMPARISON_STRATEGIES = (
    ChunkingStrategy.V1_HEADING,
    ChunkingStrategy.V2_SECTION_CHUNK,
)
_ANSWER_STRATEGY_DELTA_METRICS = (
    "answer_correctness",
    "rule_answer_correctness",
    "unsupported_claim_rate",
    "rule_unsupported_claim_rate",
    "generated_answer_rate",
    "retrieval_only_rate",
    "no_hit_rate",
    "p50_latency_ms",
    "p95_latency_ms",
    "judge_answer_correctness",
    "judge_unsupported_claim_rate",
)


def build_default_output_path(results_dir: Path) -> Path:
    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    return results_dir / f"answer-benchmark-{timestamp}.json"


def write_answer_benchmark_result(result: dict[str, Any], output_path: Path) -> Path:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return output_path


def run_ask_answer_benchmark(
    settings: Settings,
    mode: Literal["smoke", "full"],
    dataset_path: Path | None = None,
    output_path: Path | None = None,
    *,
    judge_enabled: bool = False,
    judge_provider_config: JudgeProviderConfig | None = None,
    chunking_strategy: ChunkingStrategy | str | None = None,
    retrieval_artifact_path: Path | None = None,
    variant_ids: Sequence[str] | None = None,
    case_limit: int | None = None,
    use_query_parser: bool = False,
) -> dict[str, Any]:
    _validate_answer_benchmark_inputs(
        mode=mode,
        judge_enabled=judge_enabled,
        judge_provider_config=judge_provider_config,
    )
    dataset = load_ask_benchmark_dataset(dataset_path)
    selected_cases = _apply_case_limit(_select_cases(dataset, mode), case_limit)
    selected_variants = resolve_answer_benchmark_variants(variant_ids)
    resolved_strategy = resolve_chunking_strategy(
        settings=settings,
        chunking_strategy=chunking_strategy,
    )
    result = _run_ask_answer_benchmark_for_selected_cases(
        settings=settings,
        mode=mode,
        dataset_version=dataset.schema_version,
        selected_cases=selected_cases,
        selected_variants=selected_variants,
        chunking_strategy=resolved_strategy,
        case_limit=case_limit,
        judge_enabled=judge_enabled,
        judge_provider_config=judge_provider_config,
        retrieval_artifact_path=retrieval_artifact_path,
        use_query_parser=use_query_parser,
    )
    artifact_path = output_path or build_default_output_path(ROOT_DIR / "eval" / "results")
    write_answer_benchmark_result(result, artifact_path)
    return result


def run_ask_answer_strategy_comparison(
    settings: Settings,
    mode: Literal["smoke", "full"],
    dataset_path: Path | None = None,
    output_path: Path | None = None,
    *,
    judge_enabled: bool = False,
    judge_provider_config: JudgeProviderConfig | None = None,
    retrieval_artifact_path: Path | None = None,
    variant_ids: Sequence[str] | None = None,
    case_limit: int | None = None,
) -> dict[str, Any]:
    _validate_answer_benchmark_inputs(
        mode=mode,
        judge_enabled=judge_enabled,
        judge_provider_config=judge_provider_config,
    )
    dataset = load_ask_benchmark_dataset(dataset_path)
    selected_cases = _apply_case_limit(_select_cases(dataset, mode), case_limit)
    selected_variants = resolve_answer_benchmark_variants(variant_ids)
    strategy_results = {
        strategy: _run_ask_answer_benchmark_for_selected_cases(
            settings=settings,
            mode=mode,
            dataset_version=dataset.schema_version,
            selected_cases=selected_cases,
            selected_variants=selected_variants,
            chunking_strategy=strategy,
            case_limit=case_limit,
            judge_enabled=judge_enabled,
            judge_provider_config=judge_provider_config,
            retrieval_artifact_path=retrieval_artifact_path,
        )
        for strategy in TASK_073_COMPARISON_STRATEGIES
    }
    result = build_answer_chunking_strategy_comparison_result(
        dataset_version=dataset.schema_version,
        strategy_results=strategy_results,
    )
    artifact_path = output_path or build_default_output_path(ROOT_DIR / "eval" / "results")
    write_answer_benchmark_result(result, artifact_path)
    return result


def build_answer_query_parser_comparison_result(
    *,
    dataset_version: int,
    parser_off_result: dict[str, Any],
    parser_on_result: dict[str, Any],
) -> dict[str, Any]:
    parser_off_case_ids = _extract_answer_selected_case_ids(parser_off_result)
    parser_on_case_ids = _extract_answer_selected_case_ids(parser_on_result)
    if parser_off_case_ids != parser_on_case_ids:
        raise ValueError("Answer query parser comparison requires the same selected case IDs for both passes.")

    run_status = (
        "passed"
        if parser_off_result.get("run_status") == "passed"
        and parser_on_result.get("run_status") == "passed"
        else "failed"
    )
    return {
        "schema_version": ANSWER_BENCHMARK_SCHEMA_VERSION,
        "benchmark_kind": ANSWER_BENCHMARK_KIND,
        "comparison_kind": TASK_076_ANSWER_QUERY_PARSER_COMPARISON_KIND,
        "run_status": run_status,
        "dataset_version": dataset_version,
        "selected_case_count": len(parser_off_case_ids),
        "selected_case_ids": parser_off_case_ids,
        "child_results": {
            "parser_off": parser_off_result,
            "parser_on": parser_on_result,
        },
        "aggregate_deltas": _compute_answer_query_parser_deltas(
            parser_off_result=parser_off_result,
            parser_on_result=parser_on_result,
        ),
    }


def _compute_answer_query_parser_deltas(
    *,
    parser_off_result: dict[str, Any],
    parser_on_result: dict[str, Any],
) -> dict[str, dict[str, float]]:
    return _compute_answer_strategy_deltas(
        baseline_result=parser_off_result,
        candidate_result=parser_on_result,
    )


def _extract_answer_selected_case_ids(result: dict[str, Any]) -> list[str]:
    selected_case_ids = result.get("selected_case_ids")
    if not isinstance(selected_case_ids, list):
        raise ValueError("answer benchmark result must contain selected_case_ids list")
    return [str(case_id) for case_id in selected_case_ids]


def run_ask_answer_query_parser_comparison(
    settings: Settings,
    mode: Literal["smoke", "full"],
    dataset_path: Path | None = None,
    output_path: Path | None = None,
    *,
    judge_enabled: bool = False,
    judge_provider_config: JudgeProviderConfig | None = None,
    chunking_strategy: ChunkingStrategy | str | None = None,
    retrieval_artifact_path: Path | None = None,
    variant_ids: Sequence[str] | None = None,
    case_limit: int | None = None,
) -> dict[str, Any]:
    _validate_answer_benchmark_inputs(
        mode=mode,
        judge_enabled=judge_enabled,
        judge_provider_config=judge_provider_config,
    )
    dataset = load_ask_benchmark_dataset(dataset_path)
    selected_cases = _apply_case_limit(_select_cases(dataset, mode), case_limit)
    selected_variants = resolve_answer_benchmark_variants(variant_ids)
    resolved_strategy = resolve_chunking_strategy(
        settings=settings,
        chunking_strategy=chunking_strategy,
    )
    parser_off_result = _run_ask_answer_benchmark_for_selected_cases(
        settings=settings,
        mode=mode,
        dataset_version=dataset.schema_version,
        selected_cases=selected_cases,
        selected_variants=selected_variants,
        chunking_strategy=resolved_strategy,
        case_limit=case_limit,
        judge_enabled=judge_enabled,
        judge_provider_config=judge_provider_config,
        retrieval_artifact_path=retrieval_artifact_path,
        use_query_parser=False,
    )
    parser_on_result = _run_ask_answer_benchmark_for_selected_cases(
        settings=settings,
        mode=mode,
        dataset_version=dataset.schema_version,
        selected_cases=selected_cases,
        selected_variants=selected_variants,
        chunking_strategy=resolved_strategy,
        case_limit=case_limit,
        judge_enabled=judge_enabled,
        judge_provider_config=judge_provider_config,
        retrieval_artifact_path=retrieval_artifact_path,
        use_query_parser=True,
    )
    result = build_answer_query_parser_comparison_result(
        dataset_version=dataset.schema_version,
        parser_off_result=parser_off_result,
        parser_on_result=parser_on_result,
    )
    artifact_path = output_path or build_default_output_path(ROOT_DIR / "eval" / "results")
    write_answer_benchmark_result(result, artifact_path)
    return result


def _run_ask_answer_benchmark_for_selected_cases(
    *,
    settings: Settings,
    mode: Literal["smoke", "full"],
    dataset_version: int,
    selected_cases: list[AskBenchmarkCase],
    selected_variants: tuple[AskAnswerBenchmarkVariant, ...],
    chunking_strategy: ChunkingStrategy,
    case_limit: int | None,
    judge_enabled: bool,
    judge_provider_config: JudgeProviderConfig | None,
    retrieval_artifact_path: Path | None = None,
    use_query_parser: bool = False,
) -> dict[str, Any]:
    _validate_answer_benchmark_inputs(
        mode=mode,
        judge_enabled=judge_enabled,
        judge_provider_config=judge_provider_config,
    )

    benchmark_settings = replace(
        settings,
        local_chat_model="",
        retrieval_chunking_strategy=chunking_strategy.value,
    )

    selected_case_ids = [case.case_id for case in selected_cases]
    smoke_subset = mode == "smoke"
    run_timestamp = datetime.now().isoformat(timespec="seconds")
    git_commit = _get_git_commit()
    worktree_dirty = _is_worktree_dirty()

    case_variant_records: list[dict[str, Any]] = []
    variant_scores: dict[str, list[Any]] = {variant.variant_id: [] for variant in selected_variants}
    variant_judge_scores: dict[str, list[JudgeScore]] = {
        variant.variant_id: [] for variant in selected_variants
    }
    variant_expansion_modes: dict[str, dict[str, int]] = {
        variant.variant_id: _zero_context_expansion_modes()
        for variant in selected_variants
    }
    provider_name: str | None = None
    model_name: str | None = None

    for case in selected_cases:
        for variant in selected_variants:
            request = WorkflowInvokeRequest(
                action_type=WorkflowAction.ASK_QA,
                user_query=case.user_query,
                provider_preference="cloud",
                metadata=build_answer_benchmark_metadata(
                    case_id=case.case_id,
                    variant=variant,
                    smoke_subset=smoke_subset,
                    allow_tool=case.allow_tool,
                    chunking_strategy=chunking_strategy.value,
                    use_query_parser=use_query_parser,
                ),
            )
            execution_token = uuid4().hex
            thread_id = (
                f"task059_{case.case_id}_{variant.variant_id}_{execution_token}"
            )
            run_id = f"{thread_id}_run"
            start_time = perf_counter()
            execution = invoke_ask_graph(
                request,
                settings=benchmark_settings,
                thread_id=thread_id,
                run_id=run_id,
            )
            latency_ms = max(0, int((perf_counter() - start_time) * 1000))
            ask_result = execution.ask_result
            assembly_metadata = _extract_assembly_metadata(execution)
            prompt_visible_citation_payloads = _extract_prompt_visible_citation_payloads(execution)
            context_expansion_modes = _count_context_expansion_modes(assembly_metadata)
            _merge_context_expansion_modes(
                variant_expansion_modes[variant.variant_id],
                context_expansion_modes,
            )

            if provider_name is None:
                provider_name = ask_result.provider_name or benchmark_settings.cloud_provider_name
            if model_name is None:
                model_name = ask_result.model_name or benchmark_settings.cloud_chat_model

            case_score = score_answer_benchmark_case(
                case=case,
                ask_result=ask_result,
                latency_ms=latency_ms,
                variant_id=variant.variant_id,
            )
            variant_scores[variant.variant_id].append(case_score)
            runtime_faithfulness = (
                ask_result.runtime_faithfulness.model_dump(mode="json", exclude_none=True)
                if ask_result.runtime_faithfulness is not None
                else None
            )
            citations = _build_citation_payloads(
                ask_result.citations,
                prompt_visible_citation_payloads,
            )
            record: dict[str, Any] = {
                "case_id": case.case_id,
                "bucket": case.bucket,
                "allow_tool": case.allow_tool,
                "variant_id": variant.variant_id,
                "ask_result_mode": ask_result.mode.value,
                "answer_text": ask_result.answer,
                "citations": citations,
                "guardrail_action": (
                    ask_result.guardrail_action.value if ask_result.guardrail_action is not None else None
                ),
                "runtime_faithfulness": runtime_faithfulness,
                "provider_name": ask_result.provider_name,
                "model_name": ask_result.model_name,
                "latency_ms": latency_ms,
                "matched_expected_facts": case_score.matched_expected_facts,
                "missed_expected_facts": case_score.missed_expected_facts,
                "forbidden_claim_hits": case_score.forbidden_claim_hits,
                "final_verdict": case_score.verdict,
                "rule_score": build_rule_score_payload(case_score),
                "context_chunking_strategy": chunking_strategy.value,
                "context_expansion_modes": context_expansion_modes,
                "query_parser_enabled": use_query_parser,
            }
            if judge_enabled:
                judge_input = JudgeInput(
                    case_id=case.case_id,
                    variant_id=variant.variant_id,
                    user_query=case.user_query,
                    expected_facts=list(case.expected_facts),
                    forbidden_claims=list(case.forbidden_claims),
                    answer_text=ask_result.answer,
                    citations=_build_judge_citations(citations),
                    ask_result_mode=ask_result.mode.value,
                    runtime_faithfulness=runtime_faithfulness,
                )
                judge_score = score_answer_with_judge(judge_input, judge_provider_config)
                variant_judge_scores[variant.variant_id].append(judge_score)
                record["judge_score"] = judge_score_to_payload(judge_score)
            case_variant_records.append(record)

    variant_aggregates: dict[str, dict[str, Any]] = {}
    for variant in selected_variants:
        aggregate = aggregate_answer_benchmark_variant_scores(
            variant_id=variant.variant_id,
            case_scores=variant_scores[variant.variant_id],
        )
        aggregate_payload = build_rule_variant_aggregate_payload(aggregate)
        if smoke_subset:
            aggregate_payload.pop("tool_trigger_rate", None)
            aggregate_payload.pop("expected_tool_hit_rate", None)
            aggregate_payload.pop("tool_case_answer_correctness", None)
        else:
            tool_case_scores = [
                case_score
                for case_score in variant_scores[variant.variant_id]
                if case_score.allow_tool
            ]
            aggregate_payload["tool_allowed"] = {
                "tool_trigger_rate": _rounded_ratio(
                    sum(1 for case_score in tool_case_scores if case_score.tool_call_attempted),
                    len(tool_case_scores),
                ),
                "expected_tool_hit_rate": _rounded_ratio(
                    sum(
                        1
                        for case_score in tool_case_scores
                        if case_score.tool_call_used is not None
                        and case_score.tool_call_used in case_score.expected_tool_names
                    ),
                    len(tool_case_scores),
                ),
                "tool_case_answer_correctness": _rounded_ratio(
                    sum(case_score.correctness_points for case_score in tool_case_scores),
                    len(tool_case_scores),
                ),
            }
        if judge_enabled:
            aggregate_payload.update(aggregate_judge_scores(variant_judge_scores[variant.variant_id]))
        aggregate_payload["context_expansion_modes"] = dict(
            variant_expansion_modes[variant.variant_id]
        )
        variant_aggregates[variant.variant_id] = aggregate_payload
    context_expansion_modes_by_variant = {
        variant_id: aggregate["context_expansion_modes"]
        for variant_id, aggregate in variant_aggregates.items()
    }

    result: dict[str, Any] = {
        "schema_version": ANSWER_BENCHMARK_SCHEMA_VERSION,
        "benchmark_kind": ANSWER_BENCHMARK_KIND,
        "benchmark_mode": mode,
        "dataset_version": dataset_version,
        "chunking_strategy": chunking_strategy.value,
        "retrieval_strategy": ANSWER_BENCHMARK_RETRIEVAL_STRATEGY,
        "effective_strategy_config": _strategy_config(
            chunking_strategy=chunking_strategy,
            mode=mode,
            selected_variants=selected_variants,
            case_limit=case_limit,
        ),
        "retrieval_reference": _build_retrieval_reference(
            settings=settings,
            git_commit=git_commit,
            retrieval_artifact_path=retrieval_artifact_path,
        ),
        "context_expansion_modes": context_expansion_modes_by_variant,
        "run_timestamp": run_timestamp,
        "git_commit": git_commit,
        "provider_name": provider_name or benchmark_settings.cloud_provider_name,
        "model_name": model_name or benchmark_settings.cloud_chat_model,
        "prompt_version": resolve_answer_benchmark_prompt_version(),
        "worktree_dirty": worktree_dirty,
        "selected_case_count": len(selected_cases),
        "selected_case_ids": selected_case_ids,
        "case_variant_records": case_variant_records,
        "variant_aggregates": variant_aggregates,
        "judge_run_metadata": (
            {
                "judge_enabled": True,
                "judge_provider_name": judge_provider_config.provider_name,
                "judge_model_name": judge_provider_config.model_name,
                "judge_prompt_version": JUDGE_PROMPT_VERSION,
                "judge_run_timestamp": datetime.now().isoformat(timespec="seconds"),
            }
            if judge_enabled
            else {"judge_enabled": False}
        ),
        "run_status": "passed",
    }
    if smoke_subset:
        result["smoke_subset_version"] = ANSWER_BENCHMARK_SMOKE_SUBSET_VERSION

    result["artifact_metadata"] = {
        key: result[key]
        for key in (
            "schema_version",
            "benchmark_kind",
            "benchmark_mode",
            "dataset_version",
            "chunking_strategy",
            "retrieval_strategy",
            "effective_strategy_config",
            "retrieval_reference",
            "context_expansion_modes",
            "provider_name",
            "model_name",
            "run_timestamp",
            "git_commit",
            "prompt_version",
            "worktree_dirty",
            "selected_case_count",
            "selected_case_ids",
        )
    }
    if smoke_subset:
        result["artifact_metadata"]["smoke_subset_version"] = ANSWER_BENCHMARK_SMOKE_SUBSET_VERSION

    return result


def _select_cases(dataset: AskBenchmarkDataset, mode: str) -> list[AskBenchmarkCase]:
    if mode == "full":
        return list(dataset.cases)

    smoke_case_ids = load_answer_benchmark_smoke_case_ids()
    cases_by_id = {case.case_id: case for case in dataset.cases}
    selected_cases = [cases_by_id[case_id] for case_id in smoke_case_ids if case_id in cases_by_id]
    if len(selected_cases) != len(smoke_case_ids):
        missing_case_ids = [case_id for case_id in smoke_case_ids if case_id not in cases_by_id]
        raise RuntimeError(
            "answer benchmark smoke subset contains case ids missing from the dataset: "
            f"{missing_case_ids}"
        )
    return selected_cases


def _apply_case_limit(
    selected_cases: list[AskBenchmarkCase],
    case_limit: int | None,
) -> list[AskBenchmarkCase]:
    if case_limit is None:
        return selected_cases
    if not isinstance(case_limit, int) or case_limit <= 0:
        raise ValueError("answer benchmark case_limit must be a positive integer.")
    return selected_cases[:case_limit]


def _validate_answer_benchmark_inputs(
    *,
    mode: str,
    judge_enabled: bool,
    judge_provider_config: JudgeProviderConfig | None,
) -> None:
    if mode not in ANSWER_BENCHMARK_MODES:
        raise ValueError(f"unsupported answer benchmark mode: {mode!r}")
    if judge_enabled and judge_provider_config is None:
        raise ValueError("judge_provider_config is required when judge_enabled=True")


def build_answer_chunking_strategy_comparison_result(
    *,
    dataset_version: int,
    strategy_results: dict[ChunkingStrategy | str, dict[str, Any]],
) -> dict[str, Any]:
    normalized_results = {
        _normalize_strategy_key(strategy): result
        for strategy, result in strategy_results.items()
    }
    missing_strategies = [
        strategy.value
        for strategy in TASK_073_COMPARISON_STRATEGIES
        if strategy not in normalized_results
    ]
    if missing_strategies:
        raise ValueError(f"Missing comparison result for strategies: {', '.join(missing_strategies)}")

    baseline_result = normalized_results[ChunkingStrategy.V1_HEADING]
    candidate_result = normalized_results[ChunkingStrategy.V2_SECTION_CHUNK]
    selected_case_ids = _extract_selected_case_ids(baseline_result)
    candidate_case_ids = _extract_selected_case_ids(candidate_result)
    if selected_case_ids != candidate_case_ids:
        raise ValueError("Answer chunking strategy comparison requires the same selected case IDs for v1 and v2.")

    run_status = (
        "passed"
        if all(result.get("run_status") == "passed" for result in normalized_results.values())
        else "failed"
    )
    return {
        "schema_version": ANSWER_BENCHMARK_SCHEMA_VERSION,
        "benchmark_kind": ANSWER_BENCHMARK_KIND,
        "comparison_kind": TASK_073_COMPARISON_KIND,
        "run_status": run_status,
        "dataset_version": dataset_version,
        "selected_case_count": len(selected_case_ids),
        "selected_case_ids": selected_case_ids,
        "chunking_strategies": [
            strategy.value for strategy in TASK_073_COMPARISON_STRATEGIES
        ],
        "effective_strategy_config": {
            strategy.value: normalized_results[strategy].get("effective_strategy_config", {})
            for strategy in TASK_073_COMPARISON_STRATEGIES
        },
        "strategy_results": {
            strategy.value: normalized_results[strategy]
            for strategy in TASK_073_COMPARISON_STRATEGIES
        },
        "aggregate_deltas": _compute_answer_strategy_deltas(
            baseline_result=baseline_result,
            candidate_result=candidate_result,
        ),
    }


def _normalize_strategy_key(strategy: ChunkingStrategy | str) -> ChunkingStrategy:
    if isinstance(strategy, ChunkingStrategy):
        return strategy
    return ChunkingStrategy(strategy)


def _extract_selected_case_ids(result: dict[str, Any]) -> list[str]:
    selected_case_ids = result.get("selected_case_ids")
    if not isinstance(selected_case_ids, list):
        raise ValueError("answer benchmark result must contain selected_case_ids list")
    return [str(case_id) for case_id in selected_case_ids]


def _compute_answer_strategy_deltas(
    *,
    baseline_result: dict[str, Any],
    candidate_result: dict[str, Any],
) -> dict[str, dict[str, float]]:
    baseline_aggregates = baseline_result.get("variant_aggregates", {})
    candidate_aggregates = candidate_result.get("variant_aggregates", {})
    if not isinstance(baseline_aggregates, dict) or not isinstance(candidate_aggregates, dict):
        return {}

    deltas: dict[str, dict[str, float]] = {}
    for variant in ANSWER_BENCHMARK_VARIANTS:
        baseline_payload = baseline_aggregates.get(variant.variant_id, {})
        candidate_payload = candidate_aggregates.get(variant.variant_id, {})
        if not isinstance(baseline_payload, dict) or not isinstance(candidate_payload, dict):
            continue
        variant_deltas: dict[str, float] = {}
        for metric_key in _ANSWER_STRATEGY_DELTA_METRICS:
            baseline_value = baseline_payload.get(metric_key)
            candidate_value = candidate_payload.get(metric_key)
            if isinstance(baseline_value, (int, float)) and isinstance(candidate_value, (int, float)):
                variant_deltas[metric_key] = round(float(candidate_value) - float(baseline_value), 4)
        deltas[variant.variant_id] = variant_deltas
    return deltas


def _strategy_config(
    *,
    chunking_strategy: ChunkingStrategy,
    mode: str,
    selected_variants: tuple[AskAnswerBenchmarkVariant, ...],
    case_limit: int | None,
) -> dict[str, object]:
    return {
        "chunking_strategy": chunking_strategy.value,
        "retrieval_strategy": ANSWER_BENCHMARK_RETRIEVAL_STRATEGY,
        "benchmark_mode": mode,
        "variant_ids": [variant.variant_id for variant in selected_variants],
        "case_limit": case_limit,
    }


def _build_retrieval_reference(
    *,
    settings: Settings,
    git_commit: str,
    retrieval_artifact_path: Path | None,
) -> dict[str, str | None]:
    return {
        "retrieval_artifact_path": (
            str(retrieval_artifact_path) if retrieval_artifact_path is not None else None
        ),
        "git_commit": git_commit,
        "index_db_path": str(settings.index_db_path),
    }


def _extract_assembly_metadata(execution: Any) -> dict[str, Any]:
    state = getattr(execution, "state", None)
    if not isinstance(state, dict):
        return {}
    bundle = state.get("ask_bundle")
    if not isinstance(bundle, dict):
        return {}
    assembly_metadata = bundle.get("assembly_metadata")
    if not isinstance(assembly_metadata, dict):
        return {}
    return assembly_metadata


def _extract_prompt_visible_citation_payloads(execution: Any) -> dict[str, dict[str, Any]]:
    state = getattr(execution, "state", None)
    if not isinstance(state, dict):
        return {}
    bundle = state.get("ask_bundle")
    if not isinstance(bundle, dict):
        return {}
    evidence_items = bundle.get("evidence_items")
    if not isinstance(evidence_items, list):
        return {}

    visible_by_chunk_id: dict[str, dict[str, Any]] = {}
    for item in evidence_items:
        if not isinstance(item, dict) or item.get("source_kind") != "retrieval":
            continue
        chunk_id = item.get("chunk_id")
        prompt_visible_text = item.get("text")
        if not isinstance(chunk_id, str) or not isinstance(prompt_visible_text, str):
            continue
        visible_by_chunk_id[chunk_id] = {
            "prompt_visible_text": prompt_visible_text,
        }
        for key in ("expansion_mode", "selected_section_id", "selected_chunk_id"):
            value = item.get(key)
            if value is not None:
                visible_by_chunk_id[chunk_id][key] = value
    return visible_by_chunk_id


def _build_citation_payloads(
    citations: list[Any],
    prompt_visible_citation_payloads: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    payloads: list[dict[str, Any]] = []
    for citation in citations:
        if hasattr(citation, "model_dump"):
            payload = citation.model_dump(mode="json", exclude_none=True)
        elif isinstance(citation, dict):
            payload = dict(citation)
        else:
            payload = {}
        chunk_id = payload.get("chunk_id")
        if isinstance(chunk_id, str) and chunk_id in prompt_visible_citation_payloads:
            payload.update(prompt_visible_citation_payloads[chunk_id])
        payloads.append(payload)
    return payloads


def _zero_context_expansion_modes() -> dict[str, int]:
    return {"section": 0, "chunk": 0, "filtered": 0}


def _count_context_expansion_modes(assembly_metadata: dict[str, Any]) -> dict[str, int]:
    counts = _zero_context_expansion_modes()
    expansion_trace = assembly_metadata.get("expansion_trace")
    if not isinstance(expansion_trace, list):
        return counts
    for trace_item in expansion_trace:
        if not isinstance(trace_item, dict):
            continue
        expansion_mode = trace_item.get("expansion_mode")
        if isinstance(expansion_mode, str) and expansion_mode in counts:
            counts[str(expansion_mode)] += 1
    return counts


def _merge_context_expansion_modes(
    target: dict[str, int],
    source: dict[str, int],
) -> None:
    for mode in target:
        target[mode] += source.get(mode, 0)


def _get_citation_value(citation: Any, key: str, default: object = None) -> object:
    if isinstance(citation, dict):
        return citation.get(key, default)
    return getattr(citation, key, default)


def _build_judge_citations(citations: list[Any]) -> list[JudgeCitation]:
    return [
        JudgeCitation(
            citation_id=str(_get_citation_value(citation, "chunk_id") or index),
            source_path=str(_get_citation_value(citation, "path", "") or ""),
            snippet=str(
                _get_citation_value(citation, "prompt_visible_text")
                or _get_citation_value(citation, "snippet", "")
                or ""
            ),
        )
        for index, citation in enumerate(citations, start=1)
    ]


def _get_git_commit() -> str:
    try:
        completed_process = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=ROOT_DIR,
            check=True,
            capture_output=True,
            text=True,
        )
    except Exception:
        return "unknown"
    commit = completed_process.stdout.strip()
    return commit or "unknown"


def _is_worktree_dirty() -> bool:
    try:
        completed_process = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=ROOT_DIR,
            check=True,
            capture_output=True,
            text=True,
        )
    except Exception:
        return True
    return bool(completed_process.stdout.strip())


def _rounded_ratio(numerator: float, denominator: int) -> float:
    if denominator == 0:
        return 0.0
    return round(numerator / denominator, 4)
