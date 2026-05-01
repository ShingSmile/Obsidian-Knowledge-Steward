# V2 Local Heading Path Design

**Task:** `TASK-074` (under the `2026-04-30 v2 section-aware chunking` line, follows `TASK-069` / `TASK-070` / `TASK-071`)

**Date:** 2026-05-01

**Status:** design pending implementation

## Problem

The `v2_section_chunk` strategy delivered by `TASK-069` ~ `TASK-071` merges short adjacent sibling sections under the same parent heading into a single Section so that Section can serve as a complete semantic context unit at answer time. The merge logic lives in `_build_sections_from_blocks` ([parser.py:269](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/indexing/parser.py:269)) and `_section_from_group` ([parser.py:292](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/indexing/parser.py:292)).

However, the merged Section keeps only `first_block.heading_path` as its `heading_path`, and `_chunk_from_text_blocks` ([parser.py:432](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/indexing/parser.py:432)) inherits that path on every chunk. The result is that a chunk whose anchor text actually lives in sibling 2 of N will carry the heading path of sibling 1.

Concrete example. A user query `结算数据流怎么描述？` should hit `三、数据流梳理 > 2. 结算数据流`. v2 merges `1. 入库数据流` and `2. 结算数据流` into one Section. The retrieved chunk text contains both sub-headings; the `excerpt_anchor` matches; but `candidate.heading_path` points to `三、数据流梳理 > 1. 入库数据流`.

`TASK-072` benchmark observed this exactly. Same headline 38-case run on `bge-m3:latest`:

- v2 `hybrid_rrf evidence Recall@10 = 0.9737` (matches v1) — the answer layer still sees the right text.
- v2 `hybrid_rrf LocatorExact@10 = 0.8158` — the strict locator metric drops because `heading_path` is wrong.

Impact splits in two:

1. Answer recall is unaffected: the LLM still receives the correct text via `excerpt_anchor`, and the evidence-only `Recall@10` does not regress.
2. Locator metadata is wrong, with real downstream cost:
   - `LocatorExact@5/10` benchmark numbers are biased low for v2.
   - The grounded-answer prompt at [render.py:60](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/context/render.py:60) tells the LLM the wrong sub-heading, leading to incorrect citations.
   - Tool returns at [ask_tools.py:43](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/tools/ask_tools.py:43) and [ask_tools.py:262](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/tools/ask_tools.py:262) propagate the wrong heading to plugin / UI / click-jump.
   - Debug artifacts and any future section-aware context loading would surface the wrong sub-section.

## Goal

Make v2 chunk-level metadata honest about where each chunk's evidence actually lives, while preserving the merged Section as the answer-time semantic unit. The fix must be observable through the existing retrieval benchmark and prompt rendering paths, with v1 behavior fully unchanged.

## Non-Goals

- Do not change v1 chunking, schema, FTS, or retrieval.
- Do not introduce a new `LocalLocatorExact` metric; switch the existing `LocatorExact*` to the new precise field.
- Do not change the `ask_benchmark_dataset` locator schema. `locator.heading_path` already represents the precise leaf heading where the evidence lives.
- Do not redefine `chunk.heading_path` semantics; keep `chunk.heading_path == section.heading_path` for v2 (only add a new `local_heading_path` field for the precise anchor).
- Do not change `SectionChunkingConfig` thresholds.
- Do not flip the default `chunking_strategy`; production stays on `v1_heading`.
- Do not redesign the answer benchmark (`TASK-073` covers that layer).
- Do not change plugin / UI schema. The plugin keeps reading the same field name; the value just becomes more precise on merge.
- Do not auto-fill `local_heading_path` or `member_heading_paths_json` for legacy v2 rows during migration. Require explicit `--build-v2-index` re-ingest.

## Approaches Considered

1. **Redefine `chunk.heading_path` as the local anchor heading.** One-line change in `_chunk_from_text_blocks`; all consumers pick up the precise value automatically. But Section and Chunk now use the same field name with different semantics, which is fragile and non-obvious to future readers. Rejected.

