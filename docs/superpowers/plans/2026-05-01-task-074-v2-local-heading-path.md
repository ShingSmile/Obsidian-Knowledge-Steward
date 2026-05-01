# TASK-074: v2 Local Heading Path Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make v2 chunk-level heading metadata honest about where each chunk's evidence actually lives after sibling-section merge, with v1 fully untouched.

**Architecture:** Add `SectionChunkV2.local_heading_path` and `SectionV2.member_heading_paths`. Derive `local_heading_path` deterministically inside the parser by tagging each `_TextBlock` with the source `_HeadingBlock`'s heading_path. All downstream consumers (retrieval, metric, assembly, render, tools) read `local_heading_path or heading_path` so v1 stays unchanged via fallback.

**Tech Stack:** Python 3.11, pydantic v2, SQLite FTS5, `unittest`, `pytest` (only for selective runs).

**Spec:** [/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/superpowers/specs/2026-05-01-task-074-v2-local-heading-path-design.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/superpowers/specs/2026-05-01-task-074-v2-local-heading-path-design.md)

---

## File Map

**Models / contracts:**
- Modify: `backend/app/indexing/models.py` — add `SectionV2.member_heading_paths`, `SectionChunkV2.local_heading_path`.
- Modify: `backend/app/contracts/workflow.py` — add `local_heading_path` to `RetrievedChunkCandidate` and `ContextEvidenceItem`.

**Parser:**
- Modify: `backend/app/indexing/parser.py` — `_TextBlock` adds `source_heading_path`; `_section_from_group` populates `member_heading_paths`; `_split_section_text_blocks` takes source blocks and tags each text block; `_chunk_from_text_blocks` derives `local_heading_path`.

**Storage:**
- Modify: `backend/app/indexing/store.py` — bump `SCHEMA_VERSION` to `10`; add migration entry; extend `SectionV2Record` / `ChunkV2Record` and their builders; update `replace_v2_index_for_note` INSERT statements; update `CHUNK_FTS_V2_POPULATE_SQL`.

**Retrieval:**
- Modify: `backend/app/retrieval/sqlite_fts.py` — v2 FTS / vector / hybrid SELECTs add `local_heading_path` and populate it on `RetrievedChunkCandidate`.

**Benchmark / metric:**
- Modify: `backend/app/benchmark/ask_retrieval_metrics.py` — `candidate_matches_locator` uses `local_heading_path or heading_path`.

**Assembly / render:**
- Modify: `backend/app/context/assembly.py` — thread `local_heading_path` into `ContextEvidenceItem`.
- Modify: `backend/app/context/render.py:60` — render prompt uses `local_heading_path or heading_path or source_path`.

**Tools:**
- Modify: `backend/app/tools/ask_tools.py:43` and `:262` — outgoing `heading_path` value uses `local_heading_path or heading_path`.
- Modify: `backend/app/tools/backlinks.py` — same fallback for v2 backlinks.

**Tests:**
- Modify: `backend/tests/test_indexing_parser.py` — five new test cases.
- Modify: `backend/tests/test_indexing_store.py` — v9→v10 migration + record/builder roundtrip.
- Modify: `backend/tests/test_retrieval_fts.py` and/or v2 retrieval tests — assert `local_heading_path` returned.
- Modify: `backend/tests/test_ask_retrieval_metrics.py` — three new metric cases.
- Modify: `backend/tests/test_context_assembly.py` — assert `local_heading_path` threading.
- Modify: `backend/tests/test_ask_workflow.py` — assert grounded prompt uses local heading.
- Modify: `backend/tests/test_ask_tools.py` — assert v2 tool return uses local heading.

**Docs:**
- Modify: `docs/CURRENT_STATE.md`, `docs/CHANGELOG.md`, `docs/TASK_QUEUE.md`, `docs/SESSION_LOG.md`.

---

## Task 1: Add model fields (data only)

**Files:**
- Modify: `backend/app/indexing/models.py`
- Modify: `backend/app/indexing/parser.py` (only `_TextBlock` dataclass)

- [ ] **Step 1: Add `member_heading_paths` to `SectionV2`**

In `backend/app/indexing/models.py`, change `SectionV2` (currently lines 31-43):

```python
class SectionV2(BaseModel):
    section_id: str
    chunking_strategy: str = "v2_section_chunk"
    heading_path: str | None = None
    parent_heading_path: str | None = None
    parent_section_id: str | None = None
    heading_level: int | None = None
    start_line: int
    end_line: int
    text: str
    char_count: int
    source_block_count: int = 1
    is_oversized: bool = False
    member_heading_paths: list[str] = Field(default_factory=list)
```

- [ ] **Step 2: Add `local_heading_path` to `SectionChunkV2`**

In the same file, change `SectionChunkV2` (currently lines 46-57):

```python
class SectionChunkV2(BaseModel):
    chunk_id: str
    section_id: str
    chunking_strategy: str = "v2_section_chunk"
    heading_path: str | None = None
    local_heading_path: str | None = None
    start_line: int
    end_line: int
    text: str
    char_count: int
    task_count: int = 0
    wikilinks: list[str] = Field(default_factory=list)
    is_oversized: bool = False
```

- [ ] **Step 3: Add `source_heading_path` to `_TextBlock`**

In `backend/app/indexing/parser.py`, change `_TextBlock` (currently lines 37-41):

```python
@dataclass(frozen=True)
class _TextBlock:
    start_line: int
    end_line: int
    text: str
    source_heading_path: str | None = None
```

- [ ] **Step 4: Run existing parser suite to confirm no regression**

Run: `cd backend && python -m unittest tests.test_indexing_parser -v`

Expected: PASS (existing tests do not yet exercise the new fields; defaults make them transparent).

- [ ] **Step 5: Commit**

```bash
git add backend/app/indexing/models.py backend/app/indexing/parser.py
git commit -m "feat: add member_heading_paths and local_heading_path data fields"
```

---

## Task 2: Parser implements `member_heading_paths`

**Files:**
- Modify: `backend/app/indexing/parser.py:292-329` (`_section_from_group`)
- Test: `backend/tests/test_indexing_parser.py`

- [ ] **Step 1: Write failing tests**

Append to `backend/tests/test_indexing_parser.py` inside `IndexingParserTests`:

```python
def test_section_v2_member_heading_paths_no_merge(self) -> None:
    markdown = """# Project

## Login

This login section has enough body text so it does not get merged with siblings.
It must stay above the section_min_chars threshold to remain its own section.
"""
    with tempfile.TemporaryDirectory() as temp_dir:
        note_path = Path(temp_dir) / "Project.md"
        note_path.write_text(markdown, encoding="utf-8")
        parsed_note = parse_markdown_note(
            note_path,
            section_chunking_config=SectionChunkingConfig(
                section_min_chars=20,
                section_max_chars=240,
                chunk_min_chars=30,
                chunk_max_chars=80,
            ),
        )
    login_section = next(
        section
        for section in parsed_note.sections_v2
        if section.heading_path == "Project > Login"
    )
    self.assertEqual(login_section.member_heading_paths, ["Project > Login"])

def test_section_v2_member_heading_paths_three_way_merge(self) -> None:
    markdown = """# Project

## Flow

### A

short a body

### B

short b body

### C

short c body
"""
    with tempfile.TemporaryDirectory() as temp_dir:
        note_path = Path(temp_dir) / "Flow.md"
        note_path.write_text(markdown, encoding="utf-8")
        parsed_note = parse_markdown_note(
            note_path,
            section_chunking_config=SectionChunkingConfig(
                section_min_chars=400,
                section_max_chars=1800,
                chunk_min_chars=120,
                chunk_max_chars=500,
            ),
        )
    merged = [
        section
        for section in parsed_note.sections_v2
        if section.heading_path == "Project > Flow > A"
    ]
    self.assertEqual(len(merged), 1)
    self.assertEqual(
        merged[0].member_heading_paths,
        [
            "Project > Flow > A",
            "Project > Flow > B",
            "Project > Flow > C",
        ],
    )

def test_section_v2_member_heading_paths_preamble_section(self) -> None:
    markdown = """Just a preamble paragraph before any heading.

# Project

## Login

login body text long enough not to merge with anything else.
"""
    with tempfile.TemporaryDirectory() as temp_dir:
        note_path = Path(temp_dir) / "Project.md"
        note_path.write_text(markdown, encoding="utf-8")
        parsed_note = parse_markdown_note(
            note_path,
            section_chunking_config=SectionChunkingConfig(
                section_min_chars=20,
                section_max_chars=240,
                chunk_min_chars=30,
                chunk_max_chars=80,
            ),
        )
    preamble_sections = [
        section for section in parsed_note.sections_v2 if section.heading_path is None
    ]
    self.assertEqual(len(preamble_sections), 1)
    self.assertEqual(preamble_sections[0].member_heading_paths, [])
```

