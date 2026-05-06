# TASK-075 Follow-up Fixes Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Close TASK-075 review findings — fix v2 reranker regression by adding heading context + char-level truncation, harden HF provider testing, sync ollama Literal in spec/plan, clean dead code, and validate via real-machine v2 A/B benchmark.

**Architecture:** Pure-function additions to existing `backend/app/retrieval/rerank.py` (`_build_rerank_documents`, `_truncate_documents`); two new `RerankConfig` fields (`max_length`, `use_fp16`); one new contract field (`rerank_truncation_count`); argparse mutex group hoist; spec/plan delta. Backward-compatible — old artifacts deserialize unchanged; default `KS_RETRIEVAL_RERANK_ENABLED=false` preserved.

**Tech Stack:** Python 3.11 / pydantic v2 / FlagEmbedding (HF cross-encoder) / unittest discover / argparse / Obsidian Knowledge Steward repo

---

## Spec Reference

[docs/superpowers/specs/2026-05-06-task-075-followup-fixes-design.md](../specs/2026-05-06-task-075-followup-fixes-design.md)

## Worktree & Branch

- Worktree: `.worktrees/task-075-bge-rerank/`
- Branch: `feature/task-075-bge-rerank` (continue same branch; current HEAD `5b005a1`)
- All commands below run from worktree root: `cd .worktrees/task-075-bge-rerank/`
- Python: `../../.conda/knowledge-steward/bin/python` (relative from `backend/`)

## File Structure

| File | Change | Responsibility |
|---|---|---|
| `backend/app/retrieval/rerank.py` | modify | Add `_build_rerank_documents`, `_truncate_documents`, `model_name` property, `use_fp16` ctor arg; remove `top_k=0` dead branch |
| `backend/app/config.py` | modify | Add `max_length`, `use_fp16` to `RerankConfig`; remove `fail_soft`; wire env vars |
| `backend/app/contracts/workflow.py` | modify | Add `rerank_truncation_count: Optional[int] = None` to `RetrievalSearchResponse` |
| `backend/app/benchmark/ask_retrieval_preflight.py` | modify | Change `provider._model_name` → `provider.model_name` (3 sites) |
| `eval/benchmark/run_retrieval_benchmark.py` | modify | Refactor argparse: 3-way mutex group `{--rerank, --compare-rerank, --compare-strategies}` |
| `eval/benchmark/ask_benchmark_spec.md` | modify | Document `score` semantic shift baseline → +rerank; document `rerank_truncation_count` |
| `backend/tests/test_retrieval_rerank.py` | modify | Add OFFLINE guard at top; ~12 new tests; remove `fail_soft` assertion |
| `backend/tests/test_ask_retrieval_cli.py` | modify | Add ~2 SystemExit tests |
| `backend/tests/test_ask_retrieval_preflight.py` | modify | Update `_model_name` → `model_name` references |
| `docs/superpowers/specs/2026-05-02-task-075-bge-rerank-design.md` | modify | §4.4 §5.1 §9: drop ollama from Literal |
| `docs/superpowers/plans/2026-05-02-task-075-bge-rerank.md` | modify | TDD-06: status = "已删除（无 stub）" |

---

## Task 1 (F01): Heading-aware document construction

**Files:**
- Modify: `backend/app/retrieval/rerank.py:88-148` (add `_build_rerank_documents` after `MockRerankProvider`, replace `[c.text for c in to_rerank]` at line 128)
- Test: `backend/tests/test_retrieval_rerank.py`

- [ ] **Step 1.1: Write failing tests for `_build_rerank_documents`**

Add to `backend/tests/test_retrieval_rerank.py` (find a sensible class location near other pure-function tests; if none, create a new `class BuildRerankDocumentsTests(unittest.TestCase):`):

```python
from app.retrieval.rerank import _build_rerank_documents
from app.contracts.workflow import RetrievedChunkCandidate


def _make_candidate(text: str, heading_path: str | None = None, local_heading_path: str | None = None) -> RetrievedChunkCandidate:
    return RetrievedChunkCandidate(
        chunk_id="c1",
        note_id="n1",
        path="x.md",
        title="t",
        heading_path=heading_path,
        local_heading_path=local_heading_path,
        note_type="generic_note",
        template_family="generic",
        source_mtime_ns=0,
        start_line=1,
        end_line=2,
        score=0.5,
        snippet="",
        text=text,
    )


class BuildRerankDocumentsTests(unittest.TestCase):
    def test_appends_heading_path_when_present(self):
        cand = _make_candidate(text="body", heading_path="A > B")
        self.assertEqual(_build_rerank_documents([cand]), ["A > B\n\nbody"])

    def test_local_heading_path_takes_priority_over_heading_path(self):
        cand = _make_candidate(text="body", heading_path="A > B", local_heading_path="A > B > C")
        self.assertEqual(_build_rerank_documents([cand]), ["A > B > C\n\nbody"])

    def test_falls_back_to_text_when_no_heading(self):
        cand = _make_candidate(text="body", heading_path=None, local_heading_path=None)
        self.assertEqual(_build_rerank_documents([cand]), ["body"])

    def test_empty_string_heading_treated_as_missing(self):
        cand = _make_candidate(text="body", heading_path="", local_heading_path="")
        self.assertEqual(_build_rerank_documents([cand]), ["body"])

    def test_handles_multiple_candidates_in_order(self):
        c1 = _make_candidate(text="b1", heading_path="H1")
        c2 = _make_candidate(text="b2", heading_path=None)
        c3 = _make_candidate(text="b3", local_heading_path="H3")
        self.assertEqual(_build_rerank_documents([c1, c2, c3]), ["H1\n\nb1", "b2", "H3\n\nb3"])

    def test_empty_candidates_returns_empty_list(self):
        self.assertEqual(_build_rerank_documents([]), [])
```

