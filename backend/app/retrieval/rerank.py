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