- [ ] **Step 2: Run tests to confirm they fail**

Run: `cd backend && python -m unittest tests.test_indexing_parser.IndexingParserTests.test_section_v2_member_heading_paths_three_way_merge -v`

Expected: FAIL with `AssertionError: [] != ['Project > Flow > A', 'Project > Flow > B', 'Project > Flow > C']`.

- [ ] **Step 3: Implement `member_heading_paths` population**

In `backend/app/indexing/parser.py`, modify `_section_from_group` (currently lines 292-329) to populate the new field. Replace the `return SectionV2(...)` block (lines 316-329):

```python
    member_heading_paths = (
        [block.heading_path for block in blocks]
        if first_block.heading_path is not None
        else []
    )
    return SectionV2(
        section_id=section_id,
        chunking_strategy=V2_CHUNKING_STRATEGY,
        heading_path=first_block.heading_path,
        parent_heading_path=first_block.parent_heading_path,
        parent_section_id=parent_id_by_heading_path.get(first_block.parent_heading_path or ""),
        heading_level=first_block.heading_level,
        start_line=start_line,
        end_line=end_line,
        text=text,
        char_count=len(text),
        source_block_count=len(blocks),
        is_oversized=len(text) > config.section_max_chars,
        member_heading_paths=member_heading_paths,
    )
```

- [ ] **Step 4: Run new tests to confirm pass**

Run: `cd backend && python -m unittest tests.test_indexing_parser -v`

Expected: PASS for all three new `member_heading_paths` tests.

- [ ] **Step 5: Commit**

```bash
git add backend/app/indexing/parser.py backend/tests/test_indexing_parser.py
git commit -m "feat: populate SectionV2.member_heading_paths in parser"
```

---

## Task 3: Parser implements `local_heading_path`

**Files:**
- Modify: `backend/app/indexing/parser.py:178-193` (`_build_v2_sections_and_chunks`), `:336-387` (`_build_chunks_for_section`), `:390-421` (`_split_section_text_blocks`), `:432-465` (`_chunk_from_text_blocks`)
- Test: `backend/tests/test_indexing_parser.py`

- [ ] **Step 1: Write failing tests covering merge and edge cases**

Append to `backend/tests/test_indexing_parser.py`:

```python
def test_section_chunk_v2_local_heading_path_no_merge(self) -> None:
    markdown = """# Project

## Login

This login section has enough body text so it does not get merged with siblings.
It must stay above the section_min_chars threshold to remain its own section.
"""
    with tempfile.TemporaryDirectory() as temp_dir:
        note_path = Path(temp_dir) / "Project.md"
        note_path.write_text(markdown, encoding="utf-8")
        parsed_note = parse_markdown_note(
            note_path,
            section_chunking_config=SectionChunkingConfig(
                section_min_chars=20,
                section_max_chars=240,
                chunk_min_chars=30,
                chunk_max_chars=80,
            ),
        )
    login_chunks = [
        chunk
        for chunk in parsed_note.chunks_v2
        if chunk.heading_path == "Project > Login"
    ]
    self.assertGreaterEqual(len(login_chunks), 1)
    for chunk in login_chunks:
        self.assertEqual(chunk.local_heading_path, "Project > Login")

def test_section_chunk_v2_local_heading_path_after_merge(self) -> None:
    markdown = """# Project

## Flow

### A

short a body

### B

target evidence sentence in section B
"""
    with tempfile.TemporaryDirectory() as temp_dir:
        note_path = Path(temp_dir) / "Flow.md"
        note_path.write_text(markdown, encoding="utf-8")
        parsed_note = parse_markdown_note(
            note_path,
            section_chunking_config=SectionChunkingConfig(
                section_min_chars=400,
                section_max_chars=1800,
                chunk_min_chars=120,
                chunk_max_chars=500,
            ),
        )
    merged_section = next(
        section
        for section in parsed_note.sections_v2
        if section.heading_path == "Project > Flow > A"
        and "target evidence" in section.text
    )
    chunks = [
        chunk
        for chunk in parsed_note.chunks_v2
        if chunk.section_id == merged_section.section_id
    ]
    self.assertGreaterEqual(len(chunks), 1)
    chunk = chunks[0]
    self.assertEqual(chunk.heading_path, "Project > Flow > A")
    self.assertEqual(chunk.local_heading_path, "Project > Flow > A")
    self.assertIn("target evidence", chunk.text)
    # Build a chunk where the first non-empty line is in the second sibling by
    # arranging for the merged chunk text to start on the "### B" line.
    self.assertEqual(merged_section.member_heading_paths,
                     ["Project > Flow > A", "Project > Flow > B"])

def test_section_chunk_v2_local_heading_path_anchor_in_second_sibling(self) -> None:
    markdown = """# Project

## Flow

### A

短的入库正文，凑不到合并阈值。

### B

target sentence about flow B with sufficient length to be its own paragraph after split.
"""
    with tempfile.TemporaryDirectory() as temp_dir:
        note_path = Path(temp_dir) / "Flow.md"
        note_path.write_text(markdown, encoding="utf-8")
        parsed_note = parse_markdown_note(
            note_path,
            section_chunking_config=SectionChunkingConfig(
                section_min_chars=400,
                section_max_chars=1800,
                chunk_min_chars=20,
                chunk_max_chars=80,
            ),
        )
    chunks = [
        chunk
        for chunk in parsed_note.chunks_v2
        if "target sentence about flow B" in chunk.text
    ]
    self.assertEqual(len(chunks), 1)
    chunk = chunks[0]
    self.assertEqual(chunk.heading_path, "Project > Flow > A")
    self.assertEqual(chunk.local_heading_path, "Project > Flow > B")

def test_section_chunk_v2_local_heading_path_preamble(self) -> None:
    markdown = """Preamble paragraph with no heading.

Another preamble paragraph.

# Project

## Login

login body long enough not to merge.
"""
    with tempfile.TemporaryDirectory() as temp_dir:
        note_path = Path(temp_dir) / "Project.md"
        note_path.write_text(markdown, encoding="utf-8")
        parsed_note = parse_markdown_note(
            note_path,
            section_chunking_config=SectionChunkingConfig(
                section_min_chars=20,
                section_max_chars=240,
                chunk_min_chars=30,
                chunk_max_chars=80,
            ),
        )
    preamble_chunks = [
        chunk for chunk in parsed_note.chunks_v2 if chunk.heading_path is None
    ]
    self.assertGreaterEqual(len(preamble_chunks), 1)
    for chunk in preamble_chunks:
        self.assertIsNone(chunk.local_heading_path)

def test_section_chunk_v2_local_heading_path_heading_prefix_oversized(self) -> None:
    big_paragraph = "x" * 600
    markdown = f"""# Project

## Flow

### A

{big_paragraph}
"""
    with tempfile.TemporaryDirectory() as temp_dir:
        note_path = Path(temp_dir) / "Big.md"
        note_path.write_text(markdown, encoding="utf-8")
        parsed_note = parse_markdown_note(
            note_path,
            section_chunking_config=SectionChunkingConfig(
                section_min_chars=20,
                section_max_chars=200,
                chunk_min_chars=30,
                chunk_max_chars=200,
            ),
        )
    oversized_chunks = [
        chunk for chunk in parsed_note.chunks_v2 if chunk.is_oversized
    ]
    self.assertGreaterEqual(len(oversized_chunks), 1)
    for chunk in oversized_chunks:
        self.assertEqual(chunk.local_heading_path, "Project > Flow > A")
```

- [ ] **Step 2: Run new tests to confirm they fail**

Run: `cd backend && python -m unittest tests.test_indexing_parser.IndexingParserTests.test_section_chunk_v2_local_heading_path_anchor_in_second_sibling -v`

Expected: FAIL — `local_heading_path` is `None` (default) instead of `"Project > Flow > B"`.

- [ ] **Step 3: Refactor `_build_v2_sections_and_chunks` to thread source blocks**

In `backend/app/indexing/parser.py`, replace `_build_v2_sections_and_chunks` (currently lines 178-193):

```python
def _build_v2_sections_and_chunks(
    *,
    note_path: Path,
    lines: list[str],
    config: SectionChunkingConfig,
) -> tuple[list[SectionV2], list[SectionChunkV2]]:
    heading_blocks = _extract_heading_blocks(lines)
    sections, source_blocks_per_section = _build_sections_from_blocks(
        note_path=note_path,
        heading_blocks=heading_blocks,
        config=config,
    )
    chunks: list[SectionChunkV2] = []
    for section, source_blocks in zip(sections, source_blocks_per_section):
        chunks.extend(
            _build_chunks_for_section(
                note_path=note_path,
                section=section,
                source_blocks=source_blocks,
                config=config,
            )
        )
    return sections, chunks
```