2. **Add `chunk.local_heading_path` as a new precise field; keep `chunk.heading_path == section.heading_path`.** Requires four downstream consumers to opt in, but each opt-in is a deliberate "this code cares about chunk-level precision" declaration. Section vs Chunk identity becomes explicit in the data model. Recommended.

3. **Stop merging short siblings.** Removes the bug at the cost of regressing the v2 design intent (Section as semantic context unit). Rejected — the merge is the load-bearing answer-time abstraction.

## Recommended Approach

Approach 2. Add a new `local_heading_path` field on `SectionChunkV2`, derived deterministically from the chunk's first non-empty text line. Add `member_heading_paths` on `SectionV2` to losslessly record which sibling headings the merged group covers. Update the metric, assembly, render, and tool layers to read `local_heading_path or heading_path`. v1 behavior is fully preserved by the fallback.

## 1. Data Model

`SectionV2` ([models.py:31-43](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/indexing/models.py:31)) gains:

- `member_heading_paths: list[str]` — heading_path of every sibling block merged into this Section, in source order. Length 1 (equals `heading_path`) when no merge happens. Length N when N siblings are merged. Empty list `[]` for preamble Sections (no heading).

`SectionChunkV2` ([models.py:46-57](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/indexing/models.py:46)) gains:

- `local_heading_path: str | None` — heading_path of the sibling sub-section whose body contains the chunk's first non-empty line.

The existing `chunk.heading_path == section.heading_path` invariant for v2 is preserved. This is intentional: it keeps backward compatibility for any consumer that does not opt in to the new field.

`local_heading_path` derivation rule (deterministic):

1. Take the chunk's text blocks in source order; pick the first `_TextBlock`.
2. The `_TextBlock` carries `source_heading_path` set at split time from the underlying `_HeadingBlock` it came from. Use that value.
3. If the resulting value is `None` (preamble case where the section itself has `heading_path is None`), `local_heading_path` is `None`.
4. When no merge happened, the result equals `chunk.heading_path` and `section.heading_path`.

`SectionChunkingConfig` is unchanged. No new thresholds.

## 2. Parser Changes

All changes are confined to `backend/app/indexing/parser.py`. v1 paths are untouched.

`_TextBlock` dataclass:

- Add `source_heading_path: str | None`.

`_section_from_group` ([parser.py:292](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/indexing/parser.py:292)):

- When `first_block.heading_path is not None`, populate `member_heading_paths = [b.heading_path for b in blocks]`.
- Otherwise (preamble), populate `member_heading_paths = []`.

`_split_section_text_blocks` ([parser.py:390](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/indexing/parser.py:390)):

- Signature changes from `(section: SectionV2)` to `(section: SectionV2, source_blocks: list[_HeadingBlock])`.
- For each generated `_TextBlock`, look up the `_HeadingBlock` whose `[start_line, end_line]` covers the text block's `start_line`. Set `source_heading_path` accordingly. Linear scan over `source_blocks` is sufficient because merged groups are typically ≤ 5 blocks.

`_build_chunks_for_section` ([parser.py:336](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/indexing/parser.py:336)):

- Accepts new parameter `source_blocks: list[_HeadingBlock]`, threaded from `_build_v2_sections_and_chunks`.
- Passes `source_blocks` into `_split_section_text_blocks`.

`_chunk_from_text_blocks` ([parser.py:432](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/indexing/parser.py:432)):

- Compute `local_heading_path` from the first `_TextBlock`'s `source_heading_path`, falling back to `section.heading_path` only when the lookup yields `None`.
- Write into `SectionChunkV2.local_heading_path`.

Heading-prefix oversized chunks ([parser.py:363-369](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/indexing/parser.py:363)) inherit the same rule. Because the heading line of any `_HeadingBlock` is always its first line and `block.heading_path` already represents that heading, no special branching is needed for "chunk first line is itself a heading line".

## 3. Downstream Consumer Updates

