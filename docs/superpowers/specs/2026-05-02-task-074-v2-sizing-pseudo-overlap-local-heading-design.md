# TASK-074 V2 Sizing, Pseudo-Section, Overlap, and Local Heading Design

**Task:** `TASK-074`

**Date:** 2026-05-02

**Status:** approved design pending implementation

## Context

`TASK-074` was originally scoped to fix v2 heading metadata drift after short sibling headings are merged into one Section. That remains necessary, but the current v2 parser also still follows the earlier first-version simplification:

- Section thresholds are `400 / 1800 chars`.
- Chunk thresholds are `120 / 500 chars`.
- Oversized Sections are only marked `is_oversized`.
- Oversized chunks are kept as oversized chunks.
- No overlap is produced.

The new target keeps the implementation character-based, but aligns the behavior more closely with the section/chunk design intent:

- Section thresholds approximate `150 / 900 tokens` as `300 / 1500 chars`.
- Chunk thresholds become `150 / 750 chars`.
- Large Sections without usable child headings are split into pseudo-sections.
- Oversized chunk blocks are split instead of retained as oversized.
- Chunk overlap is `40 chars`, never crossing Section boundaries.
- Merged sibling metadata is repaired through `member_heading_paths` and `local_heading_path`.

This design supersedes the narrower [2026-05-01 TASK-074 design](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/superpowers/specs/2026-05-01-task-074-v2-local-heading-path-design.md) where the two documents conflict. The earlier document remains useful for the local-heading problem analysis.

## Goals

1. Adjust v2 Section and Chunk sizing defaults without changing v1 behavior.
2. Split large no-child Sections into paragraph/list pseudo-sections instead of only marking them oversized.
3. Split oversized chunk blocks into bounded chunks with local Section-only overlap.
4. Preserve precise v2 locator metadata after sibling Section merges.
5. Keep downstream consumers on a single compatibility rule: `local_heading_path or heading_path`.
6. Keep production default `chunking_strategy` as `v1_heading`.

## Non-Goals

- Do not implement real tokenization in this task. Thresholds remain character-based.
- Do not add sentence-level splitting.
- Do not implement full Markdown AST preservation for code blocks, tables, or task lists.
- Do not change v1 `chunk / chunk_fts / chunk_embedding` schema, parser behavior, retrieval, or benchmarks.
- Do not change the benchmark dataset locator schema.
- Do not expose both section heading and local heading in the grounded-answer prompt.
- Do not change plugin / UI field names.
- Do not auto-fill old v2 rows during migration. Rebuild v2 index with `--build-v2-index`.
- Do not rerun or redesign answer benchmark. `TASK-073` owns that layer.

## Recommended Approach

Make `TASK-074` a combined parser + metadata correction task:

1. Update the v2 sizing configuration.
2. Add pseudo-section generation when a Section has no usable child heading split and exceeds the max.
3. Add bounded chunk splitting and Section-local overlap.
4. Add `member_heading_paths` and `local_heading_path` so merged sibling Sections remain useful as semantic context units without corrupting chunk-level locators.

This avoids two separate rewrites of the same parser/store/retrieval surfaces.

## Section Algorithm

### Candidate Headings

The parser still reads the full Markdown heading tree. By default, v2 Section candidates are H2/H3/H4.

- H1 is retained as parent context and heading path prefix.
- H5/H6 are retained in text but are not standalone v2 Section candidates in this task.
- This keeps Section granularity focused on meaningful retrieval/answer units and avoids over-splitting deeply nested notes.

Implementation detail: the parser may still detect H5/H6 while scanning the heading tree, but those blocks should be folded into the nearest H2/H3/H4 candidate ancestor for v2 Section construction. Their heading lines remain in the Section text and can participate in paragraph/list chunking; they just do not create separate `SectionV2` rows.

### Defaults

`SectionChunkingConfig` defaults become:

- `section_min_chars = 300`
- `section_max_chars = 1500`

These are character approximations of the approved `150 / 900 token` intent.

### Short Section Merge

Short adjacent sibling candidates may be merged when:

