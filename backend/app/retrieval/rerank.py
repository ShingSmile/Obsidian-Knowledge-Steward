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
    """Output of a rerank operation: reranked candidates, overall status, and diagnostics."""

    candidates: list[RetrievedChunkCandidate]
    status: RerankStatus
    truncation_count: int = 0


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


def _truncate_documents(docs: list[str], *, max_length: int) -> tuple[list[str], int]:
    """Char-level truncation as a fail-safe before sending to the cross-encoder.

    BGE-reranker-v2-m3 silently truncates beyond ``max_length`` tokens
    (FlagReranker default 512). Char threshold = ``max_length * 4`` gives
    ~30% margin for both Chinese (~char/1.5 token) and English (~char/4 token)
    text. Returns the (possibly-truncated) docs and the count of docs hit.
    """
    threshold = max_length * 4
    truncated: list[str] = []
    count = 0
    for d in docs:
        if len(d) > threshold:
            truncated.append(d[:threshold])
            count += 1
        else:
            truncated.append(d)
    if count > 0:
        import logging

        logging.getLogger(__name__).warning(
            "truncated %d of %d rerank documents (max_length=%d, threshold=%d chars)",
            count, len(docs), max_length, threshold,
        )
    return truncated, count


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
        return RerankResult(candidates=list(candidates), status="disabled", truncation_count=0)

    # --- empty fast-path ----------------------------------------------------
    if not candidates:
        return RerankResult(candidates=[], status="ok", truncation_count=0)

    # --- determine window ----------------------------------------------------
    top_k = min(config.top_k, len(candidates))
    to_rerank = candidates[:top_k]

    # --- build documents, truncate, then call provider -----------------------
    documents = _build_rerank_documents(to_rerank)
    documents, truncation_count = _truncate_documents(documents, max_length=config.max_length)
    try:
        scores = provider.score(query, documents)
    except Exception:
        return RerankResult(candidates=list(candidates), status="failed", truncation_count=truncation_count)

    if len(scores) != len(to_rerank):
        return RerankResult(candidates=list(candidates), status="failed", truncation_count=truncation_count)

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
    return RerankResult(candidates=result, status="ok", truncation_count=truncation_count)


# ---------------------------------------------------------------------------
# HuggingFace cross-encoder provider
# ---------------------------------------------------------------------------


class HuggingFaceRerankProvider(RerankProvider):
    """Cross-encoder reranker backed by ``FlagEmbedding.FlagReranker``.

    The underlying model is loaded *once* per process (lazy on first
    ``score()`` call) and cached at the class level.
    """

    _model: object | None = None  # class-level cache

    def __init__(
        self,
        model_name: str = "BAAI/bge-reranker-v2-m3",
        *,
        use_fp16: bool = False,
    ) -> None:
        self._model_name = model_name
        self._use_fp16 = use_fp16

    @property
    def model_name(self) -> str:
        """Public read-only accessor for the configured model identifier."""
        return self._model_name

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

            HuggingFaceRerankProvider._model = FlagReranker(
                self._model_name, use_fp16=self._use_fp16
            )
        return HuggingFaceRerankProvider._model

    def score(self, query: str, documents: list[str]) -> list[float]:
        model = self._load_model()  # lazy load
        pairs = [[query, doc] for doc in documents]
        scores = model.compute_score(pairs, normalize=True)
        if isinstance(scores, float):
            scores = [scores]
        return list(scores)
