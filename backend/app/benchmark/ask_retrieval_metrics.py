from __future__ import annotations

from math import log2
from typing import Callable

from app.benchmark.ask_dataset import AskBenchmarkLocator
from app.contracts.workflow import RetrievedChunkCandidate


def _normalize_line_endings(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _normalized_excerpt_anchor(locator: AskBenchmarkLocator) -> str:
    return _normalize_line_endings(locator.excerpt_anchor).strip()


def _normalized_candidate_text(candidate: RetrievedChunkCandidate) -> str:
    return _normalize_line_endings(candidate.text)


def candidate_matches_evidence(
    candidate: RetrievedChunkCandidate,
    locator: AskBenchmarkLocator,
) -> bool:
    return (
        candidate.path == locator.note_path
        and _normalized_excerpt_anchor(locator) in _normalized_candidate_text(candidate)
    )


def candidate_matches_locator(
    candidate: RetrievedChunkCandidate,
    locator: AskBenchmarkLocator,
) -> bool:
    effective_heading_path = candidate.local_heading_path or candidate.heading_path
    return (
        candidate.path == locator.note_path
        and effective_heading_path == locator.heading_path
        and _normalized_excerpt_anchor(locator) in _normalized_candidate_text(candidate)
    )


def first_matching_rank(
    candidates: list[RetrievedChunkCandidate],
    locator: AskBenchmarkLocator,
) -> int | None:
    for rank, candidate in enumerate(candidates, start=1):
        if candidate_matches_locator(candidate, locator):
            return rank
    return None


def _evidence_key(locator: AskBenchmarkLocator) -> tuple[str, str]:
    return (
        locator.note_path,
        _normalized_excerpt_anchor(locator),
    )


def _locator_key(locator: AskBenchmarkLocator) -> tuple[str, str | None, str]:
    return (
        locator.note_path,
        locator.heading_path,
        _normalized_excerpt_anchor(locator),
    )


def _matching_ranks(
    *,
    expected_locators: list[AskBenchmarkLocator],
    candidates: list[RetrievedChunkCandidate],
    key_for_locator: Callable[[AskBenchmarkLocator], tuple[object, ...]],
    candidate_matches: Callable[[RetrievedChunkCandidate, AskBenchmarkLocator], bool],
) -> tuple[list[int], int]:
    unique_expected_keys = list(dict.fromkeys(key_for_locator(locator) for locator in expected_locators))
    matched_keys: set[tuple[object, ...]] = set()
    matched_ranks: list[int] = []

    for rank, candidate in enumerate(candidates[:10], start=1):
        matched_this_candidate = False
        for locator in expected_locators:
            locator_key = key_for_locator(locator)
            if locator_key in matched_keys:
                continue
            if candidate_matches(candidate, locator):
                matched_keys.add(locator_key)
                matched_ranks.append(rank)
                matched_this_candidate = True
                break
        if matched_this_candidate:
            continue

    return matched_ranks, len(unique_expected_keys)


def _ndcg_at_10(matched_ranks: list[int], expected_count: int) -> float:
    dcg = sum(1.0 / log2(rank + 1) for rank in matched_ranks)
    idcg = sum(1.0 / log2(rank + 1) for rank in range(1, min(expected_count, 10) + 1))
    return dcg / idcg if idcg > 0 else 0.0


def compute_case_mode_metrics(
    expected_locators: list[AskBenchmarkLocator],
    candidates: list[RetrievedChunkCandidate],
) -> dict[str, object]:
    matched_evidence_ranks, evidence_expected_count = _matching_ranks(
        expected_locators=expected_locators,
        candidates=candidates,
        key_for_locator=_evidence_key,
        candidate_matches=candidate_matches_evidence,
    )
    matched_locator_ranks, locator_expected_count = _matching_ranks(
        expected_locators=expected_locators,
        candidates=candidates,
        key_for_locator=_locator_key,
        candidate_matches=candidate_matches_locator,
    )

    return {
        "matched_evidence_ranks": matched_evidence_ranks,
        "matched_locator_ranks": matched_locator_ranks,
        "hit_at_5": 1 if any(rank <= 5 for rank in matched_evidence_ranks) else 0,
        "hit_at_10": 1 if any(rank <= 10 for rank in matched_evidence_ranks) else 0,
        "ndcg_at_10": _ndcg_at_10(matched_evidence_ranks, evidence_expected_count),
        "locator_exact_hit_at_5": 1 if any(rank <= 5 for rank in matched_locator_ranks) else 0,
        "locator_exact_hit_at_10": 1 if any(rank <= 10 for rank in matched_locator_ranks) else 0,
        "locator_exact_ndcg_at_10": _ndcg_at_10(matched_locator_ranks, locator_expected_count),
    }


def compute_mode_summary(case_metrics: list[dict[str, object]]) -> dict[str, float]:
    if not case_metrics:
        return {
            "Recall@5": 0.0,
            "Recall@10": 0.0,
            "NDCG@10": 0.0,
            "LocatorExact@5": 0.0,
            "LocatorExact@10": 0.0,
            "LocatorNDCG@10": 0.0,
        }

    case_count = float(len(case_metrics))
    return {
        "Recall@5": sum(float(case["hit_at_5"]) for case in case_metrics) / case_count,
        "Recall@10": sum(float(case["hit_at_10"]) for case in case_metrics) / case_count,
        "NDCG@10": sum(float(case["ndcg_at_10"]) for case in case_metrics) / case_count,
        "LocatorExact@5": sum(float(case["locator_exact_hit_at_5"]) for case in case_metrics) / case_count,
        "LocatorExact@10": sum(float(case["locator_exact_hit_at_10"]) for case in case_metrics) / case_count,
        "LocatorNDCG@10": sum(float(case["locator_exact_ndcg_at_10"]) for case in case_metrics) / case_count,
    }