- [ ] **Step 1.2: Run tests to verify they fail**

```bash
cd backend && ../../.conda/knowledge-steward/bin/python -m unittest tests.test_retrieval_rerank.BuildRerankDocumentsTests -v
```

Expected: 6 failures with `ImportError: cannot import name '_build_rerank_documents' from 'app.retrieval.rerank'`

- [ ] **Step 1.3: Implement `_build_rerank_documents`**

Add to `backend/app/retrieval/rerank.py` immediately before `def rerank_candidates(...)` (line 92):

```python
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
```

- [ ] **Step 1.4: Wire `_build_rerank_documents` into `rerank_candidates`**

In `backend/app/retrieval/rerank.py` line 128, replace:

```python
        documents = [c.text for c in to_rerank]
```

with:

```python
        documents = _build_rerank_documents(to_rerank)
```

- [ ] **Step 1.5: Run targeted + adjacent tests**

```bash
cd backend && ../../.conda/knowledge-steward/bin/python -m unittest tests.test_retrieval_rerank -v 2>&1 | tail -20
```

Expected: all rerank tests pass (existing + 6 new). No regressions.

- [ ] **Step 1.6: Commit**

```bash
git add backend/app/retrieval/rerank.py backend/tests/test_retrieval_rerank.py
git commit -m "$(cat <<'EOF'
feat(rerank): prepend heading context to reranker documents (TASK-075-F01)

v2 section-aware chunks lose heading context when only chunk body is sent
to BGE cross-encoder, causing semantic drift. Prefer local_heading_path
over heading_path, fall back to body-only when neither is set. Pure
function _build_rerank_documents extracted for unit-testability.

Closes blocker 1 from TASK-075 code review.
EOF
)"
```

---

## Task 2 (F02): max_length truncation + truncation count

**Files:**
- Modify: `backend/app/config.py:15-31` (add fields to `RerankConfig`, wire env)
- Modify: `backend/app/contracts/workflow.py:319-330` (add field to `RetrievalSearchResponse`)
- Modify: `backend/app/retrieval/rerank.py` (add `_truncate_documents`, propagate count)
- Test: `backend/tests/test_retrieval_rerank.py`

- [ ] **Step 2.1: Write failing tests**

Add to `backend/tests/test_retrieval_rerank.py`:

```python
from app.retrieval.rerank import _truncate_documents


class TruncateDocumentsTests(unittest.TestCase):
    def test_no_truncation_when_under_threshold(self):
        docs = ["short", "also short"]
        result, count = _truncate_documents(docs, max_length=1024)
        self.assertEqual(result, docs)
        self.assertEqual(count, 0)

    def test_truncates_when_over_threshold(self):
        long = "x" * 5000  # max_length=1024 → threshold = 4096 chars
        result, count = _truncate_documents([long], max_length=1024)
        self.assertEqual(len(result[0]), 4096)
        self.assertEqual(count, 1)

    def test_counts_each_truncated_doc(self):
        docs = ["x" * 5000, "short", "y" * 9000]
        result, count = _truncate_documents(docs, max_length=1024)
        self.assertEqual(len(result[0]), 4096)
        self.assertEqual(result[1], "short")
        self.assertEqual(len(result[2]), 4096)
        self.assertEqual(count, 2)

    def test_max_length_scales_threshold(self):
        long = "x" * 3000
        result_512, count_512 = _truncate_documents([long], max_length=512)
        result_1024, count_1024 = _truncate_documents([long], max_length=1024)
        self.assertEqual(len(result_512[0]), 2048)
        self.assertEqual(count_512, 1)
        self.assertEqual(result_1024[0], long)
        self.assertEqual(count_1024, 0)
```

Add to existing `RerankConfigTests` (or create one if absent — find the class that already tests `RerankConfig.enabled`):

```python
    def test_max_length_default_is_1024(self):
        config = RerankConfig()
        self.assertEqual(config.max_length, 1024)

    def test_max_length_must_be_positive(self):
        from pydantic import ValidationError
        with self.assertRaises(ValidationError):
            RerankConfig(max_length=0)
        with self.assertRaises(ValidationError):
            RerankConfig(max_length=-1)
```

Add a test that `rerank_candidates` populates truncation_count via `RerankResult` (extend `RerankResult` to carry it — see step 2.4):

```python
class RerankCandidatesTruncationTests(unittest.TestCase):
    def test_rerank_result_carries_truncation_count(self):
        long_text = "x" * 5000
        cand = _make_candidate(text=long_text, heading_path=None)
        provider = MockRerankProvider(scores=[0.9])
        config = RerankConfig(enabled=True, max_length=1024)
        result = rerank_candidates("q", [cand], config=config, provider=provider)
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.truncation_count, 1)
```

- [ ] **Step 2.2: Run tests to verify they fail**

```bash
cd backend && ../../.conda/knowledge-steward/bin/python -m unittest tests.test_retrieval_rerank.TruncateDocumentsTests tests.test_retrieval_rerank.RerankCandidatesTruncationTests -v
```

Expected: all fail with `ImportError` for `_truncate_documents` and `AttributeError: 'RerankResult' object has no attribute 'truncation_count'`.

- [ ] **Step 2.3: Add `max_length` to `RerankConfig` + env wire**

In `backend/app/config.py:15-21` modify `RerankConfig`:

```python
class RerankConfig(BaseModel):
    enabled: bool = False
    provider: Literal["huggingface"] = "huggingface"
    model: str = "BAAI/bge-reranker-v2-m3"
    top_k: int = Field(default=50, gt=0)
    request_timeout_seconds: float = Field(default=8.0, gt=0.0)
    max_length: int = Field(default=1024, gt=0)
    use_fp16: bool = False
```

(Note: `fail_soft` is removed here — Task 4 covers it. If implementing strictly TDD per task, leave `fail_soft` for now and remove in Task 4.)

In `backend/app/config.py:24-31` modify `_build_rerank_config`:

```python
def _build_rerank_config() -> RerankConfig:
    return RerankConfig(
        enabled=os.getenv("KS_RETRIEVAL_RERANK_ENABLED", "false").lower() == "true",
        provider=os.getenv("KS_RERANK_PROVIDER", "huggingface"),
        model=os.getenv("KS_RERANK_MODEL", "BAAI/bge-reranker-v2-m3"),
        top_k=int(os.getenv("KS_RETRIEVAL_RERANK_TOP_K", "50")),
        request_timeout_seconds=float(os.getenv("KS_RERANK_TIMEOUT_SECONDS", "8.0")),
        max_length=int(os.getenv("KS_RERANK_MAX_LENGTH", "1024")),
        use_fp16=os.getenv("KS_RERANK_USE_FP16", "false").lower() == "true",
    )
```

- [ ] **Step 2.4: Implement `_truncate_documents` + extend `RerankResult` + wire into `rerank_candidates`**

In `backend/app/retrieval/rerank.py`:

(a) Modify `RerankResult` dataclass (line 29-34):

```python
@dataclass
class RerankResult:
    """Output of a rerank operation: reranked candidates and overall status."""

    candidates: list[RetrievedChunkCandidate]
    status: RerankStatus
    truncation_count: int = 0
```

(b) Add `_truncate_documents` immediately after `_build_rerank_documents`:

```python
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
```

(c) Modify `rerank_candidates` body — find the try block at line 127 and replace with:

```python
    try:
        documents = _build_rerank_documents(to_rerank)
        documents, truncation_count = _truncate_documents(documents, max_length=config.max_length)
        scores = provider.score(query, documents)
    except Exception:
        return RerankResult(candidates=list(candidates), status="failed", truncation_count=0)
```

And update the `len(scores) != len(to_rerank)` branch (line 133) to also include `truncation_count=truncation_count`:

```python
    if len(scores) != len(to_rerank):
        return RerankResult(candidates=list(candidates), status="failed", truncation_count=truncation_count)
```

And update the success return (line 148):

```python
    result = reranked + candidates[len(to_rerank):]
    return RerankResult(candidates=result, status="ok", truncation_count=truncation_count)
```

Also delete the dead `if config.top_k == 0` branch at lines 119-120 (Task 4 will also reference this — do it once here):

Remove lines 119-120:
```python
    if config.top_k == 0:
        return RerankResult(candidates=list(candidates), status="ok")
```

- [ ] **Step 2.5: Add `rerank_truncation_count` to `RetrievalSearchResponse`**

In `backend/app/contracts/workflow.py:319-330`, add field after `rerank_status`:

```python
class RetrievalSearchResponse(BaseModel):
    candidates: list[RetrievedChunkCandidate] = Field(default_factory=list)
    chunking_strategy: str = "v1_heading"
    requested_filters: RetrievalMetadataFilter = Field(default_factory=RetrievalMetadataFilter)
    effective_filters: RetrievalMetadataFilter = Field(default_factory=RetrievalMetadataFilter)
    fallback_used: bool = False
    fallback_reason: str | None = None
    disabled: bool = False
    disabled_reason: str | None = None
    provider_name: str | None = None
    model_name: str | None = None
    rerank_status: str | None = None
    rerank_truncation_count: int | None = None
```

- [ ] **Step 2.6: Wire `truncation_count` from `RerankResult` into `RetrievalSearchResponse` at hybrid/strategy layer**

Find where `RerankResult` is consumed (likely `backend/app/retrieval/hybrid.py` `_fuse_candidates`). Search:

```bash
grep -n "RerankResult\|rerank_status" .worktrees/task-075-bge-rerank/backend/app/retrieval/hybrid.py .worktrees/task-075-bge-rerank/backend/app/retrieval/strategy.py
```

For each site that reads `result.status` to set `rerank_status`, add a parallel write of `result.truncation_count` to `rerank_truncation_count` on the `RetrievalSearchResponse` being built. Use exact paths from grep output.

- [ ] **Step 2.7: Run all targeted tests**

```bash
cd backend && ../../.conda/knowledge-steward/bin/python -m unittest tests.test_retrieval_rerank tests.test_retrieval_strategy_adapter -v 2>&1 | tail -30
```

Expected: all pass.

- [ ] **Step 2.8: Commit**

```bash
git add backend/app/retrieval/rerank.py backend/app/config.py backend/app/contracts/workflow.py backend/app/retrieval/hybrid.py backend/app/retrieval/strategy.py backend/tests/test_retrieval_rerank.py
git commit -m "$(cat <<'EOF'
feat(rerank): char-level max_length truncation + truncation count (TASK-075-F02)

Adds RerankConfig.max_length (default 1024, env KS_RERANK_MAX_LENGTH).
Char-level truncation at max_length*4 chars guards against FlagReranker's
silent token-level truncation cutting off the relevance match position in
long v2 section chunks. Truncation count surfaces via RerankResult and
RetrievalSearchResponse.rerank_truncation_count for benchmark diagnostics.
Removes dead top_k=0 branch (pydantic gt=0 already prevents it).

Closes important #4, suggestion #1 from TASK-075 code review.
EOF
)"
```