- current pending group is below `section_min_chars`;
- the next block has the same heading level;
- both blocks share the same parent heading path;
- neither boundary crosses a different parent Section.

Merged Sections keep:

- `section.heading_path = first member heading_path`;
- `member_heading_paths = all member heading paths in source order`;
- `source_block_count = number of merged source blocks`.

Chunk-level locator precision is handled by `local_heading_path`, not by redefining `section.heading_path`.

### Large Section Split

When a candidate Section exceeds `section_max_chars`:

1. Prefer child heading boundaries if usable child Section candidates exist.
2. If no usable child heading split exists, split the Section body into pseudo-sections using paragraph and consecutive-list blocks.
3. Pseudo-sections do not create user-visible headings. They inherit the source heading path and receive stable ordinal metadata.
4. Pseudo-sections never cross heading boundaries.

Pseudo-section metadata:

- `is_pseudo = True`;
- `pseudo_ordinal = 0..N`;
- `source_heading_path = original heading_path`;
- `member_heading_paths = [original heading_path]` for headed content, or `[]` for preamble content.

Regular Sections use:

- `is_pseudo = False`;
- `pseudo_ordinal = None`;
- `source_heading_path = heading_path`.

## Chunk Algorithm

### Defaults

`SectionChunkingConfig` gains/uses:

- `chunk_min_chars = 150`
- `chunk_max_chars = 750`
- `chunk_overlap_chars = 40`

### Block Split

Chunking starts inside one regular Section or pseudo-section. It first splits text into `_TextBlock`s:

- paragraphs split on blank lines;
- consecutive list items remain one list block;
- list/non-list transitions force a block boundary;
- each block carries `source_heading_path`.

This task does not add sentence-level splitting or full Markdown AST handling.

### Chunk Build

Rules:

1. Merge adjacent blocks until reaching `chunk_min_chars`, unless adding the next block would exceed `chunk_max_chars`.
2. If a single block exceeds `chunk_max_chars`, split it into bounded character windows.
3. Add `chunk_overlap_chars` prefix to each chunk after the first chunk in the same Section.
4. Overlap never crosses Section or pseudo-section boundaries.
5. The overlap prefix does not determine `local_heading_path`.

Chunk metadata:

- `overlap_prefix_chars = number of leading overlap chars`;
- `local_heading_path = source heading of the first non-overlap body block`;
- `heading_path = section.heading_path`.

The non-overlap body of each chunk must stay within `chunk_max_chars`. The persisted chunk text may reach `chunk_max_chars + chunk_overlap_chars` because the overlap prefix is included in `text`. This makes overlap explicit while keeping the body bounded.

## Data Model

### `SectionChunkingConfig`

Update defaults and add overlap:

- `section_min_chars: int = 300`
- `section_max_chars: int = 1500`
- `chunk_min_chars: int = 150`
- `chunk_max_chars: int = 750`
- `chunk_overlap_chars: int = 40`

### `SectionV2`

Add:

- `member_heading_paths: list[str]`
- `is_pseudo: bool = False`
- `pseudo_ordinal: int | None = None`
- `source_heading_path: str | None = None`

### `SectionChunkV2`

Add:

- `local_heading_path: str | None = None`
- `overlap_prefix_chars: int = 0`

`chunk.heading_path == section.heading_path` remains true for v2. Consumers that need precise leaf heading use `local_heading_path or heading_path`.

## Schema and Persistence

Bump `SCHEMA_VERSION` to `10`.

`section_v2` adds:

- `member_heading_paths_json TEXT NOT NULL DEFAULT '[]'`
- `is_pseudo INTEGER NOT NULL DEFAULT 0`
- `pseudo_ordinal INTEGER`
- `source_heading_path TEXT`

`chunk_v2` adds:

- `local_heading_path TEXT`
- `overlap_prefix_chars INTEGER NOT NULL DEFAULT 0`

Indexes:

- `idx_chunk_v2_local_heading_path ON chunk_v2(local_heading_path)`
- optional `idx_section_v2_source_heading_path ON section_v2(source_heading_path)` if needed by tests or diagnostics.

