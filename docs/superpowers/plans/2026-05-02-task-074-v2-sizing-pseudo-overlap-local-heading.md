# TASK-074 V2 Sizing, Pseudo-Section, Overlap, and Local Heading Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Update v2 section/chunk generation so sizing, pseudo-section splitting, chunk overlap, and local heading metadata match the approved TASK-074 design while v1 remains unchanged.

**Architecture:** Keep v2 parser changes behind `SectionChunkingConfig` and the existing `build_v2_index` path. Extend v2 models/schema to persist pseudo-section and local-heading metadata, then thread `local_heading_path` through retrieval, metrics, context assembly, render, and tools using the single fallback rule `local_heading_path or heading_path`.

**Tech Stack:** Python 3.11, pydantic v2, SQLite / FTS5, `unittest`, existing retrieval benchmark CLI.

**Spec:** [docs/superpowers/specs/2026-05-02-task-074-v2-sizing-pseudo-overlap-local-heading-design.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/superpowers/specs/2026-05-02-task-074-v2-sizing-pseudo-overlap-local-heading-design.md)

---

## File Map

**Models and parser**
- Modify: `backend/app/indexing/models.py` — config defaults and validation, `SectionV2` pseudo/member fields, `SectionChunkV2` local heading and overlap fields.
- Modify: `backend/app/indexing/parser.py` — H2/H3/H4 section candidate folding, pseudo-section generation, bounded chunk splitting, Section-local overlap, local heading derivation.

**Persistence**
- Modify: `backend/app/indexing/store.py` — schema `v10`, migrations, dataclass records, builders, insert statements, FTS v2 rebuild SQL.
- Modify tests: `backend/tests/test_indexing_store.py`.

**Retrieval and contracts**
- Modify: `backend/app/contracts/workflow.py` — `RetrievedChunkCandidate`, `ContextEvidenceItem`, and optional trace fields.
- Modify: `backend/app/retrieval/strategy.py` — v2 FTS / hint / vector SELECTs and candidate hydration.
- Modify: `backend/app/retrieval/sqlite_fts.py` only if shared row merge helpers need local-heading support.
- Modify tests: `backend/tests/test_retrieval_strategy_adapter.py`, `backend/tests/test_retrieval_fts.py` if affected.

**Metrics, context, render, tools**
- Modify: `backend/app/benchmark/ask_retrieval_metrics.py` — locator matching uses local heading fallback.
- Modify: `backend/app/context/assembly.py` — evidence items carry local heading, expansion trace may include selected local heading.
- Modify: `backend/app/context/render.py` — prompt heading line uses local heading fallback.
- Modify: `backend/app/tools/ask_tools.py`, `backend/app/tools/backlinks.py` — outgoing `heading_path` uses local heading fallback.
- Modify tests: `backend/tests/test_ask_retrieval_metrics.py`, `backend/tests/test_context_assembly.py`, `backend/tests/test_context_render.py`, `backend/tests/test_ask_tools.py`, `backend/tests/test_ask_workflow.py` as needed.

**Docs and governance**
- Modify after implementation: `docs/TASK_QUEUE.md`, `docs/CURRENT_STATE.md`, `docs/SESSION_LOG.md`, `docs/CHANGELOG.md` if the implementation completes in the same governed session.

---

## Task 1: Update Config and Model Surface

**Files:**
- Modify: `backend/app/indexing/models.py`
- Test: `backend/tests/test_indexing_parser.py`

- [ ] **Step 1: Write failing config test**

Add a parser/config test that instantiates `SectionChunkingConfig()` and asserts:

```python
self.assertEqual(config.section_min_chars, 300)
self.assertEqual(config.section_max_chars, 1500)
self.assertEqual(config.chunk_min_chars, 150)
self.assertEqual(config.chunk_max_chars, 750)
self.assertEqual(config.chunk_overlap_chars, 40)
```

Also add validation tests:

```python
with self.assertRaises(ValueError):
    SectionChunkingConfig(section_min_chars=1501, section_max_chars=1500)
with self.assertRaises(ValueError):
    SectionChunkingConfig(chunk_min_chars=751, chunk_max_chars=750)
with self.assertRaises(ValueError):
    SectionChunkingConfig(chunk_overlap_chars=750, chunk_max_chars=750)
```

- [ ] **Step 2: Run test and verify it fails**

Run:

```bash
cd backend
../.conda/knowledge-steward/bin/python -m unittest tests.test_indexing_parser -v
```

Expected: FAIL because defaults and validation are not implemented.

- [ ] **Step 3: Implement config fields**

In `backend/app/indexing/models.py`, update `SectionChunkingConfig`:

```python
class SectionChunkingConfig(BaseModel):
    section_min_chars: int = Field(default=300, ge=1)
    section_max_chars: int = Field(default=1500, ge=1)
    chunk_min_chars: int = Field(default=150, ge=1)
    chunk_max_chars: int = Field(default=750, ge=1)
    chunk_overlap_chars: int = Field(default=40, ge=0)
```

Add a pydantic model validator:

```python
@model_validator(mode="after")
def validate_ranges(self) -> "SectionChunkingConfig":
    if self.section_min_chars > self.section_max_chars:
        raise ValueError("section_min_chars must be <= section_max_chars.")
    if self.chunk_min_chars > self.chunk_max_chars:
        raise ValueError("chunk_min_chars must be <= chunk_max_chars.")
    if self.chunk_overlap_chars >= self.chunk_max_chars:
        raise ValueError("chunk_overlap_chars must be < chunk_max_chars.")
    return self
```

Import `model_validator` from pydantic.

- [ ] **Step 4: Add model fields**

Extend `SectionV2`:

```python
member_heading_paths: list[str] = Field(default_factory=list)
is_pseudo: bool = False
pseudo_ordinal: int | None = None
source_heading_path: str | None = None
```

Extend `SectionChunkV2`:

```python
local_heading_path: str | None = None
overlap_prefix_chars: int = 0
```

- [ ] **Step 5: Run parser tests**

Run:

```bash
cd backend
../.conda/knowledge-steward/bin/python -m unittest tests.test_indexing_parser -v
```

Expected: PASS.

- [ ] **Step 6: Commit**

```bash
git add backend/app/indexing/models.py backend/tests/test_indexing_parser.py
git commit -m "feat: update v2 chunking config surface"
```

---

## Task 2: Refactor Parser Source Blocks for Section Candidates

**Files:**
- Modify: `backend/app/indexing/parser.py`
- Test: `backend/tests/test_indexing_parser.py`

- [ ] **Step 1: Write failing H5/H6 folding test**

Add a test where an H4 section contains H5/H6 headings. Assert no standalone `SectionV2` is emitted for the H5/H6 heading path, and their text remains inside the nearest H2/H3/H4 Section.

Use config with high `section_max_chars` to avoid pseudo-section splitting in this test.

- [ ] **Step 2: Run test and verify it fails or exposes current behavior**

Run:

```bash
cd backend
../.conda/knowledge-steward/bin/python -m unittest tests.test_indexing_parser.IndexingParserTests.test_v2_section_candidates_fold_h5_h6_into_nearest_candidate -v
```

Expected: FAIL if H5/H6 currently become standalone Sections.

- [ ] **Step 3: Introduce source group structure**

In `parser.py`, add an internal dataclass:

```python
@dataclass(frozen=True)
class _SectionSource:
    heading_path: str | None
    parent_heading_path: str | None
    heading_level: int | None
    start_line: int
    end_line: int
    blocks: tuple[_HeadingBlock, ...]
```

Implement `_build_section_sources(heading_blocks: list[_HeadingBlock]) -> list[_SectionSource]`:

- H2/H3/H4 blocks begin a new source.
- H1 blocks may become preamble/parent context only when they have body text before the first H2/H3/H4; avoid creating regular H1 candidate Sections.
- H5/H6 blocks append to the current nearest H2/H3/H4 source.
- Preamble before any heading remains a source with `heading_path=None`.

Keep the existing `_HeadingBlock` extraction intact so old line/path metadata remains available.

- [ ] **Step 4: Route section generation through `_SectionSource`**

Change `_build_sections_from_blocks` to accept sources instead of raw heading blocks. Keep merge checks based on the source's candidate heading level and parent heading path.

- [ ] **Step 5: Run parser tests**

Run:

```bash
cd backend
../.conda/knowledge-steward/bin/python -m unittest tests.test_indexing_parser -v
```

Expected: PASS.

- [ ] **Step 6: Commit**

```bash
git add backend/app/indexing/parser.py backend/tests/test_indexing_parser.py
git commit -m "feat: fold deep headings into v2 section sources"
```

---

## Task 3: Implement Member Heading Paths and Local Heading Tags

**Files:**
- Modify: `backend/app/indexing/parser.py`
- Test: `backend/tests/test_indexing_parser.py`

- [ ] **Step 1: Write failing member-heading tests**

Add tests for:

- no merge: `section.member_heading_paths == [section.heading_path]`;
- two-way merge and three-way merge preserve source order;
- preamble Section has `member_heading_paths == []`.

- [ ] **Step 2: Write failing local-heading tests**

Add tests for:

- merged siblings where chunk body starts in sibling 2: `chunk.local_heading_path == sibling_2_heading_path`;
- unmerged Section: `chunk.local_heading_path == chunk.heading_path`;
- preamble Section: `chunk.local_heading_path is None`.

- [ ] **Step 3: Run tests and verify they fail**

Run:

```bash
cd backend
../.conda/knowledge-steward/bin/python -m unittest tests.test_indexing_parser -v
```

Expected: FAIL on new fields/derivation.

- [ ] **Step 4: Tag text blocks**

Extend `_TextBlock`:

```python
source_heading_path: str | None = None
is_overlap: bool = False
```

When splitting Section text, assign `source_heading_path` from the underlying `_HeadingBlock` whose line range covers the block's `start_line`.

- [ ] **Step 5: Populate Section metadata**

When creating `SectionV2`, set:

```python
member_heading_paths=[block.heading_path for block in source.blocks if block.heading_path]
source_heading_path=source.heading_path
is_pseudo=False
pseudo_ordinal=None
```

For preamble, use `member_heading_paths=[]`.

- [ ] **Step 6: Populate Chunk metadata**

In `_chunk_from_text_blocks`, compute:

```python
body_blocks = [block for block in blocks if not block.is_overlap]
anchor_block = body_blocks[0] if body_blocks else blocks[0]
local_heading_path = anchor_block.source_heading_path
overlap_prefix_chars = len(blocks[0].text) if blocks and blocks[0].is_overlap else 0
```

Do not fall back to overlap block metadata.

- [ ] **Step 7: Run parser tests**

Run:

```bash
cd backend
../.conda/knowledge-steward/bin/python -m unittest tests.test_indexing_parser -v
```

Expected: PASS.

- [ ] **Step 8: Commit**

```bash
git add backend/app/indexing/parser.py backend/tests/test_indexing_parser.py
git commit -m "feat: add v2 local heading metadata"
```

---

## Task 4: Implement Pseudo-Section Splitting

**Files:**
- Modify: `backend/app/indexing/parser.py`
- Test: `backend/tests/test_indexing_parser.py`

- [ ] **Step 1: Write failing pseudo-section tests**

Add tests:

- Large H2/H3/H4 Section without child candidate headings and `char_count > section_max_chars` emits multiple `SectionV2` rows with `is_pseudo=True`.
- `pseudo_ordinal` values are `0..N`.
- `source_heading_path` equals the original heading path.
- `member_heading_paths == [original_heading_path]`.
- Pseudo-sections do not include text from the next heading boundary.