General rule: every consumer that reads chunk-level heading metadata reads `local_heading_path or heading_path`. v1 candidates have `local_heading_path is None` and fall through to existing behavior. v2 candidates use the precise local heading when merge is active.

**Contracts** (`backend/app/contracts/workflow.py`):

- `RetrievedChunkCandidate` gains `local_heading_path: str | None = None`.
- `EvidenceItem` gains `local_heading_path: str | None = None`.

**Retrieval** (`backend/app/retrieval/sqlite_fts.py`):

- v2 FTS, vector, and hybrid SELECT statements add `chunk_v2.local_heading_path AS local_heading_path` and populate `RetrievedChunkCandidate.local_heading_path`.
- v1 paths return `local_heading_path = None`.

**Metric** ([ask_retrieval_metrics.py:38](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/benchmark/ask_retrieval_metrics.py:38)):

- `candidate_matches_locator` becomes:

```python
candidate_heading = candidate.local_heading_path or candidate.heading_path
return (
    candidate.path == locator.note_path
    and candidate_heading == locator.heading_path
    and _normalized_excerpt_anchor(locator) in _normalized_candidate_text(candidate)
)
```

- `_locator_key` is unchanged. The dataset's `locator.heading_path` semantics (precise leaf heading) match `local_heading_path`, so no dataset migration is required.
- `LocatorExact@5/10` numbers from the previous TASK-072 v2 run are obsolete and will be recomputed under the new contract.

**Assembly** (`backend/app/context/assembly.py`):

- Thread `local_heading_path` from `RetrievedChunkCandidate` into `EvidenceItem` at the construction sites ([assembly.py:507](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/context/assembly.py:507) / [assembly.py:579](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/context/assembly.py:579) / [assembly.py:596](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/context/assembly.py:596) / [assembly.py:657](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/context/assembly.py:657)).
- Section expansion is orthogonal: an expanded `EvidenceItem` keeps the chunk's `local_heading_path`; the `text` field already carries the broader Section context.

**Prompt** ([render.py:60](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/context/render.py:60)):

- Change to:

```python
f"heading_path: {item.local_heading_path or item.heading_path or item.source_path}"
```

- Do not show both `section_heading` and `local_heading` simultaneously. The section context is already carried by `content:` and the duplicate metadata would confuse citation choice and inflate tokens.

**Tools** ([ask_tools.py:43](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/tools/ask_tools.py:43), [ask_tools.py:262](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/tools/ask_tools.py:262), and `backend/app/tools/backlinks.py`):

- Resolve outgoing `heading_path` value as `candidate.local_heading_path or candidate.heading_path`.
- The output schema's key name stays `heading_path`. Plugin / UI / click-jump consume the same field; they just see a precise value when v2 merge is in play.
- `backend/app/tools/registry.py` schema requires no change.

**Plugin / UI:** No code change. Field name is unchanged; value precision improves.

## 4. Schema and Persistence

Bump `SCHEMA_VERSION` from `9` to `10` ([store.py:26](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/indexing/store.py:26)) and register a `10` migration in `_MIGRATIONS` ([store.py:1133](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/indexing/store.py:1133)).

`section_v2`:

- Add column `member_heading_paths_json TEXT NOT NULL DEFAULT '[]'`. Stores JSON array, named with the `_json` suffix to align with the existing `out_links_json` convention on `chunk_v2`.

`chunk_v2`:

- Add column `local_heading_path TEXT` (nullable, parallel to `heading_path`).
- Add index `idx_chunk_v2_local_heading_path ON chunk_v2(local_heading_path)`.

`chunk_fts_v2`:

- FTS5 virtual tables cannot `ALTER ADD COLUMN`. The v10 migration drops and recreates `chunk_fts_v2` with a new `local_heading_path UNINDEXED` column placed alongside the existing `heading_path` (which stays indexed by the FTS tokenizer).
- The chunk text rebuild path (`rebuild_chunk_fts_v2_index` at [store.py:1740](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/indexing/store.py:1740)) must be invoked to repopulate FTS rows; this happens automatically as part of `--build-v2-index` re-ingest.

