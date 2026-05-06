from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Literal

from typing import TYPE_CHECKING

from app.contracts.workflow import RetrievedChunkCandidate

if TYPE_CHECKING:
    from app.config import RerankConfig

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
        return list(self._scores)


# ---------------------------------------------------------------------------
# Pure functions
# ---------------------------------------------------------------------------


def _build_rerank_documents(candidates: list[RetrievedChunkCandidate]) -> list[str]:
    """Build document strings for the reranker, prepending heading context.

    v2 section-aware chunks lose heading context when only the body text is
    sent to a cross-encoder, causing semantic drift on heading-keyed queries.
    Prefer the most specific heading available (``local_heading_path`` over
    ``heading_path``) and fall back to text-only when neither is set.
    """
    docs: list[str] = []
    for c in candidates:
        heading = c.local_heading_path or c.heading_path
        if heading:
            docs.append(f"{heading}\n\n{c.text}")
        else:
            docs.append(c.text)
    return docs


def rerank_candidates(
    query: str,
    candidates: list[RetrievedChunkCandidate],
    *,
    config: RerankConfig,
    provider: RerankProvider,
) -> RerankResult:
    """Rerank the first *top_k* candidates using *provider*, then combine
    with the non-reranked tail.

    Returns a ``RerankResult`` with the final candidate ordering and an
    overall ``status`` (ok / failed / disabled).

    .. note::
        This function **mutates** the input ``RetrievedChunkCandidate``
        objects in-place (sets ``pre_rerank_score``, ``rerank_score``,
        and ``score`` on the reranked window).  The *list* of candidates
        is not modified — only the items within it.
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
        documents = _build_rerank_documents(to_rerank)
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


# ---------------------------------------------------------------------------
# HuggingFace cross-encoder provider
# ---------------------------------------------------------------------------


class HuggingFaceRerankProvider(RerankProvider):
    """Cross-encoder reranker backed by ``FlagEmbedding.FlagReranker``.

    The underlying model is loaded *once* per process (lazy on first
    ``score()`` call) and cached at the class level.
    """

    _model: object | None = None  # class-level cache

    def __init__(self, model_name: str = "BAAI/bge-reranker-v2-m3") -> None:
        self._model_name = model_name

    def probe(self) -> bool:
        """Check whether ``FlagEmbedding`` is importable.

        Does NOT load the actual model — that happens on the first
        ``score()`` call.
        """
        try:
            import FlagEmbedding  # noqa: F401

            return True
        except ImportError:
            return False

    def _load_model(self) -> object:
        if HuggingFaceRerankProvider._model is None:
            from FlagEmbedding import FlagReranker

            HuggingFaceRerankProvider._model = FlagReranker(self._model_name)
        return HuggingFaceRerankProvider._model

    def score(self, query: str, documents: list[str]) -> list[float]:
        model = self._load_model()  # lazy load
        pairs = [[query, doc] for doc in documents]
        scores = model.compute_score(pairs, normalize=True)
        if isinstance(scores, float):
            scores = [scores]
        return list(scores)