- [ ] **Step 4: Refactor `_build_sections_from_blocks` to also return per-section block lists**

Replace the function (currently lines 244-280):

```python
def _build_sections_from_blocks(
    *,
    note_path: Path,
    heading_blocks: list[_HeadingBlock],
    config: SectionChunkingConfig,
) -> tuple[list[SectionV2], list[list[_HeadingBlock]]]:
    sections: list[SectionV2] = []
    source_blocks_per_section: list[list[_HeadingBlock]] = []
    parent_id_by_heading_path: dict[str, str] = {}
    pending_group: list[_HeadingBlock] = []

    def flush_group() -> None:
        nonlocal pending_group
        if not pending_group:
            return
        section = _section_from_group(
            note_path=note_path,
            blocks=pending_group,
            parent_id_by_heading_path=parent_id_by_heading_path,
            config=config,
        )
        sections.append(section)
        source_blocks_per_section.append(list(pending_group))
        if section.heading_path and section.heading_path not in parent_id_by_heading_path:
            parent_id_by_heading_path[section.heading_path] = section.section_id
        pending_group = []

    for block in heading_blocks:
        if (
            pending_group
            and _group_char_count(pending_group) < config.section_min_chars
            and _can_merge_section_block(pending_group[0], block)
        ):
            pending_group.append(block)
            continue
        flush_group()
        pending_group = [block]
    flush_group()
    return sections, source_blocks_per_section
```

- [ ] **Step 5: Refactor `_build_chunks_for_section` to accept and pass `source_blocks`**

Replace the function (currently lines 336-387):

```python
def _build_chunks_for_section(
    *,
    note_path: Path,
    section: SectionV2,
    source_blocks: list[_HeadingBlock],
    config: SectionChunkingConfig,
) -> list[SectionChunkV2]:
    text_blocks = _split_section_text_blocks(section, source_blocks)
    chunks: list[SectionChunkV2] = []
    pending_blocks: list[_TextBlock] = []

    def flush_pending(*, is_oversized: bool = False) -> None:
        nonlocal pending_blocks
        if not pending_blocks:
            return
        chunks.append(
            _chunk_from_text_blocks(
                note_path=note_path,
                section=section,
                blocks=pending_blocks,
                ordinal=len(chunks),
                is_oversized=is_oversized,
            )
        )
        pending_blocks = []

    for block in text_blocks:
        if len(block.text) > config.chunk_max_chars:
            if pending_blocks and _blocks_are_heading_prefix(pending_blocks):
                pending_blocks.append(block)
                flush_pending(is_oversized=True)
            else:
                flush_pending()
                pending_blocks = [block]
                flush_pending(is_oversized=True)
            continue

        pending_char_count = _text_blocks_char_count(pending_blocks)
        if pending_blocks and pending_char_count >= config.chunk_min_chars:
            flush_pending()
            pending_blocks = [block]
            continue

        candidate_char_count = pending_char_count + len(block.text) + (2 if pending_blocks else 0)
        if not pending_blocks or candidate_char_count <= config.chunk_max_chars:
            pending_blocks.append(block)
            continue

        flush_pending()
        pending_blocks = [block]

    flush_pending()
    return chunks
```

- [ ] **Step 6: Refactor `_split_section_text_blocks` to tag `source_heading_path`**

Replace the function (currently lines 390-421):

```python
def _split_section_text_blocks(
    section: SectionV2,
    source_blocks: list[_HeadingBlock],
) -> list[_TextBlock]:
    blocks: list[_TextBlock] = []
    pending_lines: list[str] = []
    pending_start_line: int | None = None
    in_list_block = False

    def flush(end_line: int) -> None:
        nonlocal pending_lines, pending_start_line, in_list_block
        text = "\n".join(pending_lines).strip()
        if text and pending_start_line is not None:
            blocks.append(
                _TextBlock(
                    start_line=pending_start_line,
                    end_line=end_line,
                    text=text,
                    source_heading_path=_lookup_source_heading_path(
                        pending_start_line, source_blocks
                    ),
                )
            )
        pending_lines = []
        pending_start_line = None
        in_list_block = False

    for offset, line in enumerate(section.text.splitlines(), start=0):
        line_no = section.start_line + offset
        if not line.strip():
            flush(line_no - 1)
            continue

        is_list_item = bool(LIST_ITEM_RE.match(line))
        if pending_lines and in_list_block != is_list_item:
            flush(line_no - 1)

        if pending_start_line is None:
            pending_start_line = line_no
        pending_lines.append(line)
        in_list_block = is_list_item

    flush(section.end_line)
    return blocks


def _lookup_source_heading_path(
    line_no: int,
    source_blocks: list[_HeadingBlock],
) -> str | None:
    for block in source_blocks:
        if block.start_line <= line_no <= block.end_line:
            return block.heading_path
    return None
```

- [ ] **Step 7: Update `_chunk_from_text_blocks` to compute `local_heading_path`**

Replace the function (currently lines 432-465):

```python
def _chunk_from_text_blocks(
    *,
    note_path: Path,
    section: SectionV2,
    blocks: list[_TextBlock],
    ordinal: int,
    is_oversized: bool,
) -> SectionChunkV2:
    text = "\n\n".join(block.text for block in blocks).strip()
    chunk_id = "chunkv2_" + _short_hash(
        ":".join(
            [
                str(note_path),
                section.section_id,
                str(ordinal),
                str(blocks[0].start_line),
                str(blocks[-1].end_line),
                _short_hash(text)[:12],
            ]
        )
    )
    local_heading_path = blocks[0].source_heading_path
    if local_heading_path is None:
        local_heading_path = section.heading_path
    return SectionChunkV2(
        chunk_id=chunk_id,
        section_id=section.section_id,
        chunking_strategy=V2_CHUNKING_STRATEGY,
        heading_path=section.heading_path,
        local_heading_path=local_heading_path,
        start_line=blocks[0].start_line,
        end_line=blocks[-1].end_line,
        text=text,
        char_count=len(text),
        task_count=len(TASK_RE.findall(text)),
        wikilinks=_normalize_wikilinks(text),
        is_oversized=is_oversized,
    )
```

- [ ] **Step 8: Run all new parser tests to confirm pass**

Run: `cd backend && python -m unittest tests.test_indexing_parser -v`

Expected: PASS for all five new `local_heading_path` tests plus the three `member_heading_paths` tests from Task 2.

- [ ] **Step 9: Run full parser suite**

Run: `cd backend && python -m unittest tests.test_indexing_parser -v`

Expected: PASS for the entire file (no regressions in pre-existing v2 tests).

- [ ] **Step 10: Commit**

```bash
git add backend/app/indexing/parser.py backend/tests/test_indexing_parser.py
git commit -m "feat: derive local_heading_path on v2 chunks"
```

---

## Task 4: Storage records, builders, and INSERT statements

**Files:**
- Modify: `backend/app/indexing/store.py:49-70` (`CHUNK_FTS_V2_POPULATE_SQL`), `:180-251` (records), `:1188-1235` (builders), `:1417-1533` (`replace_v2_index_for_note`)
- Test: `backend/tests/test_indexing_store.py`

- [ ] **Step 1: Write failing test for record roundtrip**

Append to `backend/tests/test_indexing_store.py` (place near other v2 record tests):

```python
def test_section_v2_record_round_trips_member_heading_paths(self) -> None:
    from app.indexing.store import (
        SectionV2Record,
        ChunkV2Record,
    )

    section_record = SectionV2Record(
        section_id="section_test",
        note_id="note_test",
        section_ordinal=0,
        chunking_strategy="v2_section_chunk",
        heading_path="Project > Flow > A",
        parent_heading_path="Project > Flow",
        parent_section_id=None,
        heading_level=3,
        start_line=1,
        end_line=10,
        text="body",
        char_count=4,
        source_block_count=2,
        is_oversized=False,
        content_hash="abc",
        member_heading_paths=("Project > Flow > A", "Project > Flow > B"),
    )
    chunk_record = ChunkV2Record(
        chunk_id="chunkv2_test",
        section_id="section_test",
        note_id="note_test",
        chunk_ordinal=0,
        chunking_strategy="v2_section_chunk",
        heading_path="Project > Flow > A",
        local_heading_path="Project > Flow > B",
        start_line=1,
        end_line=10,
        text="body",
        char_count=4,
        content_hash="abc",
        task_count=0,
    )
    section_params = section_record.as_db_params()
    chunk_params = chunk_record.as_db_params()
    self.assertEqual(
        section_params["member_heading_paths_json"],
        '["Project > Flow > A", "Project > Flow > B"]',
    )
    self.assertEqual(chunk_params["local_heading_path"], "Project > Flow > B")
```