- [ ] **Step 2: Run tests and verify they fail**

Run:

```bash
cd backend
../.conda/knowledge-steward/bin/python -m unittest tests.test_indexing_parser -v
```

Expected: FAIL because oversized Sections are currently only marked oversized.

- [ ] **Step 3: Add section-level text block splitter**

Reuse or extract `_split_section_text_blocks` so pseudo-section generation can split a source into paragraph/list blocks before chunking.

Keep consecutive list items as one block.

- [ ] **Step 4: Implement pseudo-section packing**

When a source/group exceeds `section_max_chars` and there are no usable child Section candidate boundaries:

- pack paragraph/list blocks into groups whose body is `<= section_max_chars`;
- create one `SectionV2` per group;
- use stable `section_id` inputs including `pseudo_ordinal`, start/end line, and content hash;
- set `is_oversized=False` unless a single paragraph/list block still exceeds `section_max_chars`.

- [ ] **Step 5: Preserve normal merge behavior**

Ensure short sibling merge still happens before pseudo-splitting and still does not cross parent boundaries.

- [ ] **Step 6: Run parser tests**

Run:

```bash
cd backend
../.conda/knowledge-steward/bin/python -m unittest tests.test_indexing_parser -v
```

Expected: PASS.

- [ ] **Step 7: Commit**

```bash
git add backend/app/indexing/parser.py backend/tests/test_indexing_parser.py
git commit -m "feat: split oversized v2 sections into pseudo sections"
```

---

## Task 5: Implement Bounded Chunk Splitting and Overlap

**Files:**
- Modify: `backend/app/indexing/parser.py`
- Test: `backend/tests/test_indexing_parser.py`

- [ ] **Step 1: Write failing chunk split tests**

Add tests:

- A single paragraph longer than `chunk_max_chars` is split into multiple chunks.
- Each chunk's non-overlap body is `<= chunk_max_chars`.
- Persisted overlapped chunk text is `<= chunk_max_chars + chunk_overlap_chars`.
- No chunk is marked `is_oversized=True` for a splittable paragraph.

- [ ] **Step 2: Write failing overlap tests**

Add tests:

- Second chunk has `overlap_prefix_chars == 40`.
- Second chunk text starts with the previous chunk's last 40 chars.
- First chunk has `overlap_prefix_chars == 0`.
- Overlap does not cross Section/pseudo-section boundaries.
- Overlap prefix does not determine `local_heading_path`.

- [ ] **Step 3: Run tests and verify they fail**

Run:

```bash
cd backend
../.conda/knowledge-steward/bin/python -m unittest tests.test_indexing_parser -v
```

Expected: FAIL because current chunking keeps oversized blocks and has no overlap.

- [ ] **Step 4: Add block splitter helper**

Implement helper:

```python
def _split_oversized_text_block(block: _TextBlock, *, max_chars: int) -> list[_TextBlock]:
    if len(block.text) <= max_chars:
        return [block]

    parts: list[_TextBlock] = []
    start = 0
    while start < len(block.text):
        text = block.text[start : start + max_chars].strip()
        if text:
            parts.append(
                _TextBlock(
                    text=text,
                    start_line=block.start_line,
                    end_line=block.end_line,
                    source_heading_path=block.source_heading_path,
                )
            )
        start += max_chars

    return parts
```

Keep `source_heading_path` on split blocks. Approximate line ranges may remain the original block range.

- [ ] **Step 5: Add overlap helper**

Implement helper:

```python
def _make_overlap_block(previous_text: str, *, overlap_chars: int, source_heading_path: str | None) -> _TextBlock | None:
    if overlap_chars <= 0 or not previous_text:
        return None

    text = previous_text[-overlap_chars:].strip()
    if not text:
        return None

    return _TextBlock(
        text=text,
        start_line=0,
        end_line=0,
        source_heading_path=source_heading_path,
        is_overlap=True,
    )
```