---

## Task 3 (F03): HF provider use_fp16 + TRANSFORMERS_OFFLINE test guard

**Files:**
- Modify: `backend/app/retrieval/rerank.py:156-194` (add `use_fp16` to ctor and `_load_model`)
- Modify: `backend/tests/test_retrieval_rerank.py` (add OFFLINE guard at module top + use_fp16 test)

- [ ] **Step 3.1: Write failing test for `use_fp16`**

Add to `backend/tests/test_retrieval_rerank.py` (find the class testing `HuggingFaceRerankProvider`):

```python
class HuggingFaceRerankProviderFp16Tests(unittest.TestCase):
    def test_use_fp16_passed_to_flag_reranker(self):
        # Reset class-level cache to force re-load
        from app.retrieval.rerank import HuggingFaceRerankProvider
        HuggingFaceRerankProvider._model = None

        captured = {}

        class FakeFlagReranker:
            def __init__(self, model_name, use_fp16=False):
                captured["model_name"] = model_name
                captured["use_fp16"] = use_fp16

            def compute_score(self, pairs, normalize=True):
                return [0.5] * len(pairs)

        with mock.patch.dict("sys.modules", {"FlagEmbedding": mock.MagicMock(FlagReranker=FakeFlagReranker)}):
            provider = HuggingFaceRerankProvider(model_name="BAAI/bge-reranker-v2-m3", use_fp16=True)
            provider.score("q", ["d1"])

        self.assertEqual(captured["model_name"], "BAAI/bge-reranker-v2-m3")
        self.assertTrue(captured["use_fp16"])
        # Reset cache so other tests don't see the fake
        HuggingFaceRerankProvider._model = None

    def test_use_fp16_defaults_to_false(self):
        provider = HuggingFaceRerankProvider(model_name="BAAI/bge-reranker-v2-m3")
        self.assertFalse(provider._use_fp16)  # noqa: SLF001
```

- [ ] **Step 3.2: Add OFFLINE guard at top of test file**

At the very top of `backend/tests/test_retrieval_rerank.py` (after `from __future__ import annotations`, before `import os`), modify the existing `import os` line + add immediately after:

```python
from __future__ import annotations

import os

# Guard: never trigger real HF model downloads in tests, even if monkeypatch leaks.
# spec §4.3 / Risk Register requires this before any FlagEmbedding-touching test.
os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")
os.environ.setdefault("HF_HUB_OFFLINE", "1")

import unittest
from unittest import mock
```