- [ ] **Step 2: Run test to confirm it fails**

Run: `cd backend && python -m unittest tests.test_indexing_store.IndexingStoreTests.test_section_v2_record_round_trips_member_heading_paths -v`

Expected: FAIL with `TypeError: __init__() got an unexpected keyword argument 'member_heading_paths'`.

- [ ] **Step 3: Extend `SectionV2Record`**

In `backend/app/indexing/store.py`, modify `SectionV2Record` (currently lines 180-215):

```python
@dataclass(frozen=True)
class SectionV2Record:
    section_id: str
    note_id: str
    section_ordinal: int
    chunking_strategy: str
    heading_path: str | None
    parent_heading_path: str | None
    parent_section_id: str | None
    heading_level: int | None
    start_line: int
    end_line: int
    text: str
    char_count: int
    source_block_count: int
    is_oversized: bool
    content_hash: str
    member_heading_paths: tuple[str, ...] = ()

    def as_db_params(self) -> dict[str, object]:
        return {
            "section_id": self.section_id,
            "note_id": self.note_id,
            "section_ordinal": self.section_ordinal,
            "chunking_strategy": self.chunking_strategy,
            "heading_path": self.heading_path,
            "parent_heading_path": self.parent_heading_path,
            "parent_section_id": self.parent_section_id,
            "heading_level": self.heading_level,
            "start_line": self.start_line,
            "end_line": self.end_line,
            "text": self.text,
            "char_count": self.char_count,
            "source_block_count": self.source_block_count,
            "is_oversized": int(self.is_oversized),
            "content_hash": self.content_hash,
            "member_heading_paths_json": json.dumps(
                list(self.member_heading_paths), ensure_ascii=False
            ),
        }
```

- [ ] **Step 4: Extend `ChunkV2Record`**

Modify `ChunkV2Record` (currently lines 218-251):

```python
@dataclass(frozen=True)
class ChunkV2Record:
    chunk_id: str
    section_id: str
    note_id: str
    chunk_ordinal: int
    chunking_strategy: str
    heading_path: str | None
    local_heading_path: str | None = None
    start_line: int = 0
    end_line: int = 0
    text: str = ""
    char_count: int = 0
    content_hash: str = ""
    task_count: int = 0
    out_links: tuple[str, ...] = ()
    is_oversized: bool = False

    def as_db_params(self) -> dict[str, object]:
        return {
            "chunk_id": self.chunk_id,
            "section_id": self.section_id,
            "note_id": self.note_id,
            "chunk_ordinal": self.chunk_ordinal,
            "chunking_strategy": self.chunking_strategy,
            "heading_path": self.heading_path,
            "local_heading_path": self.local_heading_path,
            "start_line": self.start_line,
            "end_line": self.end_line,
            "text": self.text,
            "char_count": self.char_count,
            "content_hash": self.content_hash,
            "task_count": self.task_count,
            "out_links_json": json.dumps(list(self.out_links), ensure_ascii=False),
            "is_oversized": int(self.is_oversized),
        }
```

Note: `local_heading_path` is the only new column on the chunk side; the field defaults are reordered so existing call sites continue to work positionally because all callers use keyword args (verify by running tests in Step 8).

- [ ] **Step 5: Update `build_section_v2_records` and `build_chunk_v2_records`**

Modify `build_section_v2_records` (lines 1188-1208):

```python
def build_section_v2_records(note_id: str, parsed_note: ParsedNote) -> list[SectionV2Record]:
    return [
        SectionV2Record(
            section_id=section.section_id,
            note_id=note_id,
            section_ordinal=ordinal,
            chunking_strategy=section.chunking_strategy,
            heading_path=section.heading_path,
            parent_heading_path=section.parent_heading_path,
            parent_section_id=section.parent_section_id,
            heading_level=section.heading_level,
            start_line=section.start_line,
            end_line=section.end_line,
            text=section.text,
            char_count=section.char_count,
            source_block_count=section.source_block_count,
            is_oversized=section.is_oversized,
            content_hash=_sha1_hexdigest(section.text),
            member_heading_paths=tuple(section.member_heading_paths),
        )
        for ordinal, section in enumerate(parsed_note.sections_v2)
    ]
```

Modify `build_chunk_v2_records` (lines 1211-1235):

```python
def build_chunk_v2_records(note_id: str, parsed_note: ParsedNote) -> list[ChunkV2Record]:
    next_ordinal_by_section_id: dict[str, int] = {}
    records: list[ChunkV2Record] = []
    for chunk in parsed_note.chunks_v2:
        chunk_ordinal = next_ordinal_by_section_id.get(chunk.section_id, 0)
        next_ordinal_by_section_id[chunk.section_id] = chunk_ordinal + 1
        records.append(
            ChunkV2Record(
                chunk_id=chunk.chunk_id,
                section_id=chunk.section_id,
                note_id=note_id,
                chunk_ordinal=chunk_ordinal,
                chunking_strategy=chunk.chunking_strategy,
                heading_path=chunk.heading_path,
                local_heading_path=chunk.local_heading_path,
                start_line=chunk.start_line,
                end_line=chunk.end_line,
                text=chunk.text,
                char_count=chunk.char_count,
                content_hash=_sha1_hexdigest(chunk.text),
                task_count=chunk.task_count,
                out_links=tuple(chunk.wikilinks),
                is_oversized=chunk.is_oversized,
            )
        )
    return records
```

- [ ] **Step 6: Update `replace_v2_index_for_note` INSERT statements**

In `backend/app/indexing/store.py`, modify the `INSERT INTO section_v2` block (currently lines 1456-1490) to include the new column:

```python
            INSERT INTO section_v2 (
                section_id,
                note_id,
                section_ordinal,
                chunking_strategy,
                heading_path,
                parent_heading_path,
                parent_section_id,
                heading_level,
                start_line,
                end_line,
                text,
                char_count,
                source_block_count,
                is_oversized,
                content_hash,
                member_heading_paths_json
            )
            VALUES (
                :section_id,
                :note_id,
                :section_ordinal,
                :chunking_strategy,
                :heading_path,
                :parent_heading_path,
                :parent_section_id,
                :heading_level,
                :start_line,
                :end_line,
                :text,
                :char_count,
                :source_block_count,
                :is_oversized,
                :content_hash,
                :member_heading_paths_json
            );
```

And modify the `INSERT INTO chunk_v2` block (currently lines 1497-1530):

```python
            INSERT INTO chunk_v2 (
                chunk_id,
                section_id,
                note_id,
                chunk_ordinal,
                chunking_strategy,
                heading_path,
                local_heading_path,
                start_line,
                end_line,
                text,
                char_count,
                content_hash,
                task_count,
                out_links_json,
                is_oversized
            )
            VALUES (
                :chunk_id,
                :section_id,
                :note_id,
                :chunk_ordinal,
                :chunking_strategy,
                :heading_path,
                :local_heading_path,
                :start_line,
                :end_line,
                :text,
                :char_count,
                :content_hash,
                :task_count,
                :out_links_json,
                :is_oversized
            );
```

- [ ] **Step 7: Update `CHUNK_FTS_V2_POPULATE_SQL`**

Replace the constant (currently lines 49-70):

```python
CHUNK_FTS_V2_POPULATE_SQL = """
INSERT INTO chunk_fts_v2 (
    chunk_id,
    section_id,
    note_id,
    path,
    title,
    heading_path,
    local_heading_path,
    text
)
SELECT
    chunk_v2.chunk_id,
    chunk_v2.section_id,
    chunk_v2.note_id,
    note.path,
    note.title,
    COALESCE(chunk_v2.heading_path, ''),
    COALESCE(chunk_v2.local_heading_path, ''),
    chunk_v2.text
FROM chunk_v2
INNER JOIN note ON note.note_id = chunk_v2.note_id
ORDER BY note.path ASC, chunk_v2.chunk_ordinal ASC;
"""
```

- [ ] **Step 8: Run record-level test plus existing store suite**

Run: `cd backend && python -m unittest tests.test_indexing_store -v`

Expected: PASS for the new record roundtrip test. Pre-existing tests will still fail because the schema migration isn't yet wired — that's Task 5.

- [ ] **Step 9: Commit**

```bash
git add backend/app/indexing/store.py backend/tests/test_indexing_store.py
git commit -m "feat: extend v2 records with member_heading_paths and local_heading_path"
```

---

## Task 5: Schema migration v9→v10