`local_heading_path` is `UNINDEXED` in FTS5 — it is metadata, not search content. The existing `heading_path` column already participates in BM25; indexing both would double-count heading tokens.

Migration SQL (representative):

```sql
ALTER TABLE section_v2 ADD COLUMN member_heading_paths_json TEXT NOT NULL DEFAULT '[]';
ALTER TABLE chunk_v2 ADD COLUMN local_heading_path TEXT;
CREATE INDEX IF NOT EXISTS idx_chunk_v2_local_heading_path
    ON chunk_v2(local_heading_path);
DROP TABLE IF EXISTS chunk_fts_v2;
CREATE VIRTUAL TABLE chunk_fts_v2 USING fts5(
    chunk_id UNINDEXED,
    section_id UNINDEXED,
    note_id UNINDEXED,
    path UNINDEXED,
    title,
    heading_path,
    local_heading_path UNINDEXED,
    text,
    tokenize = 'unicode61'
);
```

The migration does not auto-fill `local_heading_path` or `member_heading_paths_json` for existing rows. Existing v2 rows still carry the old (sometimes wrong) `heading_path` derived under the previous parser logic, so a row-level fill would simply duplicate incorrect data. Operators must run `python -m backend.app.indexing.ingest --build-v2-index` to regenerate v2 rows from the updated parser; FTS rebuild is internal to that path.

The `note`, `chunk`, `chunk_fts`, and `chunk_embedding` tables are untouched.

The v2 upsert function in `store.py` adds two new write paths: serialize `member_heading_paths` to JSON when writing `section_v2` rows, and write `local_heading_path` directly when writing `chunk_v2` rows.

## 5. Testing Strategy

**Parser unit tests** (`backend/tests/test_indexing_parser.py`):

- `test_section_chunk_v2_local_heading_path_no_merge` — single-block Section, assert `chunk.local_heading_path == chunk.heading_path == section.heading_path` and `section.member_heading_paths == [heading_path]`.
- `test_section_chunk_v2_local_heading_path_after_merge` — two short siblings under one parent, anchor lives in sibling 2; assert `chunk.local_heading_path` is sibling 2's path while `chunk.heading_path` stays as sibling 1's path; assert `section.member_heading_paths` length 2.
- `test_section_chunk_v2_local_heading_path_heading_prefix_block` — oversized heading-prefix chunk; assert `local_heading_path` is the first heading line's heading_path.
- `test_section_chunk_v2_local_heading_path_preamble_section` — preamble Section with `heading_path is None`; assert `chunk.local_heading_path is None` and `section.member_heading_paths == []`.
- `test_section_v2_member_heading_paths_three_way_merge` — three short siblings; assert `member_heading_paths` length 3, source order preserved.

**Storage / retrieval unit tests:**

- `backend/tests/test_indexing_store.py` — v9 → v10 migration on empty and populated v2 schemas; assert `chunk_fts_v2` after rebuild contains a `local_heading_path` column.
- `backend/tests/test_retrieval_*` v2 paths — assert returned `RetrievedChunkCandidate.local_heading_path` matches the stored value; v1 path returns `None`.

**Metric / assembly / render / tool tests:**

- `backend/tests/test_ask_retrieval_metrics.py`:
  - v1 candidate (no `local_heading_path`) + matching locator → matched via `heading_path` fallback.
  - v2 candidate where merge is active (`local_heading_path != heading_path`) + locator pointing at the local heading → matched.
  - v2 candidate + locator pointing at the merged Section's first sibling heading (the historical false match) → not matched (the regression-target case).
- `backend/tests/test_context_assembly.py` — assert `EvidenceItem.local_heading_path` is threaded; section expansion preserves it.
- `backend/tests/test_ask_workflow.py` (or new `test_context_render.py` if absent) — assert v2 evidence renders `heading_path: <local>` in the grounded-answer prompt.
- `backend/tests/test_ask_tools.py` — assert v2 tool return uses local heading; v1 tool return is unchanged.