Set `is_overlap=True`. Use the previous chunk's actual final text as source.

- [ ] **Step 6: Update chunk builder**

Build chunks from body blocks first, keeping body `<= chunk_max_chars`. Before creating each chunk after the first in the same Section, prepend the overlap block.

Do not carry overlap across calls to `_build_chunks_for_section`.

- [ ] **Step 7: Run parser tests**

Run:

```bash
cd backend
../.conda/knowledge-steward/bin/python -m unittest tests.test_indexing_parser -v
```

Expected: PASS.

- [ ] **Step 8: Commit**

```bash
git add backend/app/indexing/parser.py backend/tests/test_indexing_parser.py
git commit -m "feat: bound v2 chunks with section-local overlap"
```

---

## Task 6: Persist Schema v10 Fields

**Files:**
- Modify: `backend/app/indexing/store.py`
- Test: `backend/tests/test_indexing_store.py`

- [ ] **Step 1: Write failing schema test**

Add or update store tests to assert:

- `SCHEMA_VERSION == 10`;
- `section_v2` has `member_heading_paths_json`, `is_pseudo`, `pseudo_ordinal`, `source_heading_path`;
- `chunk_v2` has `local_heading_path`, `overlap_prefix_chars`;
- `chunk_fts_v2` has `local_heading_path`.

- [ ] **Step 2: Write failing roundtrip test**

Create a parsed note with merged headings, pseudo-section, and overlap. Build v2 records, write via `replace_v2_index_for_note`, query SQLite directly, and assert persisted JSON/fields are correct.

- [ ] **Step 3: Run store tests and verify failure**

Run:

```bash
cd backend
../.conda/knowledge-steward/bin/python -m unittest tests.test_indexing_store -v
```

Expected: FAIL because schema/records do not contain new fields.

- [ ] **Step 4: Extend record dataclasses**

In `store.py`:

- add fields to `SectionV2Record`;
- serialize `member_heading_paths` as JSON in `as_db_params`;
- add fields to `ChunkV2Record`;
- include all new fields in `as_db_params`.

- [ ] **Step 5: Update builders**

Update `build_section_v2_records` and `build_chunk_v2_records` to copy fields from parser models.

- [ ] **Step 6: Add v10 migration**

Bump `SCHEMA_VERSION` to `10`.

Add migration logic for existing DBs:

```sql
ALTER TABLE section_v2 ADD COLUMN member_heading_paths_json TEXT NOT NULL DEFAULT '[]';
ALTER TABLE section_v2 ADD COLUMN is_pseudo INTEGER NOT NULL DEFAULT 0;
ALTER TABLE section_v2 ADD COLUMN pseudo_ordinal INTEGER;
ALTER TABLE section_v2 ADD COLUMN source_heading_path TEXT;
ALTER TABLE chunk_v2 ADD COLUMN local_heading_path TEXT;
ALTER TABLE chunk_v2 ADD COLUMN overlap_prefix_chars INTEGER NOT NULL DEFAULT 0;
CREATE INDEX IF NOT EXISTS idx_chunk_v2_local_heading_path ON chunk_v2(local_heading_path);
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

Use the existing migration pattern in `initialize_index_db`.

- [ ] **Step 7: Update fresh schema SQL**

Update the `CREATE TABLE IF NOT EXISTS section_v2`, `chunk_v2`, and `chunk_fts_v2` SQL blocks to include the new columns.

- [ ] **Step 8: Update insert and FTS rebuild SQL**

Update:

- `CHUNK_FTS_V2_POPULATE_SQL`;
- `replace_v2_index_for_note` section insert;
- `replace_v2_index_for_note` chunk insert.

- [ ] **Step 9: Run store tests**

Run:

```bash
cd backend
../.conda/knowledge-steward/bin/python -m unittest tests.test_indexing_store -v
```

Expected: PASS.

- [ ] **Step 10: Run ingest tests**

Run:

```bash
cd backend
../.conda/knowledge-steward/bin/python -m unittest tests.test_indexing_ingest -v
```

Expected: PASS.

- [ ] **Step 11: Commit**

```bash
git add backend/app/indexing/store.py backend/tests/test_indexing_store.py backend/tests/test_indexing_ingest.py
git commit -m "feat: persist v2 pseudo and local heading metadata"
```

---

## Task 7: Thread Local Heading Through Contracts and Retrieval

**Files:**
- Modify: `backend/app/contracts/workflow.py`
- Modify: `backend/app/retrieval/strategy.py`
- Modify if needed: `backend/app/retrieval/sqlite_fts.py`
- Test: `backend/tests/test_retrieval_strategy_adapter.py`
- Test if affected: `backend/tests/test_retrieval_fts.py`

- [ ] **Step 1: Write failing retrieval tests**

Add v2 retrieval strategy tests that ingest a merged sibling note with `build_v2_index=True`, query for text anchored in sibling 2, and assert returned `RetrievedChunkCandidate.local_heading_path` equals sibling 2's heading path while `heading_path` may remain sibling 1's section path.

Also assert v1 retrieval candidates have `local_heading_path is None`.

- [ ] **Step 2: Run tests and verify failure**

Run:

```bash
cd backend
../.conda/knowledge-steward/bin/python -m unittest tests.test_retrieval_strategy_adapter -v
```

Expected: FAIL because contract/retrieval does not carry the new field.

- [ ] **Step 3: Extend contracts**

In `ContextEvidenceItem`, add:

```python
local_heading_path: str | None = None
```

Find `RetrievedChunkCandidate` in `workflow.py` and add:

```python
local_heading_path: str | None = None
```

If `ContextExpansionTrace` is used for selected chunk diagnostics, add:

```python
selected_local_heading_path: str | None = None
```

- [ ] **Step 4: Update v2 FTS SELECT**

In `strategy.py`, v2 FTS SELECT around the `chunk_v2.heading_path AS heading_path` field also select:

```sql
chunk_v2.local_heading_path AS local_heading_path,
```

- [ ] **Step 5: Update v2 hint and vector SELECTs**

Add the same field to v2 hint search and v2 vector search SELECTs.

- [ ] **Step 6: Update row hydration**

Where `RetrievedChunkCandidate(...)` is created from v2 rows, pass:

```python
local_heading_path=row["local_heading_path"],
```

For v1 candidate creation sites, pass nothing and rely on default `None`.

- [ ] **Step 7: Run retrieval tests**

Run:

```bash
cd backend
../.conda/knowledge-steward/bin/python -m unittest tests.test_retrieval_strategy_adapter tests.test_retrieval_fts -v
```

Expected: PASS.

- [ ] **Step 8: Commit**

```bash
git add backend/app/contracts/workflow.py backend/app/retrieval/strategy.py backend/app/retrieval/sqlite_fts.py backend/tests/test_retrieval_strategy_adapter.py backend/tests/test_retrieval_fts.py
git commit -m "feat: return local heading from v2 retrieval"
```

---

## Task 8: Update Metrics, Context Assembly, Render, and Tools

**Files:**
- Modify: `backend/app/benchmark/ask_retrieval_metrics.py`
- Modify: `backend/app/context/assembly.py`
- Modify: `backend/app/context/render.py`
- Modify: `backend/app/tools/ask_tools.py`
- Modify: `backend/app/tools/backlinks.py`
- Tests: `backend/tests/test_ask_retrieval_metrics.py`, `backend/tests/test_context_assembly.py`, `backend/tests/test_context_render.py`, `backend/tests/test_ask_tools.py`, `backend/tests/test_ask_workflow.py`

- [ ] **Step 1: Write failing metric test**

In `test_ask_retrieval_metrics.py`, create a candidate with:

```python
heading_path="Parent > First"
local_heading_path="Parent > Second"
```

and a locator for `"Parent > Second"`. Assert `candidate_matches_locator(...)` returns true when text contains the excerpt anchor.

- [ ] **Step 2: Write failing render/context/tool tests**

Add tests:

- context assembly evidence preserves `local_heading_path`;
- render prompt emits `heading_path: <local>` and not the section heading when local exists;
- ask tool / backlinks output dictionary keeps key `heading_path` but value is local heading.

- [ ] **Step 3: Run tests and verify failure**

Run:

```bash
cd backend
../.conda/knowledge-steward/bin/python -m unittest tests.test_ask_retrieval_metrics tests.test_context_assembly tests.test_context_render tests.test_ask_tools -v
```

Expected: FAIL until fallback is implemented.

- [ ] **Step 4: Add helper where useful**

Prefer a tiny local helper in each module or one shared helper only if there is already an appropriate shared location:

```python
def _effective_heading_path(local_heading_path: str | None, heading_path: str | None) -> str | None:
    return local_heading_path or heading_path