(unittest discover does not load conftest.py — pytest pattern doesn't apply. Module-top env setup runs before any test in this file imports `FlagEmbedding`.)

- [ ] **Step 3.3: Run tests to verify they fail**

```bash
cd backend && ../../.conda/knowledge-steward/bin/python -m unittest tests.test_retrieval_rerank.HuggingFaceRerankProviderFp16Tests -v
```

Expected: 2 failures with `TypeError: __init__() got an unexpected keyword argument 'use_fp16'`.

- [ ] **Step 3.4: Modify `HuggingFaceRerankProvider`**

In `backend/app/retrieval/rerank.py:165-186`, replace:

```python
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
```

with:

```python
    def __init__(
        self,
        model_name: str = "BAAI/bge-reranker-v2-m3",
        *,
        use_fp16: bool = False,
    ) -> None:
        self._model_name = model_name
        self._use_fp16 = use_fp16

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
```

- [ ] **Step 3.5: Wire `use_fp16` from config at provider construction sites**

```bash
grep -rn "HuggingFaceRerankProvider(" .worktrees/task-075-bge-rerank/backend/app/ .worktrees/task-075-bge-rerank/eval/
```

For each constructor call that gets `model_name` from `config.model`, also pass `use_fp16=config.use_fp16`. Likely sites: `backend/app/benchmark/ask_retrieval_modes.py`, `backend/app/benchmark/ask_retrieval_preflight.py`. Verify and update each.

- [ ] **Step 3.6: Run targeted tests**

```bash
cd backend && ../../.conda/knowledge-steward/bin/python -m unittest tests.test_retrieval_rerank -v 2>&1 | tail -20
```

Expected: all pass.

- [ ] **Step 3.7: Commit**

```bash
git add backend/app/retrieval/rerank.py backend/app/config.py backend/tests/test_retrieval_rerank.py backend/app/benchmark/
git commit -m "$(cat <<'EOF'
feat(rerank): expose use_fp16 + add TRANSFORMERS_OFFLINE test guard (TASK-075-F03)

Adds RerankConfig.use_fp16 (env KS_RERANK_USE_FP16) plumbed into
HuggingFaceRerankProvider for memory-constrained machines (~halves
inference RAM from ~2.5GB to ~1.3GB). Test module now sets
TRANSFORMERS_OFFLINE=1 / HF_HUB_OFFLINE=1 at import time so monkeypatch
leaks cannot trigger real 600MB downloads.

Closes blocker 2, important #6 from TASK-075 code review.
EOF
)"
```

---

## Task 4 (F04): Remove fail_soft + model_name property + cleanup

**Files:**
- Modify: `backend/app/config.py` (remove `fail_soft`)
- Modify: `backend/app/retrieval/rerank.py` (add `model_name` property)
- Modify: `backend/app/benchmark/ask_retrieval_preflight.py:168,171,179` (use public name)
- Modify: `backend/tests/test_retrieval_rerank.py` (remove fail_soft assertion at line 98, add property test)
- Modify: `backend/tests/test_ask_retrieval_preflight.py` (update any `_model_name` reference)

- [ ] **Step 4.1: Write failing test for `model_name` property**

Add to `backend/tests/test_retrieval_rerank.py`:

```python
class HuggingFaceRerankProviderApiTests(unittest.TestCase):
    def test_model_name_is_public_property(self):
        provider = HuggingFaceRerankProvider(model_name="custom/model-x")
        self.assertEqual(provider.model_name, "custom/model-x")

    def test_model_name_property_is_read_only(self):
        provider = HuggingFaceRerankProvider(model_name="m")
        with self.assertRaises(AttributeError):
            provider.model_name = "other"  # noqa
```

- [ ] **Step 4.2: Remove existing `fail_soft` test assertion**

In `backend/tests/test_retrieval_rerank.py:98`, find `self.assertTrue(config.fail_soft)` and delete that single line. Also delete any other `fail_soft` references in the test file (search to confirm only line 98).

- [ ] **Step 4.3: Run tests to verify they fail**

```bash
cd backend && ../../.conda/knowledge-steward/bin/python -m unittest tests.test_retrieval_rerank.HuggingFaceRerankProviderApiTests -v
```

Expected: 2 failures with `AttributeError: 'HuggingFaceRerankProvider' object has no attribute 'model_name'`.

- [ ] **Step 4.4: Add `model_name` property to `HuggingFaceRerankProvider`**

In `backend/app/retrieval/rerank.py`, immediately after `__init__` (which now ends with `self._use_fp16 = use_fp16` from Task 3):

```python
    @property
    def model_name(self) -> str:
        """Public read-only accessor for the configured model identifier."""
        return self._model_name
```

- [ ] **Step 4.5: Update preflight to use public `model_name`**

In `backend/app/benchmark/ask_retrieval_preflight.py`, replace at lines 168, 171, 179:

```python
            model_name=provider._model_name,
```
→
```python
            model_name=provider.model_name,
```

```python
                f"huggingface/{provider._model_name}."
```
→
```python
                f"huggingface/{provider.model_name}."
```

(Use grep to find exact instances and replace each.)

- [ ] **Step 4.6: Update preflight tests**

```bash
grep -n "_model_name" .worktrees/task-075-bge-rerank/backend/tests/test_ask_retrieval_preflight.py
```

For each match, change `_model_name` → `model_name`.

- [ ] **Step 4.7: Remove `fail_soft` from `RerankConfig`**

In `backend/app/config.py:21`, delete the line:

```python
    fail_soft: bool = True  # reserved for future use; rerank_candidates always fail-soft per spec §6
```

- [ ] **Step 4.8: Run all tests**

```bash
cd backend && ../../.conda/knowledge-steward/bin/python -m unittest tests.test_retrieval_rerank tests.test_ask_retrieval_preflight -v 2>&1 | tail -20
```

Expected: all pass.

- [ ] **Step 4.9: Commit**

```bash
git add backend/app/retrieval/rerank.py backend/app/config.py backend/app/benchmark/ask_retrieval_preflight.py backend/tests/test_retrieval_rerank.py backend/tests/test_ask_retrieval_preflight.py
git commit -m "$(cat <<'EOF'
refactor(rerank): remove dead fail_soft config + expose model_name property (TASK-075-F04)

RerankConfig.fail_soft was reserved-for-future-use but never read by
rerank_candidates (which is always fail-soft per spec §6). Removing
to avoid misleading the runtime/benchmark fail-policy distinction.
HuggingFaceRerankProvider.model_name is now a public property so
preflight no longer reaches into private attributes.

Closes important #5, suggestion #2 from TASK-075 code review.
EOF
)"
```

---

## Task 5 (F05): CLI mutex hoist + spec/plan ollama Literal sync

**Files:**
- Modify: `eval/benchmark/run_retrieval_benchmark.py:27-77` (3-way mutex group)
- Modify: `backend/tests/test_ask_retrieval_cli.py` (add SystemExit tests)
- Modify: `docs/superpowers/specs/2026-05-02-task-075-bge-rerank-design.md` (§4.4, §5.1, §9 ollama sync)
- Modify: `docs/superpowers/plans/2026-05-02-task-075-bge-rerank.md` (TDD-06 status)

- [ ] **Step 5.1: Write failing test for argparse SystemExit on mutex violation**

Add to `backend/tests/test_ask_retrieval_cli.py` (the file already loads the CLI module via `importlib.util` at line 19 — find that loader pattern and reuse):

```python
class CliMutexTests(unittest.TestCase):
    def test_rerank_with_compare_rerank_raises_systemexit(self):
        import importlib.util
        import sys
        spec = importlib.util.spec_from_file_location("run_retrieval_benchmark_cli", CLI_PATH)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        parser = module._build_arg_parser()
        with self.assertRaises(SystemExit):
            parser.parse_args(["--rerank", "--compare-rerank"])

    def test_rerank_with_compare_strategies_raises_systemexit(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("run_retrieval_benchmark_cli", CLI_PATH)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        parser = module._build_arg_parser()
        with self.assertRaises(SystemExit):
            parser.parse_args(["--rerank", "--compare-strategies"])

    def test_compare_rerank_with_compare_strategies_raises_systemexit(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("run_retrieval_benchmark_cli", CLI_PATH)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        parser = module._build_arg_parser()
        with self.assertRaises(SystemExit):
            parser.parse_args(["--compare-rerank", "--compare-strategies"])
```

- [ ] **Step 5.2: Run tests to verify they fail**

```bash
cd backend && ../../.conda/knowledge-steward/bin/python -m unittest tests.test_ask_retrieval_cli.CliMutexTests -v
```

Expected: `test_rerank_with_compare_rerank_raises_systemexit` and `test_rerank_with_compare_strategies_raises_systemexit` fail (currently `--rerank` is not in mutex group); the third may pass already.

- [ ] **Step 5.3: Refactor argparse to 3-way mutex group**

In `eval/benchmark/run_retrieval_benchmark.py:27-55`, replace `_build_arg_parser`:

```python
def _build_arg_parser() -> "argparse.ArgumentParser":
    import argparse

    parser = argparse.ArgumentParser(prog="run_retrieval_benchmark.py")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--dataset", type=Path)
    parser.add_argument(
        "--chunking-strategy",
        choices=("v1_heading", "v2_section_chunk"),
        default=None,
        help="Chunking strategy for single-strategy or --compare-rerank mode.",
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--rerank",
        action="store_true",
        help="Enable rerank on the selected single strategy.",
    )
    mode_group.add_argument(
        "--compare-strategies",
        action="store_true",
        help="Run v1_heading and v2_section_chunk on the same selected retrieval cases.",
    )
    mode_group.add_argument(
        "--compare-rerank",
        action="store_true",
        help="Run baseline and +rerank on the same selected strategy.",
    )
    return parser
```

- [ ] **Step 5.4: Remove now-redundant runtime mutex check**

In `eval/benchmark/run_retrieval_benchmark.py:74-76`, delete:

```python
        if args.rerank and args.compare_rerank:
            print("ERROR: --rerank and --compare-rerank are mutually exclusive", file=sys.stderr)
            return 1
```

(The argparse mutex group now reports this before `main()` body even runs.)

- [ ] **Step 5.5: Run targeted tests**

```bash
cd backend && ../../.conda/knowledge-steward/bin/python -m unittest tests.test_ask_retrieval_cli -v 2>&1 | tail -20
```

Expected: all CLI tests pass.

- [ ] **Step 5.6: Sync parent spec — drop ollama from Literal**

Edit `docs/superpowers/specs/2026-05-02-task-075-bge-rerank-design.md`:

(a) §4.1 line 43 (in main repo, not worktree): change

```markdown
- `OllamaRerankProvider` 实现：探测 ollama `/api/embed` 是否能加载 reranker 模型；若不可用，`probe` 返回 `False`，让调用方 fail-soft
```

to:

```markdown
- ~~`OllamaRerankProvider` 实现~~：**[2026-05-06 修订] 已删除**。Ollama 当前不支持 cross-encoder rerank runtime（[issue #3368](https://github.com/ollama/ollama/issues/3368)），v1 仅 huggingface 单路径。Ollama 支持后单独开 follow-up，不留 stub 避免误用。
```

(b) §4.4 table row for `KS_RERANK_PROVIDER`: change `仅支持 huggingface；保留为可扩展字段` to `仅支持 huggingface；非法值 fail-closed（spec §9）`. Find the row (likely near the env table) and update.

(c) §5.1 (or wherever `Literal["huggingface", "ollama"]` appears): change to `Literal["huggingface"]`.

(d) §9 (ollama section): keep existing rationale, add a 一句话: "本任务不实现 OllamaRerankProvider stub，配置层 pydantic Literal 直接拒绝 `provider=ollama`。"

Use `grep -n 'ollama' docs/superpowers/specs/2026-05-02-task-075-bge-rerank-design.md` from the main repo root to find every occurrence and decide whether each needs updating.

- [ ] **Step 5.7: Sync parent plan — TDD-06 status**

Edit `docs/superpowers/plans/2026-05-02-task-075-bge-rerank.md` lines 82-86 (the TDD-06 section). Change to:

```markdown
### TDD-06：（已删除，无 stub）OllamaRerankProvider 不实现

- 原计划：在 rerank 模块中新增 `OllamaRerankProvider` stub。
- 决策更新（2026-05-02 现查证据 + 2026-05-06 follow-up 确认）：spec §9 已确定不实现 ollama 路径；`KS_RERANK_PROVIDER` 仅接受 `huggingface`，pydantic Literal 在配置层直接拒绝其他取值。**本步骤永久删除，不留 stub class，避免给后续 contributor 误导**。
- 替代行动：在 TDD-02 的 Settings 测试里加一条 `provider="ollama"` 应抛 validation error 的负向测试（已在 `backend/tests/test_retrieval_rerank.py:test_invalid_provider_env_fail_closed` 落地）。
```

- [ ] **Step 5.8: Commit**

```bash
git add eval/benchmark/run_retrieval_benchmark.py backend/tests/test_ask_retrieval_cli.py
git commit -m "$(cat <<'EOF'
refactor(benchmark-cli): hoist --rerank / --compare-* into argparse mutex group (TASK-075-F05)

3-way mutex {--rerank, --compare-rerank, --compare-strategies} now
enforced by argparse before main() runs. Eliminates the wasted HF
provider probe on mutex violation that the prior runtime check did.

Closes important #8 from TASK-075 code review.
EOF
)"
```

Then commit the doc sync from the main repo (not worktree):

```bash
cd /Users/qi/PycharmProjects/Obsidian-Knowledge-Steward
git add docs/superpowers/specs/2026-05-02-task-075-bge-rerank-design.md docs/superpowers/plans/2026-05-02-task-075-bge-rerank.md
git commit -m "$(cat <<'EOF'
docs(task-075): sync ollama Literal spec/plan with code reality (TASK-075-F05)

Code shipped Literal["huggingface"] in commit a9bc3f5 but spec §4.4/§5.1
and plan TDD-06 still claimed Literal["huggingface","ollama"] + stub
class. Sync both: ollama path permanently deleted (no stub), config-layer
pydantic Literal fail-closed enforcement is the replacement check.

Closes blocker 3 from TASK-075 code review.
EOF
)"
cd .worktrees/task-075-bge-rerank/
```

---

## Task 6 (F06): Artifact field semantics doc

**Files:**
- Modify: `eval/benchmark/ask_benchmark_spec.md`

- [ ] **Step 6.1: Locate field documentation section**

```bash
grep -n "score\|rerank\|RetrievedChunkCandidate" .worktrees/task-075-bge-rerank/eval/benchmark/ask_benchmark_spec.md
```

- [ ] **Step 6.2: Add semantic shift note**

Append a new subsection at end of `eval/benchmark/ask_benchmark_spec.md` (or insert near existing field tables — pick whichever flows better):

```markdown
## Rerank-related artifact fields (added 2026-05-06)

`RetrievedChunkCandidate.score` semantics shift between baseline and +rerank artifacts:

- **Baseline artifact** (`rerank_status=disabled` or absent): `score` is the fused RRF score, typical range `0.0` – `0.05`.
- **+Rerank artifact** (`rerank_status=ok`): `score` is the normalized rerank score from BGE cross-encoder, range `0.0` – `1.0`.

When comparing baseline vs +rerank artifacts manually, do NOT compare `score` values directly across modes. Use rank position or the per-mode top-K cutoff instead.

`RetrievedChunkCandidate.pre_rerank_score`: present only on +rerank artifacts; always the fused RRF score (preserves the baseline ordering signal for diagnostics).

`RetrievalSearchResponse.rerank_truncation_count`: number of documents in this case that hit the char-level truncation threshold (`RerankConfig.max_length * 4` chars). Useful to detect when long v2 section chunks are being clipped before scoring; bump `KS_RERANK_MAX_LENGTH` if the rate is high.
```

- [ ] **Step 6.3: Commit**

```bash
git add eval/benchmark/ask_benchmark_spec.md
git commit -m "$(cat <<'EOF'
docs(benchmark): document rerank artifact field semantics (TASK-075-F06)

Score field unit changes between baseline (fused RRF ~0.016) and +rerank
(normalized 0–1) artifacts; pre_rerank_score preserves the baseline
ordering signal; rerank_truncation_count surfaces char-level truncation
incidence for tuning KS_RERANK_MAX_LENGTH.

Closes suggestion #3 from TASK-075 code review.
EOF
)"
```

---

## Task 7 (F07): Backend regression + real-machine v2 / v1 A/B benchmark

**Files:** None (verification only; benchmark artifacts go to `eval/results/` and are NOT committed)

- [ ] **Step 7.1: Run full backend regression**

```bash
cd .worktrees/task-075-bge-rerank/backend
../../.conda/knowledge-steward/bin/python -m unittest discover -s tests 2>&1 | tail -5
```

Expected: `Ran >= 528 tests in <time> — OK` (522 baseline + at least 6 new from F01-F04).

If failures occur, halt and fix. Do not proceed to A/B until green.

- [ ] **Step 7.2: Verify .env is sourced and vector index populated**

```bash
cd .worktrees/task-075-bge-rerank
set -a && . backend/.env && set +a
../../.conda/knowledge-steward/bin/python -c "import sqlite3; c=sqlite3.connect('../../data/knowledge_steward.sqlite3'); print('v1:', c.execute('SELECT COUNT(*) FROM chunk_embedding').fetchone()[0], 'v2:', c.execute('SELECT COUNT(*) FROM chunk_embedding_v2').fetchone()[0])"
```

Expected: `v1: 1057 v2: 627` (or similar nonzero counts).

If zero, follow plan TDD-09 vector index rebuild procedure first.

- [ ] **Step 7.3: Run v2_section_chunk A/B benchmark**

```bash
cd .worktrees/task-075-bge-rerank
set -a && . backend/.env && set +a
KS_RETRIEVAL_RERANK_ENABLED=true KS_RERANK_PROVIDER=huggingface KS_RERANK_MAX_LENGTH=1024 \
  ../../.conda/knowledge-steward/bin/python eval/benchmark/run_retrieval_benchmark.py \
  --chunking-strategy v2_section_chunk --compare-rerank \
  --output ../../eval/results/task-075-followup-rerank-ab-v2-$(date +%Y%m%d).json
```

Expected: process exits 0; artifact written.

- [ ] **Step 7.4: Run v1_heading A/B regression check**

```bash
cd .worktrees/task-075-bge-rerank
KS_RETRIEVAL_RERANK_ENABLED=true KS_RERANK_PROVIDER=huggingface KS_RERANK_MAX_LENGTH=1024 \
  ../../.conda/knowledge-steward/bin/python eval/benchmark/run_retrieval_benchmark.py \
  --chunking-strategy v1_heading --compare-rerank \
  --output ../../eval/results/task-075-followup-rerank-ab-v1-$(date +%Y%m%d).json
```

Expected: process exits 0; artifact written.

- [ ] **Step 7.5: Validate v2 acceptance thresholds**

```bash
../../.conda/knowledge-steward/bin/python -c "
import json
d = json.load(open('../../eval/results/task-075-followup-rerank-ab-v2-$(date +%Y%m%d).json'))
deltas = d['aggregate_deltas']
print('v2 Recall@10 delta:', deltas.get('Recall@10'))
print('v2 NDCG@10 delta:', deltas.get('NDCG@10'))
print('v2 LocatorExact@10 delta:', deltas.get('LocatorExact@10'))
print('truncation incidence:', sum(1 for c in d['strategy_results'][1].get('cases', []) if c.get('rerank_truncation_count', 0) > 0), '/', len(d['strategy_results'][1].get('cases', [])))
"
```

(Adjust JSON key paths if actual artifact structure differs — inspect with `jq` first if unsure.)

Acceptance:
- v2 Recall@10 delta `≥ -0.03` (improved from -0.118)
- v2 NDCG@10 delta `≥ 0.0` (improved from -0.086)
- v1 NDCG@10 delta `≥ +0.10` (preserve original +11% gain)

If v2 still regresses worse than -5% on Recall or NDCG, **STOP**. Heading hypothesis is rejected. Open a separate diagnostic task — do not merge this branch. Document failure in SESSION_LOG.

- [ ] **Step 7.6: Note artifact paths (no commit)**

Artifacts at `eval/results/task-075-followup-rerank-ab-{v1,v2}-YYYYMMDD.json` are intentionally NOT committed (consistent with TASK-073/074 precedent).

---

## Closure (governor Level 2)

- [ ] **Step C.1: Update SESSION_LOG**

Append to `docs/SESSION_LOG.md` (in main repo, not worktree) a new section `## [SES-20260506-01] TASK-075 follow-up fixes — v2 reranker regression closure`. Include all required fields per project-session-governor §"交接摘要必填字段":

1. 本次目标
2. 本次完成内容（7 commits F01-F06 + F07 验证）
3. 本次未完成内容
4. 关键决策（heading 拼接 / max_length=1024 / 删 fail_soft / 删 ollama stub 决策）
5. 修改过的文件
6. 验证与测试（actual test count, A/B numbers）
7. 范围偏移（无）
8. 未解决问题
9. 新增风险
10. 下一步最优先任务
11. 下一次新会话先读哪些文件
12. 当前最容易被追问的点

- [ ] **Step C.2: Update TASK_QUEUE**

In `docs/TASK_QUEUE.md` under TASK-075:
- `status` → `done`
- `derived_tasks`: append `SES-20260506-01 follow-up fixes` reference
- Add A/B result summary line in `notes`

- [ ] **Step C.3: Update CURRENT_STATE**

In `docs/CURRENT_STATE.md`:
- Move TASK-075 out of "in-progress / pending" sections
- Update "默认下一任务" to whatever is next in TASK_QUEUE
- Note `feature/task-075-bge-rerank` ready to merge to main (or already merged)

- [ ] **Step C.4: Bump CHANGELOG**

In `docs/CHANGELOG.md` add patch entry under unreleased:

```markdown
### Added
- TASK-075: BGE reranker (`bge-reranker-v2-m3`) optional integration after hybrid RRF coarse ranking, with `--compare-rerank` benchmark mode. Default disabled.
- `KS_RERANK_MAX_LENGTH` (default 1024 token, char-level truncation at *4 chars)
- `KS_RERANK_USE_FP16` (default false, halves inference RAM)
- `RetrievalSearchResponse.rerank_truncation_count` artifact field

### Changed
- v2 reranker doc construction now prepends `local_heading_path` / `heading_path` for cross-encoder context

### Removed
- `RerankConfig.fail_soft` (was reserved-for-future-use, never read by callers)

### Fixed
- `--rerank` / `--compare-rerank` / `--compare-strategies` now mutually exclusive at argparse layer (was runtime check after preflight probe)
```

- [ ] **Step C.5: Commit governance docs**

```bash
cd /Users/qi/PycharmProjects/Obsidian-Knowledge-Steward
git add docs/SESSION_LOG.md docs/TASK_QUEUE.md docs/CURRENT_STATE.md docs/CHANGELOG.md
git commit -m "$(cat <<'EOF'
docs: close SES-20260506-01 TASK-075 follow-up fixes (governor Level 2)

7 commits F01-F06 on feature/task-075-bge-rerank land heading-aware
reranker doc construction, char-level truncation, fp16 plumbing, dead
fail_soft removal, CLI mutex hoist, ollama Literal sync, and artifact
field semantics docs. F07 real-machine v2 A/B verifies <thresholds>.
EOF
)"
```

- [ ] **Step C.6: Merge or PR feature branch**

If A/B results meet thresholds:

```bash
cd /Users/qi/PycharmProjects/Obsidian-Knowledge-Steward
git fetch
git merge --no-ff feature/task-075-bge-rerank
# or push branch and open PR via gh pr create
```

If thresholds not met (v2 still regressed > -5%): do NOT merge. Document in SESSION_LOG, open diagnostic derived task, leave branch unmerged.

---

## Acceptance Checklist

- [ ] All 7 implementation tasks committed on `feature/task-075-bge-rerank` (F01-F07 commits)
- [ ] `cd backend && python -m unittest discover -s tests` reports `>= 528 tests OK`
- [ ] Real-machine v2 A/B artifact at `eval/results/task-075-followup-rerank-ab-v2-YYYYMMDD.json` shows `Recall@10 delta >= -0.03` and `NDCG@10 delta >= 0.0`
- [ ] Real-machine v1 A/B artifact preserves `NDCG@10 delta >= +0.10`
- [ ] Parent spec §4.1 / §4.4 / §5.1 / §9 reflect ollama-deleted reality
- [ ] Parent plan TDD-06 marked "已删除（无 stub）"
- [ ] CHANGELOG entry added
- [ ] SESSION_LOG / TASK_QUEUE / CURRENT_STATE updated per governor Level 2
- [ ] Branch merged to main (or PR opened)