`chunk_fts_v2` is recreated with:

- existing fields;
- `local_heading_path UNINDEXED`.

`overlap_prefix_chars` is not part of FTS.

Migration does not backfill old v2 rows. Operators must rebuild v2 rows with `--build-v2-index`.

## Downstream Consumers

General rule: v2 consumers that expose or compare chunk-level heading metadata use:

```python
effective_heading_path = local_heading_path or heading_path
```

Update surfaces:

- `RetrievedChunkCandidate.local_heading_path`
- context evidence / render evidence `local_heading_path`
- v2 FTS / vector / hybrid retrieval candidate hydration
- retrieval metric `candidate_matches_locator`
- context assembly evidence construction
- prompt render heading line
- `ask_tools.py` and `backlinks.py` output `heading_path` value

v1 candidates keep `local_heading_path=None` and continue through existing behavior.

Plugin/UI field names do not change.

## Error Handling and Edge Cases

- If `chunk_overlap_chars >= chunk_max_chars`, config validation should reject it.
- If `section_min_chars > section_max_chars` or `chunk_min_chars > chunk_max_chars`, config validation should reject it.
- If a paragraph/list block is longer than `chunk_max_chars`, split by character windows.
- If a Section has no heading, `member_heading_paths=[]`, `source_heading_path=None`, and chunks have `local_heading_path=None`.
- If overlap is added, line ranges may include the source range for the chunk body; locator accuracy relies on `local_heading_path + excerpt_anchor`, not line range alone.
- Code blocks, tables, and task-list blocks are best-effort only in this task. Very large blocks may be split.

## Testing Strategy

### Parser Tests

Add or update tests for:

- default config values: `300 / 1500 / 150 / 750 / 40`;
- H2/H3/H4 Section candidates while H1 remains parent context;
- short sibling merge under same parent;
- no merge across parent boundaries;
- `member_heading_paths` for two-way and three-way merge;
- large no-child Section produces multiple pseudo-sections;
- pseudo-sections preserve source heading path and ordinal;
- chunk splitting keeps non-overlap body `<= 750`;
- persisted overlapped chunk text is allowed up to `790` chars (`750 + 40`);
- oversized paragraph/list block is split;
- overlap is `40 chars` and does not cross Section boundaries;
- overlap prefix does not determine `local_heading_path`;
- preamble Section has no local heading.

### Store / Retrieval Tests

Cover:

- schema v10 columns and indexes;
- section record serialization for `member_heading_paths`, pseudo fields, and source heading;
- chunk record serialization for `local_heading_path` and `overlap_prefix_chars`;
- v2 FTS rebuild with `local_heading_path`;
- v2 FTS / vector / hybrid candidates hydrate `local_heading_path`;
- v1 candidates return `local_heading_path=None`.

### Context / Tool / Metric Tests

Cover:

- `candidate_matches_locator` uses local heading fallback;
- context assembly threads local heading into evidence;
- prompt render uses local heading only, not both headings;
- ask tools and backlinks output precise local heading under the existing `heading_path` key;
- existing v1 tests still pass.

### Verification Commands

Run:

```bash
cd backend
../.conda/knowledge-steward/bin/python -m unittest discover -s tests
git diff --check
```

If local embedding/retrieval benchmark prerequisites are available, also rerun the TASK-074 retrieval benchmark check from the existing plan and compare v2 `LocatorExact@10`.

## Acceptance Criteria

- `SectionChunkingConfig` defaults match this spec.
- v2 parser emits pseudo-sections for large no-child Sections.
- v2 parser splits oversized chunk blocks and adds `40` char Section-local overlap.
- v2 parser emits `member_heading_paths`, `local_heading_path`, and `overlap_prefix_chars`.
- SQLite schema is `v10` and persists the new fields.
- v2 retrieval candidates carry `local_heading_path`.
- Metrics, assembly, render, and tools use `local_heading_path or heading_path`.
- v1 behavior and default strategy remain unchanged.
- Backend full unittest suite and `git diff --check` pass.
