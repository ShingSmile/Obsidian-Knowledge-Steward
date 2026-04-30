# V2 Section-Aware Chunking Design

**Task:** `TASK-068` registered the implementation sequence as `TASK-069` ~ `TASK-073`

**Date:** 2026-04-30

**Status:** design approved; implementation tasks registered

**Problem**

The current indexing baseline uses heading-bounded chunks as both the retrieval
unit and the answer-context unit. This is simple and aligns with Obsidian
structure, but it couples two different needs:

- retrieval wants smaller, focused units that improve recall and precision
- answer generation often needs a fuller semantic context than a small chunk

Recent benchmark work has already shown that ask quality must be measured in
two layers: retrieval quality and answer quality. A new chunking strategy should
therefore be testable against the same retrieval and answer benchmark datasets
as the existing v1 baseline, while preserving a clean rollback path.

**Goal**

Introduce a parallel `v2_section_chunk` strategy that models Markdown content as
three layers:

- `Note`: the stable knowledge-asset unit and metadata owner
- `Section`: the semantic context unit used by answer assembly
- `Chunk`: the focused retrieval unit

The v2 strategy must be selectable through runtime configuration and request
metadata so the project can compare v1 and v2 on the same benchmark cases before
changing defaults.

**Non-Goals**

- Do not replace the existing v1 heading chunking tables in the first version.
- Do not create a separate v2 benchmark dataset.
- Do not change the formal 50-case ask benchmark schema as a prerequisite.
- Do not introduce a full Markdown AST parser in the first version.
- Do not add sentence-level splitting, token estimation, rerank, ANN storage, or
  a new vector database in this design.
- Do not use v2-only relevance labels as the headline comparison metric.

**Hard Benchmark Constraint**

v1 and v2 comparisons must use the same benchmark source data and the same
case-selection rule.

For retrieval benchmark comparisons:

- both strategies must consume the same formal 50-case dataset
- both strategies must use the same selected headline subset for the run
- the current `TASK-058` headline subset is not all 50 cases; it is selected
  from the formal dataset by the existing rule:
  `bucket in {single_hop, multi_hop, metadata_filter}` and `allow_tool=false`
- the primary relevance rule remains `note_path + heading_path + excerpt_anchor`
- no v2-only locator may be used as the headline metric

For answer benchmark comparisons:

- both strategies must use the same case IDs for smoke or full mode
- both strategies must use the same expected facts and forbidden claims
- artifacts must record `dataset_version`, dataset hash if available,
  selected case IDs, and effective `chunking_strategy`

Any comparison artifact that uses different case membership for v1 and v2 is not
valid evidence for chunking quality. A full-50 retrieval headline is out of
scope unless a later task defines a separate negative/tool-aware retrieval
metric.

**Approaches Considered**

1. Add a minimal parallel v2 index and only wire it to benchmarks.
   This would be fast, but it would not exercise the same retrieval consumers as
   product workflows.
2. Add a parallel v2 index plus a unified retrieval adapter.
   Recommended because it keeps v1 and v2 comparable while routing ask, ingest
   related retrieval, tools, and benchmarks through one strategy surface.
3. Simulate section expansion using the existing v1 chunk table.
   This would test context expansion cheaply, but it would not validate the
   Note / Section / Chunk model or improve retrieval granularity.

**Recommended Approach**

Build `v2_section_chunk` as a parallel indexing and retrieval strategy:

1. keep the existing `note` table as the knowledge-asset owner
2. add v2-only `section`, `chunk`, FTS, and embedding tables
3. add a strategy resolver with global default and request-level override
4. route all retrieval consumers through a unified adapter
5. add section-aware context assembly for v2 candidates
6. compare v1 and v2 on the same retrieval and answer benchmark case sets

## 1. Architecture Boundary

The existing strategy remains available as `v1_heading`:

- `note`
- `chunk`
- `chunk_fts`
- `chunk_embedding`

The new strategy is `v2_section_chunk`:

- `note`
- `section_v2`
- `chunk_v2`
- `chunk_fts_v2`
- `chunk_embedding_v2`

`note` is shared. It already owns path normalization, note metadata,
`content_hash`, source times, note type, template family, daily-note date, and
wikilinks. Duplicating those fields into `note_v2` would create avoidable drift.

All v2 rows hang from the existing `note_id`.

The strategy selector has two layers:

- global default, for example `KS_RETRIEVAL_CHUNKING_STRATEGY`
- request metadata override, for benchmarks and targeted debugging

All traces and artifacts must record the effective strategy, not only the
requested strategy.

## 2. Data Model

### 2.1 `section_v2`

Each section is a semantic context unit.

Required fields:

- `section_id`
- `note_id`
- `section_ordinal`
- `chunking_strategy`
- `heading_path`
- `parent_heading_path`
- `heading_level`
- `start_line`
- `end_line`
- `text`
- `char_count`
- `source_block_count`
- `content_hash`
- timestamps

`section_id` should be deterministic for a given ingest result, but the system
must not promise that it survives heading moves or substantial content rewrites.

Suggested input:

```text
sha1(note_path + strategy + heading_path + start_line + end_line + content_hash_prefix)
```

### 2.2 `chunk_v2`

Each chunk is a retrieval unit inside one section.

Required fields:

- `chunk_id`
- `section_id`
- `note_id`
- `chunk_ordinal`
- `chunking_strategy`
- `heading_path`
- `start_line`
- `end_line`
- `text`
- `char_count`
- `content_hash`
- `task_count`
- `out_links_json`
- timestamps

Suggested input:

```text
sha1(section_id + chunk_ordinal + start_line + end_line + content_hash_prefix)
```

### 2.3 Search Tables

`chunk_fts_v2` should index the same retrieval-facing fields as v1:

- path
- title
- heading_path
- text

`chunk_embedding_v2` stores embeddings for `chunk_v2`, not full sections.
Section expansion belongs to context assembly, not vector search.

## 3. Chunking Algorithm

V2 uses character thresholds only in the first version:

- `section_min_chars`
- `section_max_chars`
- `chunk_min_chars`
- `chunk_max_chars`

Initial defaults can be conservative and configurable:

- `section_min_chars = 400`
- `section_max_chars = 1800`
- `chunk_min_chars = 120`
- `chunk_max_chars = 500`

The values are defaults, not constants embedded in the algorithm.

### 3.1 Section Generation

1. Parse Markdown into minimal heading blocks.
   A heading block contains one heading and the text until the next heading.
2. Build parent relationships from heading level and `heading_path`.
3. Merge adjacent short blocks under the same parent when the current section is
   below `section_min_chars`.
4. Never merge across parent boundaries.
   A section under `Project > Login` must not merge into `Project > Payment`.
5. If a block exceeds `section_max_chars`, first prefer child heading blocks.
   If there is no lower heading level available, keep the oversized section and
   mark it as oversized instead of splitting by arbitrary character windows.
6. Preserve `heading_path`, parent path, line range, char count, and source block
   count.

This design keeps heading structure as the hard boundary and uses thresholds to
fix sections that are too short or too long.

### 3.2 Chunk Generation

Chunking starts from each v2 section.

1. Split section text into paragraph and list blocks.
2. Treat consecutive list items as one list block.
3. Greedily merge adjacent blocks until the chunk reaches `chunk_min_chars` or
   adding the next block would exceed `chunk_max_chars`.
4. If one block already exceeds `chunk_max_chars`, keep it as an oversized chunk
   and mark it as oversized.
5. Do not add fixed character windows or overlap in the first version.

This intentionally leaves complex Markdown block handling for later. The first
version should validate the three-layer model before investing in a full AST
splitter.

## 4. Ingest And Sync Semantics

V2 follows the current note-level replacement boundary.

When a note is ingested under `v2_section_chunk`:

1. parse note metadata through the existing parser path where possible
2. generate v2 sections and chunks
3. upsert the shared note row
4. delete existing v2 sections, chunks, embeddings, and FTS rows for that note
5. insert fresh v2 sections and chunks
6. write embeddings when the configured embedding provider is available
7. refresh `chunk_fts_v2`

The first version may rebuild all of `chunk_fts_v2`, matching the current v1
consistency boundary. A later task can optimize v2 and v1 FTS refresh together.

## 5. Retrieval Strategy Adapter

All retrieval consumers should resolve strategy through one adapter rather than
calling v1 or v2 implementations directly.

Consumers include:

- ask main retrieval
- ingest related retrieval
- retrieval tools
- retrieval benchmark
- answer benchmark
- future skill retrieval entrypoints

The adapter returns a unified candidate contract. V2 candidates extend the
existing fields with optional section-aware metadata:

- `chunking_strategy`
- `section_id`
- `section_start_line`
- `section_end_line`
- `section_char_count`
- `chunk_char_count`
- `chunk_is_oversized`
- `section_is_oversized`

V1 candidates can leave section fields unset while still reporting
`chunking_strategy = v1_heading`.

## 6. Section-Aware Context Assembly

Context assembly should use the retrieval result rank and relative score
together.

Recommended first-version behavior:

- high tier: top-ranked candidates that also clear a relative score threshold
- middle tier: additional candidates that clear a lower relative threshold
- low tier: filtered out

High-tier v2 candidates may expand to full section text when budget allows.
Middle-tier candidates use only the matched chunk text.

The assembly layer should record the expansion mode per visible evidence item:

- `section_full`
- `chunk_only`
- `filtered`

Diversity control should apply at two levels:

- max visible evidence per note
- max visible evidence per section

This prevents a single note or one section with many chunks from dominating the
prompt.

Prompt citations still point to the visible evidence number. For section-expanded
evidence, the cited evidence is anchored by the matched chunk, while the visible
text is the section context.

## 7. Benchmark Plan

### 7.1 Retrieval Benchmark

The retrieval runner must support:

```text
--chunking-strategy v1_heading|v2_section_chunk
```

The primary comparison must use the exact same dataset and case selection for
both strategies.

For compatibility with the existing v1 baseline, the default headline retrieval
comparison must reuse the current `TASK-058` selection rule:

- include `single_hop`
- include `multi_hop`
- include `metadata_filter`
- exclude `allow_tool=true`
- exclude `abstain_or_no_hit`

That produces the current 38-case headline surface. V2 must not silently broaden
retrieval benchmark comparisons to all 50 cases and then compare those numbers
against the v1 38-case baseline.

The existing strict locator rule remains the headline metric:

- `candidate.path == locator.note_path`
- `candidate.heading_path == locator.heading_path`
- `locator.excerpt_anchor` appears in `candidate.text`

V2 artifacts additionally record:

- `section_id`
- `chunk_id`
- `section_char_count`
- `chunk_char_count`
- oversized flags

Headline metrics remain:

- `Recall@5`
- `Recall@10`
- `NDCG@10`

The runner should also output bucket-level summaries for the selected headline
surface so failures can be attributed to single-hop, multi-hop, or
metadata-filter behavior. Tool and no-hit retrieval diagnostics require a
separate metric contract.

### 7.2 Answer Benchmark

The answer benchmark must support the same strategy switch.

Smoke mode and full mode must use the same case IDs for v1 and v2 comparisons.
The artifact must include:

- effective `chunking_strategy`
- dataset identity
- selected case IDs
- judge correctness
- unsupported claim rate
- generated answer rate
- retrieval-only rate
- no-hit rate
- latency summary
- expansion mode distribution

V2 does not need to improve every metric in the first run. The result is useful
when it can explain trade-offs:

- retrieval improves or remains close to v1
- answer correctness or unsupported-claim behavior improves, or a clear
  failure taxonomy explains why it does not
- latency and prompt-size growth remain bounded

## 8. Testing Strategy

Parser and chunking tests:

- heading block extraction
- same-parent section merging
- no cross-parent merging
- oversized section marking
- paragraph/list block chunk merging
- oversized chunk marking

Store tests:

- v2 tables are created
- note-level v2 replace removes stale sections and chunks
- stale v2 FTS rows do not survive replacement
- stale v2 embeddings do not survive replacement

Retrieval tests:

- strategy resolver honors global default
- request metadata override works
- v1 and v2 route through the same adapter interface
- metadata filters still apply
- unified candidate contract carries v2 section metadata

Context assembly tests:

- high-tier v2 candidates expand to section context when budget allows
- middle-tier v2 candidates stay chunk-only
- low-tier candidates are filtered
- note and section diversity limits apply
- artifacts record expansion modes

Benchmark tests:

- retrieval benchmark can run v1 and v2 on the same fixture case list
- answer benchmark records effective strategy and case IDs
- comparison helpers reject artifacts whose case IDs differ

## 9. Rollout

1. Add v2 schema and parser outputs behind strategy-specific code paths.
2. Add v2 ingest support while leaving v1 unchanged.
3. Add retrieval strategy resolver and adapter.
4. Wire ask, ingest related retrieval, tools, and benchmarks through the adapter.
5. Add section-aware context assembly for v2 candidates.
6. Run retrieval benchmark with identical case selection for v1 and v2.
7. Run answer benchmark with identical smoke/full case selection for v1 and v2.
8. Only consider changing the global default after benchmark evidence is
   reviewed.

## 10. Risks

- V2 may improve recall but increase prompt size and latency.
- Section expansion may introduce irrelevant context if sections are too broad.
- Keeping v1 and v2 side by side increases schema and test surface.
- Existing benchmark locators depend on `heading_path`; v2 must preserve
  compatible heading paths to keep the same headline relevance rule.
- If strategy selection is not centralized, ask, tools, and benchmarks can drift
  into different retrieval behavior.

## 11. Open Decisions For Implementation Planning

- exact names for config fields and request metadata keys
- exact high/middle/low tier thresholds in context assembly
- whether `chunk_fts_v2` rebuilds globally in v1 of implementation or starts
  with note-scoped refresh
- how much v2 metadata should be added directly to `RetrievedChunkCandidate`
  versus a nested optional model
- whether comparison helpers live in the retrieval benchmark module or a shared
  benchmark artifact utility