```

Do not add a broad abstraction if only one line is needed.

- [ ] **Step 5: Update metrics**

In `candidate_matches_locator`, compare `locator.heading_path` to `candidate.local_heading_path or candidate.heading_path`.

- [ ] **Step 6: Update context assembly**

When constructing `ContextEvidenceItem`, pass:

```python
local_heading_path=candidate.local_heading_path
```

When filling `ContextExpansionTrace`, include `selected_local_heading_path` if that field was added in Task 7.

- [ ] **Step 7: Update render**

Render heading metadata with:

```python
heading_path = item.local_heading_path or item.heading_path or item.source_path
```

Do not render both section and local heading.

- [ ] **Step 8: Update tools**

In `ask_tools.py` and `backlinks.py`, outgoing `heading_path` values use `candidate.local_heading_path or candidate.heading_path`.

- [ ] **Step 9: Run targeted tests**

Run:

```bash
cd backend
../.conda/knowledge-steward/bin/python -m unittest tests.test_ask_retrieval_metrics tests.test_context_assembly tests.test_context_render tests.test_ask_tools tests.test_ask_workflow -v
```

Expected: PASS.

- [ ] **Step 10: Commit**

```bash
git add backend/app/benchmark/ask_retrieval_metrics.py backend/app/context/assembly.py backend/app/context/render.py backend/app/tools/ask_tools.py backend/app/tools/backlinks.py backend/tests/test_ask_retrieval_metrics.py backend/tests/test_context_assembly.py backend/tests/test_context_render.py backend/tests/test_ask_tools.py backend/tests/test_ask_workflow.py
git commit -m "feat: use local heading in v2 consumers"
```

---

## Task 9: Integration Verification and Benchmark Smoke

**Files:**
- Modify tests only if integration gaps are found.
- Optional artifact: `eval/results/task-074-*.json` only if benchmark is rerun and the result should be versioned.

- [ ] **Step 1: Run indexing/retrieval/context target suite**

Run:

```bash
cd backend
../.conda/knowledge-steward/bin/python -m unittest \
  tests.test_indexing_parser \
  tests.test_indexing_store \
  tests.test_indexing_ingest \
  tests.test_retrieval_strategy_adapter \
  tests.test_ask_retrieval_metrics \
  tests.test_context_assembly \
  tests.test_context_render \
  tests.test_ask_tools \
  tests.test_ask_workflow \
  -v
```

Expected: PASS.

- [ ] **Step 2: Run full backend suite**

Run:

```bash
cd backend
../.conda/knowledge-steward/bin/python -m unittest discover -s tests
```

Expected: all tests pass.

- [ ] **Step 3: Run diff check**

Run:

```bash
git diff --check
```

Expected: no output.

- [ ] **Step 4: Optional retrieval benchmark smoke**

If local benchmark prerequisites are available, run the existing TASK-074 retrieval benchmark path from the spec/queue:

```bash
cd backend
KS_LOCAL_EMBEDDING_MODEL=bge-m3:latest ../.conda/knowledge-steward/bin/python -m app.indexing.ingest --build-v2-index
cd ..
KS_LOCAL_EMBEDDING_MODEL=bge-m3:latest ./.conda/knowledge-steward/bin/python eval/benchmark/run_retrieval_benchmark.py \
  --compare-strategies \
  --output eval/results/task-074-retrieval-ab-20260502-bge-m3-local-heading.json