**Files:**
- Modify: `backend/app/indexing/store.py:26` (`SCHEMA_VERSION`), `:703-779` (existing v2 schema in v9 migration), `:1133` (`_MIGRATIONS` table)
- Test: `backend/tests/test_indexing_store.py`

- [ ] **Step 1: Write failing test for v10 migration**

Append to `backend/tests/test_indexing_store.py`:

```python
def test_schema_v10_adds_local_heading_and_member_paths_columns(self) -> None:
    import sqlite3
    from pathlib import Path
    import tempfile
    from app.indexing.store import initialize_index_db, SCHEMA_VERSION

    self.assertGreaterEqual(SCHEMA_VERSION, 10)
    with tempfile.TemporaryDirectory() as temp_dir:
        db_path = Path(temp_dir) / "v10.sqlite3"
        initialize_index_db(db_path)
        connection = sqlite3.connect(db_path)
        try:
            section_columns = {
                row[1] for row in connection.execute("PRAGMA table_info(section_v2);")
            }
            chunk_columns = {
                row[1] for row in connection.execute("PRAGMA table_info(chunk_v2);")
            }
            fts_columns = {
                row[1] for row in connection.execute("PRAGMA table_info(chunk_fts_v2);")
            }
            self.assertIn("member_heading_paths_json", section_columns)
            self.assertIn("local_heading_path", chunk_columns)
            self.assertIn("local_heading_path", fts_columns)
            current_version = connection.execute(
                "SELECT version FROM schema_version ORDER BY applied_at DESC LIMIT 1;"
            ).fetchone()[0]
            self.assertEqual(current_version, SCHEMA_VERSION)
        finally:
            connection.close()
```

- [ ] **Step 2: Run test to confirm it fails**

Run: `cd backend && python -m unittest tests.test_indexing_store.IndexingStoreTests.test_schema_v10_adds_local_heading_and_member_paths_columns -v`

Expected: FAIL with `AssertionError: 9 not greater than or equal to 10` or column missing.

- [ ] **Step 3: Bump `SCHEMA_VERSION`**

In `backend/app/indexing/store.py:26`, change `SCHEMA_VERSION = 9` to `SCHEMA_VERSION = 10`.

- [ ] **Step 4: Add v10 migration entry**

In the `_MIGRATIONS` dict (around line 1133), add a `10` entry alongside the existing version-keyed migrations. Locate where the migrations table is defined (e.g., `_MIGRATIONS: dict[int, str | Callable[[sqlite3.Connection], None]]`) and add:

```python
    10: """
    ALTER TABLE section_v2
        ADD COLUMN member_heading_paths_json TEXT NOT NULL DEFAULT '[]';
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
    """,
```

- [ ] **Step 5: Update v9 schema dump (for fresh-init databases)**

In `backend/app/indexing/store.py`, also update the v9 schema string so that fresh-initialized databases land with the new columns directly. Modify the `section_v2` `CREATE TABLE` block (currently around lines 674-701) to include `member_heading_paths_json TEXT NOT NULL DEFAULT '[]'`. Modify the `chunk_v2` block (lines 703-729) to include `local_heading_path TEXT`. Modify the `chunk_fts_v2` block (lines 731-740) to include `local_heading_path UNINDEXED`. Add the new index in the indexes block (lines 763-778):

```sql
    CREATE INDEX IF NOT EXISTS idx_chunk_v2_local_heading_path
        ON chunk_v2(local_heading_path);
```

These updates are needed because `initialize_index_db` runs all `_MIGRATIONS` entries from `current_version + 1` through `SCHEMA_VERSION`. For an empty DB the migration walks from `0`, so the v9 schema must already be self-consistent with v10 columns — otherwise the v10 ALTER would attempt to add a column to a table that does not yet exist when running v9.

Wait — re-check: `_MIGRATIONS[9]` runs first (creating tables without new columns), then `_MIGRATIONS[10]` runs (adding new columns via ALTER). Both work for empty DB. For DB upgraded from v9 to v10, only `_MIGRATIONS[10]` runs. Both paths land at the same final schema. **So Step 5 is only needed if you want to skip the ALTER on fresh DBs for cleanliness — it's optional.**

Skip Step 5 for now to keep migration rigor; revisit only if we want to consolidate later.

- [ ] **Step 6: Run migration test to confirm pass**

Run: `cd backend && python -m unittest tests.test_indexing_store.IndexingStoreTests.test_schema_v10_adds_local_heading_and_member_paths_columns -v`

Expected: PASS.

- [ ] **Step 7: Run full store test suite**

Run: `cd backend && python -m unittest tests.test_indexing_store -v`

Expected: PASS for all tests.

- [ ] **Step 8: Commit**

```bash
git add backend/app/indexing/store.py backend/tests/test_indexing_store.py
git commit -m "feat: add schema v10 migration for local_heading_path and member_heading_paths"
```

---

## Task 6: Contract — `RetrievedChunkCandidate` and `ContextEvidenceItem`

**Files:**
- Modify: `backend/app/contracts/workflow.py:17-29` (`ContextEvidenceItem`), `:268-293` (`RetrievedChunkCandidate`)

- [ ] **Step 1: Add `local_heading_path` to `RetrievedChunkCandidate`**

In `backend/app/contracts/workflow.py`, modify `RetrievedChunkCandidate` (currently lines 268-293) by adding the field right after `heading_path`:

```python
class RetrievedChunkCandidate(BaseModel):
    retrieval_source: str = "sqlite_fts"
    chunking_strategy: str = "v1_heading"
    chunk_id: str
    note_id: str
    path: str
    title: str
    heading_path: str | None = None
    local_heading_path: str | None = None
    note_type: str
    template_family: str
    daily_note_date: str | None = None
    source_mtime_ns: int
    start_line: int
    end_line: int
    score: float
    rank: int | None = None
    snippet: str
    text: str
    section_id: str | None = None
    section_start_line: int | None = None
    section_end_line: int | None = None
    section_text: str | None = None
    section_char_count: int | None = None
    section_is_oversized: bool | None = None
    chunk_char_count: int | None = None
    chunk_is_oversized: bool | None = None
```

- [ ] **Step 2: Add `local_heading_path` to `ContextEvidenceItem`**

Modify `ContextEvidenceItem` (currently lines 17-29):

```python
class ContextEvidenceItem(BaseModel):
    source_path: str
    chunk_id: str | None = None
    chunking_strategy: str = "v1_heading"
    expansion_mode: Literal["section", "chunk"] | None = None
    selected_section_id: str | None = None
    selected_chunk_id: str | None = None
    source_note_title: str | None = None
    heading_path: str | None = None
    local_heading_path: str | None = None
    position_hint: str | None = None
    text: str
    score: float | None = None
    source_kind: Literal["retrieval", "tool", "proposal", "digest"]
```

- [ ] **Step 3: Run existing tests to confirm no regression**

Run: `cd backend && python -m unittest tests.test_context_assembly tests.test_ask_workflow -v`

Expected: PASS (existing call sites use keyword args; new field defaults to `None`).

- [ ] **Step 4: Commit**

```bash
git add backend/app/contracts/workflow.py
git commit -m "feat: add local_heading_path to RetrievedChunkCandidate and ContextEvidenceItem"
```

---

## Task 7: Retrieval — v2 SELECTs propagate `local_heading_path`

**Files:**
- Modify: `backend/app/retrieval/sqlite_fts.py` (v2 paths only — search for `chunk_v2`)
- Test: `backend/tests/test_retrieval_fts.py` (or `test_retrieval_strategy_adapter.py` — match wherever v2 SELECT is currently exercised)

- [ ] **Step 1: Find all v2 SELECTs**

Run: `grep -nE "chunk_v2.heading_path|chunk_v2.text" backend/app/retrieval/sqlite_fts.py`

Expected: 2-4 hits identifying the v2 FTS, vector, and hybrid SELECT statements.

- [ ] **Step 2: Write failing test asserting v2 candidate carries `local_heading_path`**

Locate or create the v2 retrieval test that already builds a v2-indexed sample DB (search for an existing test that calls `build_section_v2_records` followed by a query against `RetrieveStrategy.V2_SECTION_CHUNK`). Add a new test:

