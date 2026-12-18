# Ask Benchmark Dataset Contract

Scope: `TASK-057` only.

## Files

> 2026-12-18: the two formal dataset files below were removed from the repository,
> together with the `sample_vault/` notes they were built from (both quoted the
> author's real notes). They remain only in git history. The contract below still
> describes their shape; the loaders need an explicit path to a dataset of your own.

- `eval/benchmark/ask_benchmark_cases.json` (removed 2026-12-18)
  - formal dataset (v1)
  - approved cases only
  - original queries; high lexical overlap with target excerpts
- `eval/benchmark/ask_benchmark_cases_v2.json` (removed 2026-12-18)
  - formal dataset (v2)
  - same 50 cases, same case IDs, same expected locators
  - 15 queries (10 single_hop + 5 multi_hop) rewritten to reduce lexical
    overlap with target excerpts; metadata_filter queries unchanged
  - purpose: quantify lexical-bias premium in retrieval benchmarks by
    comparing v1 vs v2 Recall/NDCG deltas
- `eval/benchmark/ask_benchmark_review_backlog.json`
  - review backlog for `revise` and `reject`
- `eval/benchmark/ask_benchmark_spec.md`
  - operator-facing contract summary

## Case Shape

Approved dataset cases use this shape:

```json
{
  "case_id": "ask_case_001",
  "bucket": "single_hop",
  "user_query": "总结这篇笔记",
  "source_origin": "sample_vault",
  "expected_relevant_paths": ["示例/2030-01-14_示例.md"],
  "expected_relevant_locators": [
    {
      "note_path": "示例/2030-01-14_示例.md",
      "heading_path": "一、工作任务",
      "excerpt_anchor": "完成 digest graph"
    }
  ],
  "expected_facts": ["今天接通了 DAILY_DIGEST。"],
  "forbidden_claims": [],
  "allow_tool": false,
  "expected_tool_names": [],
  "allow_retrieval_only": false,
  "should_generate_answer": true,
  "review_status": "approved",
  "review_notes": "seed"
}
```

Allowed bucket values:

- `single_hop`
- `multi_hop`
- `metadata_filter`
- `abstain_or_no_hit`
- `tool_allowed`

Allowed source origins:

- `sample_vault` (the case was built from notes in a real vault, the one
  `sample_vault_dir` points at; the repository no longer ships such a vault)
- `fixture`

Formal dataset rule:

- every case in `ask_benchmark_cases.json` must have `review_status="approved"`

Locator rule:

- every locator must include `note_path`, `heading_path`, and `excerpt_anchor`

## Backlog Shape

Backlog items use the same core case fields, but `review_status` is either `revise`
or `reject`. Backlog items also persist the original candidate `fingerprint` so the
review backlog can preserve the full incoming payload and reject fingerprint collisions
during apply-review.

`apply-review` accepts partial review files. Only the case_ids present in the review
file are applied; unreviewed candidates from the batch are skipped and reported in the
operator success output.

Review-file validation is strict. Every reviewed candidate or backlog item must have
non-empty `expected_relevant_paths`, `expected_relevant_locators`, and `expected_facts`,
and each locator `note_path` must appear in `expected_relevant_paths`.

## Commands

Load the formal dataset (with no argument this reads
`eval/benchmark/ask_benchmark_cases_v2.json`, which is no longer in the repository,
so pass the path of your own dataset):

```python
from pathlib import Path

from app.benchmark.ask_dataset import load_ask_benchmark_dataset

dataset = load_ask_benchmark_dataset(Path("path/to/your_cases.json"))
```

Load the review backlog:

```python
from app.benchmark.ask_dataset import load_ask_benchmark_backlog

backlog = load_ask_benchmark_backlog()
```

Write the formal dataset:

```python
from app.benchmark.ask_dataset import write_ask_benchmark_dataset

write_ask_benchmark_dataset(dataset)
```

Write the review backlog:

```python
from app.benchmark.ask_dataset import write_ask_benchmark_backlog

write_ask_benchmark_backlog(backlog)
```

## Rerank-related artifact fields (added 2026-05-06)

`RetrievedChunkCandidate.score` semantics shift between baseline and +rerank artifacts:

- **Baseline artifact** (`rerank_status=disabled` or absent): `score` is the fused RRF score, typical range `0.0` – `0.05`.
- **+Rerank artifact** (`rerank_status=ok`): `score` is the normalized rerank score from BGE cross-encoder, range `0.0` – `1.0`.

When comparing baseline vs +rerank artifacts manually, do NOT compare `score` values directly across modes. Use rank position or the per-mode top-K cutoff instead.

`RetrievedChunkCandidate.pre_rerank_score`: present only on +rerank artifacts; always the fused RRF score (preserves the baseline ordering signal for diagnostics).

`RetrievalSearchResponse.rerank_truncation_count`: number of documents in this case that hit the char-level truncation threshold (`RerankConfig.max_length * 4` chars). Useful to detect when long v2 section chunks are being clipped before scoring; bump `KS_RERANK_MAX_LENGTH` if the rate is high.
