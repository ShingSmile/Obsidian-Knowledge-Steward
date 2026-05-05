from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Literal

from app.contracts.workflow import RetrievedChunkCandidate

# ---------------------------------------------------------------------------
# Type aliases & data structures
# ---------------------------------------------------------------------------

RerankStatus = Literal["ok", "failed", "disabled"]


@dataclass
class RerankRequestItem:
    """Input to a rerank operation: query and candidate document texts."""

    query: str
    documents: list[str]


@dataclass
class RerankResult:
    """Output of a rerank operation: reranked candidates and overall status."""

    candidates: list[RetrievedChunkCandidate]
    status: RerankStatus


# ---------------------------------------------------------------------------
# Abstract provider interface
# ---------------------------------------------------------------------------


class RerankProvider(ABC):
    """Abstract interface for reranker backends."""

    @abstractmethod
    def probe(self) -> bool:
        """Return True if the provider is available and ready for use."""
        ...

    @abstractmethod
    def score(self, query: str, documents: list[str]) -> list[float]:
        """Score each document against the query.

        Returns a list of floats (higher = more relevant), one per document,
        in the same order as *documents*.
        """
        ...


# ---------------------------------------------------------------------------
# Mock provider (testing)
# ---------------------------------------------------------------------------


class MockRerankProvider(RerankProvider):
    """In-memory mock for tests.  Scores / exceptions / probe are injectable."""

    def __init__(
        self,
        scores: list[float] | None = None,
        exception: Exception | None = None,
        probe_result: bool = True,
    ) -> None:
        self._scores = scores if scores is not None else [0.5]
        self._exception = exception
        self._probe_result = probe_result

    def probe(self) -> bool:
        return self._probe_result

    def score(self, query: str, documents: list[str]) -> list[float]:
        if self._exception is not None:
            raise self._exception
        return self._scores


# ---------------------------------------------------------------------------
# Pure function
# ---------------------------------------------------------------------------


def rerank_candidates(
    query: str,
    candidates: list[RetrievedChunkCandidate],
    *,
    config,
    provider: RerankProvider,
) -> RerankResult:
    """Rerank the first *top_k* candidates using *provider*, then combine
    with the non-reranked tail.

    Returns a ``RerankResult`` with the final candidate ordering and an
    overall ``status`` (ok / failed / disabled).
    """
    # --- disabled fast-path --------------------------------------------------
    if not config.enabled:
        return RerankResult(candidates=list(candidates), status="disabled")

    # --- empty / zero-k fast-paths -------------------------------------------
    if not candidates:
        return RerankResult(candidates=[], status="ok")

    if config.top_k == 0:
        return RerankResult(candidates=list(candidates), status="ok")

    # --- determine window ----------------------------------------------------
    top_k = min(config.top_k, len(candidates))
    to_rerank = candidates[:top_k]

    # --- save pre-rerank score, then call provider ---------------------------
    try:
        documents = [c.text for c in to_rerank]
        scores = provider.score(query, documents)
    except Exception:
        return RerankResult(candidates=list(candidates), status="failed")

    if len(scores) != len(to_rerank):
        return RerankResult(candidates=list(candidates), status="failed")

    # --- apply scores --------------------------------------------------------
    for c, s in zip(to_rerank, scores):
        c.pre_rerank_score = c.score
        c.rerank_score = s
        c.score = s

    # --- sort reranked window by score descending ----------------------------
    reranked = list(to_rerank)
    reranked.sort(key=lambda c: c.rerank_score, reverse=True)  # type: ignore[arg-type]

    # --- combine with tail ---------------------------------------------------
    result = reranked + candidates[len(to_rerank):]
    return RerankResult(candidates=result, status="ok")