```python
def test_v2_retrieval_returns_local_heading_path(self) -> None:
    # ARRANGE: build a v2-indexed sample DB where parser produces
    # local_heading_path != heading_path on a merged section.
    # Reuse whatever fixture currently builds the v2 sample DB in this file.
    sample_db = self._build_v2_sample_db_with_merged_section()  # adapt to existing helper
    candidates = run_v2_fts_query(
        sample_db,
        query_text="target evidence flow B",
        chunking_strategy="v2_section_chunk",
    )
    self.assertGreaterEqual(len(candidates), 1)
    matching = [
        candidate
        for candidate in candidates
        if "target evidence" in (candidate.text or "")
    ]
    self.assertGreaterEqual(len(matching), 1)
    self.assertIsNotNone(matching[0].local_heading_path)
    self.assertNotEqual(matching[0].local_heading_path, matching[0].heading_path)

def test_v1_retrieval_returns_none_local_heading_path(self) -> None:
    sample_db = self._build_v1_sample_db()  # adapt to existing helper
    candidates = run_v1_fts_query(
        sample_db,
        query_text="anything",
        chunking_strategy="v1_heading",
    )
    self.assertGreaterEqual(len(candidates), 1)
    for candidate in candidates:
        self.assertIsNone(candidate.local_heading_path)
```

If the test file does not have helpers `_build_v2_sample_db_with_merged_section` etc., add them by copying patterns from existing v2 retrieval tests; the key is producing rows where parser actually merges siblings.

- [ ] **Step 3: Run new tests to confirm they fail**

Run: `cd backend && python -m unittest tests.test_retrieval_fts -v`

Expected: FAIL — `local_heading_path` is `None` on v2 candidates because SELECT does not yet include it.

- [ ] **Step 4: Update v2 SELECT statements**

For each v2 SELECT in `backend/app/retrieval/sqlite_fts.py` that currently selects `chunk_v2.heading_path AS heading_path`, also select `chunk_v2.local_heading_path AS local_heading_path`. Each SELECT in the file follows roughly this shape — match the column ordering to the existing structure, then thread the new field into the `RetrievedChunkCandidate(...)` constructor near where `heading_path=row["heading_path"]` is assigned.

Pseudo-diff for one site:

```python
# was:
chunk.heading_path AS heading_path,

# becomes:
chunk_v2.heading_path AS heading_path,
chunk_v2.local_heading_path AS local_heading_path,
```

And in the candidate constructor:

```python
RetrievedChunkCandidate(
    ...
    heading_path=row["heading_path"] or None,
    local_heading_path=row["local_heading_path"] or None,
    ...
)
```

The `or None` handles SQLite returning empty string for NULLs in some FTS code paths; keep the convention consistent with how `heading_path` is currently coerced (check the file).

For v1 paths (selecting from `chunk` not `chunk_v2`), set `local_heading_path=None` explicitly when constructing the candidate, so the field is always present.

- [ ] **Step 5: Run new tests to confirm pass**

Run: `cd backend && python -m unittest tests.test_retrieval_fts tests.test_retrieval_hybrid tests.test_retrieval_vector tests.test_retrieval_strategy_adapter -v`

Expected: PASS.

- [ ] **Step 6: Commit**

```bash
git add backend/app/retrieval/sqlite_fts.py backend/tests/test_retrieval_fts.py
git commit -m "feat: propagate local_heading_path through v2 retrieval"
```

---

## Task 8: Metric — `candidate_matches_locator` fallback

**Files:**
- Modify: `backend/app/benchmark/ask_retrieval_metrics.py:32-40`
- Test: `backend/tests/test_ask_retrieval_metrics.py`

- [ ] **Step 1: Write three failing tests**

Append to `backend/tests/test_ask_retrieval_metrics.py`:

```python
def test_candidate_matches_locator_v1_fallback_via_heading_path(self) -> None:
    locator = AskBenchmarkLocator(
        note_path="notes/Project.md",
        heading_path="Project > Login",
        excerpt_anchor="login evidence",
    )
    candidate = _make_candidate(
        path="notes/Project.md",
        heading_path="Project > Login",
        local_heading_path=None,  # v1 chunk has no local_heading_path
        text="Project > Login\nlogin evidence body",
    )
    self.assertTrue(candidate_matches_locator(candidate, locator))

def test_candidate_matches_locator_v2_uses_local_heading_path(self) -> None:
    locator = AskBenchmarkLocator(
        note_path="notes/Flow.md",
        heading_path="Project > Flow > B",
        excerpt_anchor="flow B evidence",
    )
    candidate = _make_candidate(
        path="notes/Flow.md",
        heading_path="Project > Flow > A",
        local_heading_path="Project > Flow > B",
        text="### B\nflow B evidence",
    )
    self.assertTrue(candidate_matches_locator(candidate, locator))

def test_candidate_matches_locator_v2_rejects_section_first_heading_only(self) -> None:
    """Regression target: locator points at sibling B; candidate text contains
    sibling B evidence but local_heading_path is also B. We assert that a
    candidate whose local_heading_path is sibling A no longer matches a locator
    pointing at sibling B even when the excerpt anchor is in the text."""
    locator = AskBenchmarkLocator(
        note_path="notes/Flow.md",
        heading_path="Project > Flow > B",
        excerpt_anchor="flow B evidence",
    )
    candidate = _make_candidate(
        path="notes/Flow.md",
        heading_path="Project > Flow > A",
        local_heading_path="Project > Flow > A",  # mis-derived — not B
        text="### B\nflow B evidence",
    )
    self.assertFalse(candidate_matches_locator(candidate, locator))
```

If the file does not have `_make_candidate` helper, add it near the top:

```python
def _make_candidate(
    *,
    path: str,
    heading_path: str | None,
    local_heading_path: str | None,
    text: str,
) -> RetrievedChunkCandidate:
    return RetrievedChunkCandidate(
        retrieval_source="sqlite_fts",
        chunking_strategy="v2_section_chunk" if local_heading_path else "v1_heading",
        chunk_id="cand_test",
        note_id="note_test",
        path=path,
        title=path.rsplit("/", 1)[-1].removesuffix(".md"),
        heading_path=heading_path,
        local_heading_path=local_heading_path,
        note_type="generic_note",
        template_family="generic",
        source_mtime_ns=0,
        start_line=1,
        end_line=10,
        score=1.0,
        snippet=text,
        text=text,
    )
```

- [ ] **Step 2: Run new tests to confirm they fail**

Run: `cd backend && python -m unittest tests.test_ask_retrieval_metrics.AskRetrievalMetricsTests.test_candidate_matches_locator_v2_uses_local_heading_path -v`

Expected: FAIL — current `candidate_matches_locator` compares `candidate.heading_path == locator.heading_path` which is `"Project > Flow > A" == "Project > Flow > B"` → False.

- [ ] **Step 3: Update `candidate_matches_locator`**

In `backend/app/benchmark/ask_retrieval_metrics.py`, modify the function (currently lines 32-40):

```python
def candidate_matches_locator(
    candidate: RetrievedChunkCandidate,
    locator: AskBenchmarkLocator,
) -> bool:
    candidate_heading = candidate.local_heading_path or candidate.heading_path
    return (
        candidate.path == locator.note_path
        and candidate_heading == locator.heading_path
        and _normalized_excerpt_anchor(locator) in _normalized_candidate_text(candidate)
    )
```

- [ ] **Step 4: Run new + existing metric tests**

Run: `cd backend && python -m unittest tests.test_ask_retrieval_metrics -v`

Expected: PASS for all three new tests plus existing tests.

- [ ] **Step 5: Commit**

```bash
git add backend/app/benchmark/ask_retrieval_metrics.py backend/tests/test_ask_retrieval_metrics.py
git commit -m "feat: candidate_matches_locator falls back via local_heading_path"
```

---

## Task 9: Assembly — thread `local_heading_path` through `ContextEvidenceItem`

**Files:**
- Modify: `backend/app/context/assembly.py:507`, `:579`, `:596`, `:657` (ContextEvidenceItem construction sites)
- Test: `backend/tests/test_context_assembly.py`

- [ ] **Step 1: Identify construction sites**

Run: `grep -n "ContextEvidenceItem(" backend/app/context/assembly.py`

Expected: 4 locations matching the spec's call-out lines (507, 579, 596, 657 or thereabouts).

- [ ] **Step 2: Write failing test**

Append to `backend/tests/test_context_assembly.py`:

```python
def test_v2_evidence_item_carries_local_heading_path(self) -> None:
    # ARRANGE a v2 candidate where local_heading_path differs from heading_path
    candidate = _make_v2_candidate(  # use existing helper or create one
        heading_path="Project > Flow > A",
        local_heading_path="Project > Flow > B",
        text="### B\nflow B evidence",
    )
    bundle = build_context_bundle(
        user_intent="describe flow B",
        retrieved_candidates=[candidate],
        # plus other fixtures the function requires
    )
    retrieval_items = [
        item for item in bundle.evidence_items if item.source_kind == "retrieval"
    ]
    self.assertEqual(len(retrieval_items), 1)
    self.assertEqual(
        retrieval_items[0].local_heading_path, "Project > Flow > B"
    )
    self.assertEqual(retrieval_items[0].heading_path, "Project > Flow > A")
```