**Benchmark regression:**

- Rerun the `TASK-072` retrieval A/B (`bge-m3:latest`, 38-case headline, `--compare-strategies` over `v1_heading` and `v2_section_chunk`).
- Acceptance gates:
  - v2 `hybrid_rrf evidence Recall@10 ≥ 0.9737`.
  - v2 `hybrid_rrf LocatorExact@10 ≥ 0.95` and `Recall@10 - LocatorExact@10 ≤ 0.03`.
  - v1 `Recall@10` / `LocatorExact@10` / `NDCG@10` change `≤ 0.005`.
- Artifact lands at `eval/results/task-074-retrieval-ab-YYYYMMDD-bge-m3-local-heading.json` with `dataset_version`, dataset hash if available, selected case IDs, and `chunking_strategy`.

**Full backend suite:**

- `python -m unittest discover backend/tests` passes. Current baseline is `407` tests (CURRENT_STATE TASK-071 record); expected final count `415~419` after the new tests.

Out of scope for this task's tests:

- No answer benchmark A/B (`TASK-073` owns that).
- No `ask_benchmark` dataset locator schema change.

## 6. Acceptance Criteria

1. `SectionV2.member_heading_paths: list[str]` and `SectionChunkV2.local_heading_path: str | None` are added; v2 schema is at `v10`; `--build-v2-index` regenerates the v2 dataset under the new parser.
2. Parser produces `chunk.local_heading_path` per the deterministic rule; under merge it differs from `chunk.heading_path`; without merge or in preamble it equals `chunk.heading_path` or is `None`.
3. v2 retrieval (FTS / vector / hybrid) returns `RetrievedChunkCandidate.local_heading_path` matching the stored value; v1 retrieval returns `None`.
4. `candidate_matches_locator` resolves heading via `local_heading_path or heading_path`; the three new metric cases all pass.
5. Grounded-answer prompt in `render.py` uses `item.local_heading_path or item.heading_path or item.source_path` for the rendered `heading_path:` line.
6. `ask_tools.py` and `backlinks.py` outgoing `heading_path` values are local heading when v2 merge is active; the schema key name is unchanged; plugin build and tests are unaffected.
7. Benchmark rerun meets the gates listed in Section 5.
8. `python -m unittest discover backend/tests` passes; new tests bring the total to `415~419`.
9. `CURRENT_STATE.md`, `CHANGELOG.md`, `TASK_QUEUE.md`, and `SESSION_LOG.md` are updated; new artifact lands under `eval/results/`.
10. Default `chunking_strategy` remains `v1_heading`. No default flip in this task.

## 7. Out of Scope

- Answer-layer (`TASK-073`) v1/v2 A/B is not rerun.
- `ask_benchmark` dataset locator schema is not modified.
- No new `LocalLocatorExact*` metric.
- `SectionChunkingConfig` thresholds are not adjusted.
- v1 chunking, v1 schema, v1 FTS, v1 retrieval are not modified.
- The grounded-answer prompt does not show both section heading and local heading.
- No plugin or UI code change.
- No auto-fill of `local_heading_path` or `member_heading_paths_json` for legacy v2 rows during migration.

## 8. Dependencies and Task Placement

- `depends_on`: `TASK-069` (v2 parallel index), `TASK-070` (unified retrieval adapter), `TASK-071` (section-aware context assembly).
- New `medium` task `TASK-074` under the `2026-04-30 v2 section-aware chunking` line.
- Recommended sequencing: run `TASK-074` before `TASK-073`. `TASK-074` is non-blocking (the metric and prompt are backward-compatible via the fallback), but landing it first gives `TASK-073`'s answer benchmark cleaner heading metadata to evaluate against.

`derived_tasks` (candidate small):

- `small`: surface `selected_local_heading_path` in `assembly_metadata.expansion_trace` for clearer debug and artifact reading.