```

Expected:

- v2 `hybrid_rrf evidence Recall@10 >= 0.9737`;
- v2 `LocatorExact@10 >= 0.95`;
- v1 key metrics drift `<= 0.005`.

If exact provider/index prerequisites are not available, document that the benchmark was not rerun and rely on unit/integration tests.

- [ ] **Step 5: Commit final code/test adjustments if any**

```bash
git status --short
git add backend/app/indexing/models.py backend/app/indexing/parser.py backend/app/indexing/store.py backend/app/contracts/workflow.py backend/app/retrieval/strategy.py backend/app/benchmark/ask_retrieval_metrics.py backend/app/context/assembly.py backend/app/context/render.py backend/app/tools/ask_tools.py backend/app/tools/backlinks.py backend/tests/test_indexing_parser.py backend/tests/test_indexing_store.py backend/tests/test_indexing_ingest.py backend/tests/test_retrieval_strategy_adapter.py backend/tests/test_retrieval_fts.py backend/tests/test_ask_retrieval_metrics.py backend/tests/test_context_assembly.py backend/tests/test_context_render.py backend/tests/test_ask_tools.py backend/tests/test_ask_workflow.py
git commit -m "test: verify v2 chunking metadata integration"
```

---

## Task 10: Governance Closeout

**Files:**
- Modify: `docs/TASK_QUEUE.md`
- Modify: `docs/CURRENT_STATE.md`
- Modify: `docs/SESSION_LOG.md`
- Modify if milestone-worthy: `docs/CHANGELOG.md`

- [ ] **Step 1: Update TASK_QUEUE**

Set `TASK-074`:

- `status`: `completed`;
- `session_id`: the `SES-YYYYMMDD-XX` assigned by project-session-governor at implementation start;
- notes: summarize schema `v10`, sizing defaults, pseudo-section, overlap, local-heading fallback, test results, and benchmark status.

- [ ] **Step 2: Update CURRENT_STATE**

Add recent completion entry and risk update:

- v2 indexing metadata is now precise for merged siblings;
- v2 chunking now has pseudo-section and overlap behavior;
- default strategy still remains `v1_heading` until explicit decision.

- [ ] **Step 3: Update SESSION_LOG**

Add a full handoff entry covering:

- target;
- completed content;
- not completed;
- key decisions;
- changed files;
- validation;
- scope drift;
- unresolved issues;
- new risks/technical debt;
- next best task;
- files to read next;
- likely follow-up questions.

- [ ] **Step 4: Update CHANGELOG if implementation lands**

Add a `v0.2.x` entry if the change is committed as a milestone.

- [ ] **Step 5: Verify docs**

Run:

```bash
git diff --check
git status --short
```

Expected: only intended doc files changed before commit.

- [ ] **Step 6: Commit docs**

```bash
git add docs/TASK_QUEUE.md docs/CURRENT_STATE.md docs/SESSION_LOG.md docs/CHANGELOG.md
git commit -m "docs: close task 074 session"
```

---

## Implementation Notes

- Do not modify or stage existing untracked `eval/results/task-073-*.json` unless the user explicitly asks.
- Do not change production default `retrieval_chunking_strategy`; it remains `v1_heading`.
- Do not implement token counting in this task.
- Do not split code blocks/tables with a Markdown AST parser yet; oversized blocks can be character-window split.
- Rebuild v2 index after schema `v10`; old v2 rows should not be trusted for new metadata.
- Keep commits small and test-driven. Each task should end with a passing targeted test command before commit.