If `_make_v2_candidate` and `build_context_bundle` aren't already exposed by the test, copy the relevant fixture pattern from existing assembly tests in the same file.

- [ ] **Step 3: Run test to confirm it fails**

Run: `cd backend && python -m unittest tests.test_context_assembly.ContextAssemblyTests.test_v2_evidence_item_carries_local_heading_path -v`

Expected: FAIL — `local_heading_path` is `None`.

- [ ] **Step 4: Thread `local_heading_path` at every construction site**

For each of the 4 `ContextEvidenceItem(` construction sites, add `local_heading_path=candidate.local_heading_path` (or `=item.local_heading_path` when re-wrapping an existing item) to the keyword arguments. Example pattern:

```python
ContextEvidenceItem(
    source_path=candidate.path,
    chunk_id=candidate.chunk_id,
    chunking_strategy=candidate.chunking_strategy,
    expansion_mode=expansion_mode,
    selected_section_id=candidate.section_id,
    selected_chunk_id=candidate.chunk_id,
    source_note_title=candidate.title,
    heading_path=candidate.heading_path,
    local_heading_path=candidate.local_heading_path,
    position_hint=position_hint,
    text=visible_text,
    score=candidate.score,
    source_kind="retrieval",
)
```

For the construction site at line ~657 that uses default values (likely a placeholder for synthesized evidence), set `local_heading_path=None`.

- [ ] **Step 5: Run test to confirm pass**

Run: `cd backend && python -m unittest tests.test_context_assembly -v`

Expected: PASS for new + existing tests.

- [ ] **Step 6: Commit**

```bash
git add backend/app/context/assembly.py backend/tests/test_context_assembly.py
git commit -m "feat: thread local_heading_path through context assembly"
```

---

## Task 10: Render — grounded-answer prompt uses local heading

**Files:**
- Modify: `backend/app/context/render.py:60`
- Test: `backend/tests/test_ask_workflow.py` (or new `test_context_render.py`)

- [ ] **Step 1: Write failing test**

Append to `backend/tests/test_ask_workflow.py` (or create `backend/tests/test_context_render.py` if you prefer a dedicated file):

```python
def test_grounded_answer_prompt_uses_local_heading_path(self) -> None:
    from app.context.render import render_grounded_answer_prompt
    from app.contracts.workflow import ContextBundle, ContextEvidenceItem

    bundle = ContextBundle(
        user_intent="describe flow B",
        evidence_items=[
            ContextEvidenceItem(
                source_path="notes/Flow.md",
                chunking_strategy="v2_section_chunk",
                source_note_title="Flow",
                heading_path="Project > Flow > A",
                local_heading_path="Project > Flow > B",
                text="### B\nflow B evidence",
                source_kind="retrieval",
            )
        ],
        allowed_tool_names=[],
        tool_results=[],
    )
    prompt = render_grounded_answer_prompt(bundle)
    self.assertIn("heading_path: Project > Flow > B", prompt)
    self.assertNotIn("heading_path: Project > Flow > A", prompt)

def test_grounded_answer_prompt_falls_back_to_heading_path_when_local_missing(self) -> None:
    from app.context.render import render_grounded_answer_prompt
    from app.contracts.workflow import ContextBundle, ContextEvidenceItem

    bundle = ContextBundle(
        user_intent="describe login",
        evidence_items=[
            ContextEvidenceItem(
                source_path="notes/Project.md",
                chunking_strategy="v1_heading",
                source_note_title="Project",
                heading_path="Project > Login",
                local_heading_path=None,
                text="login body",
                source_kind="retrieval",
            )
        ],
        allowed_tool_names=[],
        tool_results=[],
    )
    prompt = render_grounded_answer_prompt(bundle)
    self.assertIn("heading_path: Project > Login", prompt)
```

- [ ] **Step 2: Run tests to confirm they fail**

Run: `cd backend && python -m unittest tests.test_ask_workflow.AskWorkflowTests.test_grounded_answer_prompt_uses_local_heading_path -v`

Expected: FAIL — current rendering uses `heading_path` (sibling A).

- [ ] **Step 3: Update `render.py`**

In `backend/app/context/render.py`, modify line 60. Change:

```python
                    f"heading_path: {item.heading_path or item.source_path}",
```

To:

```python
                    f"heading_path: {item.local_heading_path or item.heading_path or item.source_path}",
```

- [ ] **Step 4: Run tests to confirm pass**

Run: `cd backend && python -m unittest tests.test_ask_workflow -v`

Expected: PASS for both new tests + existing tests.

- [ ] **Step 5: Commit**

```bash
git add backend/app/context/render.py backend/tests/test_ask_workflow.py
git commit -m "feat: grounded-answer prompt uses local_heading_path with fallback"
```

---

## Task 11: Tools — `ask_tools.py` and `backlinks.py`

**Files:**
- Modify: `backend/app/tools/ask_tools.py:43`, `:262`
- Modify: `backend/app/tools/backlinks.py` (search for `heading_path` field assignment in v2-relevant code)
- Test: `backend/tests/test_ask_tools.py`

- [ ] **Step 1: Write failing test**

Append to `backend/tests/test_ask_tools.py`:

```python
def test_ask_tools_search_returns_local_heading_path_value(self) -> None:
    """v2 candidate's outgoing heading_path field should be local_heading_path."""
    candidate = _make_candidate(  # reuse from existing test helper
        heading_path="Project > Flow > A",
        local_heading_path="Project > Flow > B",
        chunking_strategy="v2_section_chunk",
    )
    payload = build_ask_search_response_payload([candidate])  # adapt to existing entry point
    self.assertEqual(payload[0]["heading_path"], "Project > Flow > B")

def test_ask_tools_search_returns_heading_path_for_v1_candidate(self) -> None:
    candidate = _make_candidate(
        heading_path="Project > Login",
        local_heading_path=None,
        chunking_strategy="v1_heading",
    )
    payload = build_ask_search_response_payload([candidate])
    self.assertEqual(payload[0]["heading_path"], "Project > Login")
```

If `build_ask_search_response_payload` is not the actual entry point, look at how the existing test exercises `ask_tools.py:43`'s output and adapt the call.

- [ ] **Step 2: Run tests to confirm they fail**

Run: `cd backend && python -m unittest tests.test_ask_tools -v`

Expected: FAIL — payload `heading_path` is sibling A.

- [ ] **Step 3: Update `ask_tools.py:43`**

In `backend/app/tools/ask_tools.py`, locate the line that assigns `"heading_path": candidate.heading_path` (around line 43) and change to:

```python
"heading_path": candidate.local_heading_path or candidate.heading_path,
```

- [ ] **Step 4: Update `ask_tools.py:262` (backlinks pass-through)**

Around line 262, find `"heading_path": backlink.heading_path` and change to:

```python
"heading_path": backlink.local_heading_path or backlink.heading_path,
```

If `backlink` (a `BacklinkResult` or similar) does not yet have `local_heading_path`, see Step 5.

- [ ] **Step 5: Update `backlinks.py` to surface `local_heading_path`**

In `backend/app/tools/backlinks.py`, locate the dataclass at line 15 (`heading_path: str | None`). Add:

```python
local_heading_path: str | None = None
```

Update SQL queries at line 155 and the row-to-object construction at lines 85 and 184 to include `local_heading_path`. v1 paths set `local_heading_path = None`. v2 paths SELECT `chunk_v2.local_heading_path AS local_heading_path`.

If backlinks is purely v1-bound today, set `local_heading_path = None` everywhere and stop. Verify by running:

```
grep -n "FROM chunk_v2\|FROM chunk\b" backend/app/tools/backlinks.py
```

If only `FROM chunk` shows up, backlinks is v1-only. In that case `BacklinkResult.local_heading_path` defaults to `None` and the v1 fallback in Step 4 is sufficient.

- [ ] **Step 6: Run tool + backlink tests**

Run: `cd backend && python -m unittest tests.test_ask_tools -v`

Expected: PASS.

- [ ] **Step 7: Commit**

```bash
git add backend/app/tools/ask_tools.py backend/app/tools/backlinks.py backend/tests/test_ask_tools.py
git commit -m "feat: ask tools surface local_heading_path with v1 fallback"
```

---

## Task 12: Full backend suite + benchmark verification

**Files:**
- None modified (verification only)
- New artifact: `eval/results/task-074-retrieval-ab-YYYYMMDD-bge-m3-local-heading.json`

- [ ] **Step 1: Run full backend suite**

Run: `cd backend && python -m unittest discover tests -v`

Expected: PASS. Total test count should be ~415-422 (baseline 407 + ~8-15 new tests). If any test fails, fix it before continuing.

- [ ] **Step 2: Rebuild v2 index against local vault**

Run: `cd backend && python -m app.indexing.ingest --build-v2-index`

Expected: Output shows v2 sections / chunks rebuilt. Check that `chunk_fts_v2` is repopulated by querying:

```bash
sqlite3 ~/PycharmProjects/Obsidian-Knowledge-Steward/backend/data/index.sqlite3 \
  "SELECT COUNT(*) FROM chunk_fts_v2;"
```

Expected: same count as before, non-zero.

- [ ] **Step 3: Run retrieval benchmark A/B**

Run the existing retrieval benchmark CLI with `--compare-strategies`. The exact invocation should match what produced `task-072-retrieval-ab-20260501-bge-m3-evidence.json`. Look at that artifact for the parameter set, then re-run with the same parameters but a different output filename:

```bash
cd backend && python -m app.benchmark.ask_retrieval_benchmark \
    --compare-strategies v1_heading,v2_section_chunk \
    --headline-only \
    --provider ollama --embedding-model bge-m3:latest \
    --output ../eval/results/task-074-retrieval-ab-YYYYMMDD-bge-m3-local-heading.json
```

(Replace `YYYYMMDD` with today's date; replace flags with whatever is current.)

- [ ] **Step 4: Verify acceptance gates**

Open the artifact and check:

- v2 `hybrid_rrf` `Recall@10` ≥ `0.9737`
- v2 `hybrid_rrf` `LocatorExact@10` ≥ `0.95`
- v2 `Recall@10` − `LocatorExact@10` ≤ `0.03`
- v1 `Recall@10` / `LocatorExact@10` / `NDCG@10` change ≤ `0.005` from the prior `task-072` baseline.

If any gate fails, debug the parser logic before declaring done.

- [ ] **Step 5: Commit artifact**

```bash
git add eval/results/task-074-retrieval-ab-*-bge-m3-local-heading.json
git commit -m "docs: add task 074 retrieval ab artifact with local heading path"
```

---

## Task 13: Documentation updates

**Files:**
- Modify: `docs/CURRENT_STATE.md`
- Modify: `docs/CHANGELOG.md`
- Modify: `docs/TASK_QUEUE.md`
- Modify: `docs/SESSION_LOG.md`

- [ ] **Step 1: Update `docs/TASK_QUEUE.md`**

Add a new `### TASK-074` block under `## Active Backlog` (or move to "completed" section after Step 4). Use this template (filling in `session_id`, status, and acceptance criteria from the spec):

```markdown
### TASK-074

- `task_id`: `TASK-074`
- `session_id`: <fill in current session id>
- `title`: 为 v2 chunk 加 local_heading_path，修复合并后 heading metadata 错位
- `category`: `Retrieval`
- `priority`: `P1`
- `status`: `in_progress`  # or `completed` after Step 4
- `scope`: `medium`
- `goal`: 让 v2 chunk-level heading metadata 在 sibling 合并后仍指向证据真正所在的 sub-section
- `out_of_scope`:
  - 不动 v1 chunking / schema / FTS / retrieval
  - 不引入新的 LocalLocatorExact metric
  - 不改 ask_benchmark dataset locator schema
  - 不在 grounded-answer prompt 中同时暴露 section heading 与 local heading
  - 不做 plugin / UI 改造
- `acceptance_criteria`:
  - SectionV2.member_heading_paths 与 SectionChunkV2.local_heading_path 落地，schema v10
  - parser 在合并触发时 chunk.local_heading_path 指向 anchor 所在 sibling
  - retrieval / metric / assembly / render / tools 均通过 local_heading_path or heading_path 兜底
  - retrieval benchmark v2 hybrid_rrf LocatorExact@10 ≥ 0.95，Recall@10 ≥ 0.9737，差值 ≤ 0.03
  - v1 三项指标变动 ≤ 0.005
  - backend 全量测试通过，新增 8~15 条单测
- `depends_on`:
  - `TASK-069`
  - `TASK-070`
  - `TASK-071`
- `related_files`:
  - `backend/app/indexing/parser.py`
  - `backend/app/indexing/models.py`
  - `backend/app/indexing/store.py`
  - `backend/app/contracts/workflow.py`
  - `backend/app/retrieval/sqlite_fts.py`
  - `backend/app/benchmark/ask_retrieval_metrics.py`
  - `backend/app/context/assembly.py`
  - `backend/app/context/render.py`
  - `backend/app/tools/ask_tools.py`
  - `backend/app/tools/backlinks.py`
- `derived_tasks`:
  - `small`: 在 assembly_metadata.expansion_trace 增加 selected_local_heading_path 用于 debug
- `notes`: spec 与 plan 见 docs/superpowers/specs/2026-05-01-task-074-v2-local-heading-path-design.md 与 docs/superpowers/plans/2026-05-01-task-074-v2-local-heading-path.md。
```

- [ ] **Step 2: Update `docs/CURRENT_STATE.md`**

In the `## 当前阶段` bullet list, add a line right after the latest `TASK-072` entry:

```markdown
- `TASK-074` 已在 `<SES-YYYYMMDD-NN>` 完成：v2 chunk 与 section 新增 `local_heading_path` / `member_heading_paths`，schema 升至 `v10`，retrieval / metric / assembly / render / tools 均改为 `local_heading_path or heading_path` 兜底；最新 `bge-m3:latest` 38-case artifact 显示 v2 `hybrid_rrf LocatorExact@10` 由 `0.8158` 升至 `<NEW_VALUE>`，`Recall@10` 保持 `0.9737`。默认策略仍为 `v1_heading`。
```

In the `## 最近完成` table, add a row for `TASK-074` matching the existing format.

In the `## 默认下一任务` block, switch the next task from `TASK-073` (if `TASK-074` was sequenced first) or note that `TASK-073` is now ready to run on cleaner heading metadata.

- [ ] **Step 3: Update `docs/CHANGELOG.md`**

Add a dated entry under the most recent date heading:

```markdown
## 2026-05-XX

- TASK-074: v2 chunk 加 `local_heading_path`，section 加 `member_heading_paths`；schema 升至 `v10`；retrieval / metric / assembly / render / tools 均接入 local heading 兜底；retrieval benchmark v2 `LocatorExact@10` 显著提升（artifact: eval/results/task-074-retrieval-ab-...）。
```

- [ ] **Step 4: Update `docs/SESSION_LOG.md`**

Add a session record matching the existing format with session_id, date, task_id, summary of work, tests run, and benchmark numbers.

- [ ] **Step 5: Commit doc updates**

```bash
git add docs/CURRENT_STATE.md docs/CHANGELOG.md docs/TASK_QUEUE.md docs/SESSION_LOG.md
git commit -m "docs: close TASK-074 v2 local heading path session"
```

---

## Self-Review Notes

Spec coverage check:

- Spec §1 Data Model → Task 1.
- Spec §2 Parser → Tasks 2 + 3.
- Spec §3 Downstream Consumers → Tasks 6 + 7 + 8 + 9 + 10 + 11.
- Spec §4 Schema & Persistence → Tasks 4 + 5.
- Spec §5 Testing Strategy → Tests embedded in each task; benchmark in Task 12.
- Spec §6 Acceptance Criteria → All 10 criteria mapped:
  1. Tasks 1, 4, 5.
  2. Tasks 2, 3.
  3. Task 7.
  4. Task 8.
  5. Task 10.
  6. Task 11.
  7. Task 12.
  8. Task 12.
  9. Task 13.
  10. Default strategy unchanged — verified by NOT modifying any default-flip code path; Task 12 benchmark artifact records `chunking_strategy=v1_heading` as default.
- Spec §7 Out of Scope → Honored throughout; no plugin / UI change, no dataset schema change, no new metric, no v1 modification.
- Spec §8 Dependencies → Documented in Task 13's TASK-074 block.

Type consistency check:

- `member_heading_paths` is `list[str]` on the model and `tuple[str, ...]` on the storage record (matching the existing pattern for `out_links` / `tags`). The builder explicitly does `tuple(section.member_heading_paths)` to convert.
- `local_heading_path` is `str | None` on model, record, contract, and storage column.
- `_TextBlock.source_heading_path` is `str | None`.
- `candidate_matches_locator` keeps the same signature; only its body changes.

No placeholders or TODOs remain.

---

## Execution Handoff

Plan complete and saved to [docs/superpowers/plans/2026-05-01-task-074-v2-local-heading-path.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/superpowers/plans/2026-05-01-task-074-v2-local-heading-path.md). Two execution options:

1. **Subagent-Driven (recommended)** — I dispatch a fresh subagent per task, review between tasks, fast iteration.
2. **Inline Execution** — Execute tasks in this session using executing-plans, batch execution with checkpoints.

Which approach?
