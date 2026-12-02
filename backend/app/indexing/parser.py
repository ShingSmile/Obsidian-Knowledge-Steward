from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import hashlib
import re

from app.indexing.models import (
    HeadingInfo,
    NoteChunk,
    ParsedNote,
    SectionChunkingConfig,
    SectionChunkV2,
    SectionV2,
)


HEADING_RE = re.compile(r"^(#{1,6})\s+(.*\S)\s*$")
WIKILINK_RE = re.compile(r"\[\[([^\]]+)\]\]")
TASK_RE = re.compile(r"^\s*[-*]\s\[[ xX]\]", re.MULTILINE)
FRONTMATTER_RE = re.compile(r"^---\n.*?\n---\n", re.DOTALL)
DATE_IN_NAME_RE = re.compile(r"(\d{4}-\d{2}-\d{2})")
LIST_ITEM_RE = re.compile(r"^\s*[-*]\s+")
V2_CHUNKING_STRATEGY = "v2_section_chunk"

# T05 (relation module): frontmatter `aliases:` key, either an inline value
# (`aliases: foo` / `aliases: [foo, bar]`) or a block list on the lines that
# follow (`aliases:` then indented `- foo` / `- bar`). Only the `aliases` key
# itself is parsed -- not a full YAML parser (this project has no YAML
# dependency and the rest of this module is regex-only already).
ALIASES_KEY_RE = re.compile(r"^aliases\s*:\s*(.*)$")
ALIASES_LIST_ITEM_RE = re.compile(r"^\s*-(?:\s+(.*))?\s*$")


@dataclass(frozen=True)
class _HeadingBlock:
    heading_path: str | None
    parent_heading_path: str | None
    heading_level: int | None
    start_line: int
    end_line: int
    lines: tuple[str, ...]


@dataclass(frozen=True)
class _SectionSource:
    heading_path: str | None
    parent_heading_path: str | None
    heading_level: int | None
    start_line: int
    end_line: int
    blocks: tuple[_HeadingBlock, ...]


@dataclass(frozen=True)
class _TextBlock:
    start_line: int
    end_line: int
    text: str
    source_heading_path: str | None = None
    is_overlap: bool = False


def _normalize_wikilinks(text: str) -> list[str]:
    seen: set[str] = set()
    links: list[str] = []
    for match in WIKILINK_RE.findall(text):
        cleaned = match.split("|", 1)[0].strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            links.append(cleaned)
    return links


def _strip_alias_quotes(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
        return value[1:-1].strip()
    return value


def _parse_inline_aliases_value(value: str) -> list[str]:
    if value.startswith("[") and value.endswith("]"):
        inner = value[1:-1]
        if not inner.strip():
            return []
        return [
            _strip_alias_quotes(item)
            for item in inner.split(",")
            if _strip_alias_quotes(item)
        ]
    stripped = _strip_alias_quotes(value)
    return [stripped] if stripped else []


def _parse_aliases_list_block(remaining_lines: list[str]) -> list[str]:
    aliases: list[str] = []
    for line in remaining_lines:
        item_match = ALIASES_LIST_ITEM_RE.match(line)
        if not item_match:
            break
        raw_value = item_match.group(1)
        if raw_value is None:
            continue
        value = _strip_alias_quotes(raw_value)
        if value:
            aliases.append(value)
    return aliases


def _parse_frontmatter_aliases(text: str) -> list[str]:
    """Extract the frontmatter ``aliases`` key (string or list) from a note.

    A small hand-rolled parser -- matching this module's existing
    regex-only style (``FRONTMATTER_RE`` / ``WIKILINK_RE`` above) and this
    project's dependencies, which do not include a YAML library -- rather
    than a full YAML parser. It only looks at the ``aliases:`` line and,
    for the no-inline-value form, the ``- item`` lines that directly follow
    it, which covers every form Obsidian itself writes for this key:
    ``aliases: foo``, ``aliases: [foo, bar]``, a quoted ``aliases: "foo"``,
    and a block list::

        aliases:
          - foo
          - bar
    """
    frontmatter_match = FRONTMATTER_RE.match(text)
    if not frontmatter_match:
        return []
    frontmatter_lines = frontmatter_match.group(0).splitlines()

    for index, line in enumerate(frontmatter_lines):
        key_match = ALIASES_KEY_RE.match(line)
        if not key_match:
            continue
        inline_value = key_match.group(1).strip()
        if inline_value:
            return _parse_inline_aliases_value(inline_value)
        return _parse_aliases_list_block(frontmatter_lines[index + 1 :])
    return []


def _infer_template_family(text: str) -> str:
    if "# Task Planner" in text and "# Summary" in text:
        return "daily_en_template"
    if "# 一、工作任务" in text and "# 四、今日总结" in text:
        return "daily_cn_template"
    if "迭代总结" in text or "复盘总结" in text or "周报及任务汇总" in text:
        return "summary_note"
    return "generic"


def _infer_note_type(path: Path, text: str) -> tuple[str, str, str | None]:
    template_family = _infer_template_family(text)
    daily_note_date = None
    date_match = DATE_IN_NAME_RE.search(path.stem)
    if date_match:
        daily_note_date = date_match.group(1)

    if template_family in {"daily_en_template", "daily_cn_template"}:
        return "daily_note", template_family, daily_note_date
    if template_family == "summary_note":
        return "summary_note", template_family, daily_note_date
    return "generic_note", template_family, daily_note_date


def _build_heading_path(stack: list[tuple[int, str]]) -> str:
    return " > ".join(text for _, text in stack)


def parse_markdown_note(
    note_path: Path,
    *,
    section_chunking_config: SectionChunkingConfig | None = None,
) -> ParsedNote:
    text = note_path.read_text(encoding="utf-8")
    has_frontmatter = bool(FRONTMATTER_RE.match(text))
    lines = text.splitlines()
    v2_config = section_chunking_config or SectionChunkingConfig()

    note_type, template_family, daily_note_date = _infer_note_type(note_path, text)
    wikilinks = _normalize_wikilinks(text)
    aliases = _parse_frontmatter_aliases(text)
    task_count = len(TASK_RE.findall(text))
    headings: list[HeadingInfo] = []
    chunks: list[NoteChunk] = []

    heading_stack: list[tuple[int, str]] = []
    current_heading_path: str | None = None
    current_start_line = 1
    current_lines: list[str] = []

    def flush_chunk(end_line: int) -> None:
        nonlocal current_lines, current_start_line, current_heading_path
        body = "\n".join(current_lines).strip()
        if not body:
            current_lines = []
            return
        chunk_id = hashlib.sha1(
            f"{note_path}:{current_heading_path}:{current_start_line}:{end_line}".encode("utf-8")
        ).hexdigest()[:16]
        chunks.append(
            NoteChunk(
                chunk_id=chunk_id,
                chunk_type="section_child" if current_heading_path else "note_body",
                heading_path=current_heading_path,
                start_line=current_start_line,
                end_line=end_line,
                text=body,
                task_count=len(TASK_RE.findall(body)),
                wikilinks=_normalize_wikilinks(body),
            )
        )
        current_lines = []

    for index, line in enumerate(lines, start=1):
        match = HEADING_RE.match(line)
        if match:
            flush_chunk(index - 1)
            level = len(match.group(1))
            heading_text = match.group(2).strip()
            while heading_stack and heading_stack[-1][0] >= level:
                heading_stack.pop()
            heading_stack.append((level, heading_text))
            heading_path = _build_heading_path(heading_stack)
            headings.append(
                HeadingInfo(
                    level=level,
                    text=heading_text,
                    line_no=index,
                    heading_path=heading_path,
                )
            )
            current_heading_path = heading_path
            current_start_line = index
            current_lines = [line]
        else:
            current_lines.append(line)

    flush_chunk(len(lines))
    sections_v2, chunks_v2 = _build_v2_sections_and_chunks(
        note_path=note_path,
        lines=lines,
        config=v2_config,
    )

    title = note_path.stem
    if headings:
        title = headings[0].text if headings[0].level == 1 else note_path.stem

    return ParsedNote(
        path=str(note_path),
        title=title,
        note_type=note_type,
        template_family=template_family,
        daily_note_date=daily_note_date,
        headings=headings,
        chunks=chunks,
        sections_v2=sections_v2,
        chunks_v2=chunks_v2,
        wikilinks=wikilinks,
        aliases=aliases,
        task_count=task_count,
        has_frontmatter=has_frontmatter,
    )


def _build_v2_sections_and_chunks(
    *,
    note_path: Path,
    lines: list[str],
    config: SectionChunkingConfig,
) -> tuple[list[SectionV2], list[SectionChunkV2]]:
    heading_blocks = _extract_heading_blocks(lines)
    section_sources = _build_section_sources(heading_blocks)
    sections_with_blocks = _build_sections_from_blocks(
        note_path=note_path,
        section_sources=section_sources,
        config=config,
    )
    sections = [section for section, _ in sections_with_blocks]
    chunks: list[SectionChunkV2] = []
    for section, pseudo_text_blocks in sections_with_blocks:
        chunks.extend(
            _build_chunks_for_section(
                note_path=note_path,
                section=section,
                config=config,
                pseudo_text_blocks=pseudo_text_blocks,
            )
        )
    return sections, chunks


def _extract_heading_blocks(lines: list[str]) -> list[_HeadingBlock]:
    blocks: list[_HeadingBlock] = []
    heading_stack: list[tuple[int, str]] = []
    current_heading_path: str | None = None
    current_parent_heading_path: str | None = None
    current_heading_level: int | None = None
    current_start_line = 1
    current_lines: list[str] = []

    def flush_block(end_line: int) -> None:
        nonlocal current_lines
        body = "\n".join(current_lines).strip()
        if not body:
            current_lines = []
            return
        blocks.append(
            _HeadingBlock(
                heading_path=current_heading_path,
                parent_heading_path=current_parent_heading_path,
                heading_level=current_heading_level,
                start_line=current_start_line,
                end_line=end_line,
                lines=tuple(current_lines),
            )
        )
        current_lines = []

    for index, line in enumerate(lines, start=1):
        match = HEADING_RE.match(line)
        if match:
            flush_block(index - 1)
            level = len(match.group(1))
            heading_text = match.group(2).strip()
            while heading_stack and heading_stack[-1][0] >= level:
                heading_stack.pop()
            current_parent_heading_path = _build_heading_path(heading_stack) if heading_stack else None
            heading_stack.append((level, heading_text))
            current_heading_path = _build_heading_path(heading_stack)
            current_heading_level = level
            current_start_line = index
            current_lines = [line]
        else:
            current_lines.append(line)

    flush_block(len(lines))
    return blocks


def _build_section_sources(heading_blocks: list[_HeadingBlock]) -> list[_SectionSource]:
    sources: list[_SectionSource] = []
    pending_preamble: list[_HeadingBlock] = []
    pending_parent_context: list[_HeadingBlock] = []
    current_source_blocks: list[_HeadingBlock] = []
    current_heading_path: str | None = None
    current_parent_heading_path: str | None = None
    current_heading_level: int | None = None
    has_seen_candidate_source = False

    def source_from_blocks(
        *,
        heading_path: str | None,
        parent_heading_path: str | None,
        heading_level: int | None,
        blocks: list[_HeadingBlock],
    ) -> _SectionSource:
        return _SectionSource(
            heading_path=heading_path,
            parent_heading_path=parent_heading_path,
            heading_level=heading_level,
            start_line=blocks[0].start_line,
            end_line=blocks[-1].end_line,
            blocks=tuple(blocks),
        )

    def flush_preamble() -> None:
        nonlocal pending_preamble
        if not pending_preamble:
            return
        sources.append(
            source_from_blocks(
                heading_path=None,
                parent_heading_path=None,
                heading_level=None,
                blocks=pending_preamble,
            )
        )
        pending_preamble = []

    def flush_current() -> None:
        nonlocal current_source_blocks
        if not current_source_blocks:
            return
        sources.append(
            source_from_blocks(
                heading_path=current_heading_path,
                parent_heading_path=current_parent_heading_path,
                heading_level=current_heading_level,
                blocks=current_source_blocks,
            )
        )
        current_source_blocks = []

    def flush_parent_context() -> None:
        nonlocal pending_parent_context
        if not pending_parent_context:
            return
        sources.append(
            source_from_blocks(
                heading_path=None,
                parent_heading_path=None,
                heading_level=None,
                blocks=pending_parent_context,
            )
        )
        pending_parent_context = []

    for block in heading_blocks:
        if block.heading_level in {2, 3, 4}:
            has_seen_candidate_source = True
            flush_current()
            flush_preamble()
            if pending_parent_context:
                current_source_blocks = [*pending_parent_context, block]
                pending_parent_context = []
            else:
                current_source_blocks = [block]
            current_heading_path = block.heading_path
            current_parent_heading_path = block.parent_heading_path
            current_heading_level = block.heading_level
            continue

        if block.heading_level in {5, 6}:
            if current_source_blocks:
                current_source_blocks.append(block)
            else:
                pending_parent_context.append(block)
            continue

        if block.heading_level == 1:
            had_candidate_before_h1 = has_seen_candidate_source
            if current_source_blocks:
                flush_current()
            if had_candidate_before_h1:
                flush_parent_context()
            pending_parent_context.append(block)
            continue

        if current_source_blocks:
            current_source_blocks.append(block)
        else:
            pending_preamble.append(block)

    flush_current()
    flush_parent_context()
    flush_preamble()
    return sources


def _build_sections_from_blocks(
    *,
    note_path: Path,
    section_sources: list[_SectionSource],
    config: SectionChunkingConfig,
) -> list[tuple[SectionV2, list[_TextBlock] | None]]:
    """Build v2 sections, each paired with its pseudo-section text blocks.

    The second element is the group of ``_TextBlock`` a pseudo section was cut
    from (line numbers and member headings computed on the original section);
    it is ``None`` for every non-pseudo section.
    """
    sections: list[tuple[SectionV2, list[_TextBlock] | None]] = []
    parent_id_by_heading_path: dict[str, str] = {}
    pending_group: list[_SectionSource] = []

    def flush_group() -> None:
        nonlocal pending_group
        if not pending_group:
            return
        base_section = _section_from_group(
            note_path=note_path,
            blocks=pending_group,
            parent_id_by_heading_path=parent_id_by_heading_path,
            config=config,
        )
        split_sections = _split_large_section_into_pseudo_sections(
            note_path=note_path,
            section=base_section,
            config=config,
        )
        sections.extend(split_sections)
        first_section = split_sections[0][0]
        if (
            first_section.heading_path
            and first_section.heading_path not in parent_id_by_heading_path
        ):
            parent_id_by_heading_path[first_section.heading_path] = first_section.section_id
        pending_group = []

    for source in section_sources:
        if (
            pending_group
            and _group_char_count(pending_group) < config.section_min_chars
            and _can_merge_section_source(pending_group[0], source)
        ):
            pending_group.append(source)
            continue
        flush_group()
        pending_group = [source]
    flush_group()
    return sections


def _can_merge_section_source(first_source: _SectionSource, next_source: _SectionSource) -> bool:
    if first_source.heading_level in {None, 1}:
        return False
    return (
        first_source.heading_level == next_source.heading_level
        and first_source.parent_heading_path == next_source.parent_heading_path
    )


def _section_from_group(
    *,
    note_path: Path,
    blocks: list[_SectionSource],
    parent_id_by_heading_path: dict[str, str],
    config: SectionChunkingConfig,
) -> SectionV2:
    start_line = blocks[0].start_line
    end_line = blocks[-1].end_line
    text = "\n".join(
        line for source in blocks for block in source.blocks for line in block.lines
    ).strip()
    content_hash = _short_hash(text)
    first_source = blocks[0]
    member_heading_paths = [source.heading_path for source in blocks if source.heading_path]
    section_id = "section_" + _short_hash(
        ":".join(
            [
                str(note_path),
                V2_CHUNKING_STRATEGY,
                first_source.heading_path or "",
                str(start_line),
                str(end_line),
                content_hash[:12],
            ]
        )
    )
    return SectionV2(
        section_id=section_id,
        chunking_strategy=V2_CHUNKING_STRATEGY,
        heading_path=first_source.heading_path,
        parent_heading_path=first_source.parent_heading_path,
        parent_section_id=parent_id_by_heading_path.get(first_source.parent_heading_path or ""),
        heading_level=first_source.heading_level,
        start_line=start_line,
        end_line=end_line,
        text=text,
        char_count=len(text),
        source_block_count=sum(len(source.blocks) for source in blocks),
        is_oversized=len(text) > config.section_max_chars,
        member_heading_paths=member_heading_paths,
        source_heading_path=first_source.heading_path,
    )


def _split_large_section_into_pseudo_sections(
    *,
    note_path: Path,
    section: SectionV2,
    config: SectionChunkingConfig,
) -> list[tuple[SectionV2, list[_TextBlock] | None]]:
    """Split an oversized section into pseudo sections along its text blocks.

    Each pseudo section is returned with the text blocks it was built from, so
    its chunks reuse their real line numbers and member headings instead of
    re-deriving them from the blank-line-joined pseudo text. An unsplit
    section is returned as ``(section, None)``.
    """
    if section.char_count <= config.section_max_chars:
        return [(section, None)]

    text_blocks = _split_section_text_blocks(section)
    if len(text_blocks) <= 1:
        return [(section, None)]

    groups: list[list[_TextBlock]] = []
    pending_group: list[_TextBlock] = []
    for block in text_blocks:
        if not pending_group:
            pending_group = [block]
            continue

        candidate_group = [*pending_group, block]
        if _text_blocks_char_count(candidate_group) <= config.section_max_chars:
            pending_group = candidate_group
            continue

        if _blocks_are_heading_prefix(pending_group) and len(block.text) > config.section_max_chars:
            pending_group.append(block)
            groups.append(pending_group)
            pending_group = []
            continue

        groups.append(pending_group)
        pending_group = [block]

    if pending_group:
        groups.append(pending_group)

    if len(groups) <= 1:
        return [(section, None)]

    return [
        (
            _pseudo_section_from_text_blocks(
                note_path=note_path,
                source_section=section,
                blocks=group,
                pseudo_ordinal=ordinal,
                config=config,
            ),
            group,
        )
        for ordinal, group in enumerate(groups)
    ]


def _pseudo_section_from_text_blocks(
    *,
    note_path: Path,
    source_section: SectionV2,
    blocks: list[_TextBlock],
    pseudo_ordinal: int,
    config: SectionChunkingConfig,
) -> SectionV2:
    text = "\n\n".join(block.text for block in blocks).strip()
    content_hash = _short_hash(text)
    section_id = "section_" + _short_hash(
        ":".join(
            [
                str(note_path),
                V2_CHUNKING_STRATEGY,
                source_section.heading_path or "",
                "pseudo",
                str(pseudo_ordinal),
                str(blocks[0].start_line),
                str(blocks[-1].end_line),
                content_hash[:12],
            ]
        )
    )
    return SectionV2(
        section_id=section_id,
        chunking_strategy=source_section.chunking_strategy,
        heading_path=source_section.heading_path,
        parent_heading_path=source_section.parent_heading_path,
        parent_section_id=source_section.parent_section_id,
        heading_level=source_section.heading_level,
        start_line=blocks[0].start_line,
        end_line=blocks[-1].end_line,
        text=text,
        char_count=len(text),
        source_block_count=len(blocks),
        is_oversized=len(text) > config.section_max_chars,
        member_heading_paths=list(source_section.member_heading_paths),
        is_pseudo=True,
        pseudo_ordinal=pseudo_ordinal,
        source_heading_path=source_section.source_heading_path,
    )


def _group_char_count(blocks: list[_SectionSource]) -> int:
    return len(
        "\n".join(line for source in blocks for block in source.blocks for line in block.lines).strip()
    )


def _build_chunks_for_section(
    *,
    note_path: Path,
    section: SectionV2,
    config: SectionChunkingConfig,
    pseudo_text_blocks: list[_TextBlock] | None = None,
) -> list[SectionChunkV2]:
    # A pseudo section's text is its blocks re-joined with one blank line, so
    # line offsets into it do not map back to file lines (and its member
    # heading cursor would restart at the first member); use the blocks it was
    # cut from instead. Other sections keep deriving blocks from their text.
    source_blocks = (
        pseudo_text_blocks
        if pseudo_text_blocks is not None
        else _split_section_text_blocks(section)
    )
    text_blocks: list[_TextBlock] = []
    for block in source_blocks:
        text_blocks.extend(_split_oversized_text_block(block, max_chars=config.chunk_max_chars))

    body_groups = _build_chunk_body_groups(text_blocks=text_blocks, config=config)
    chunks: list[SectionChunkV2] = []
    previous_body_text: str | None = None
    for body_group in body_groups:
        chunk_blocks = list(body_group)
        if previous_body_text:
            overlap_block = _make_overlap_block(
                previous_body_text,
                overlap_chars=config.chunk_overlap_chars,
                source_heading_path=body_group[0].source_heading_path,
            )
            if overlap_block is not None:
                chunk_blocks = [overlap_block, *chunk_blocks]

        chunks.append(
            _chunk_from_text_blocks(
                note_path=note_path,
                section=section,
                blocks=chunk_blocks,
                ordinal=len(chunks),
                is_oversized=_text_blocks_char_count(body_group) > config.chunk_max_chars,
            )
        )
        previous_body_text = _text_from_blocks(body_group)

    return chunks


def _build_chunk_body_groups(
    *,
    text_blocks: list[_TextBlock],
    config: SectionChunkingConfig,
) -> list[list[_TextBlock]]:
    body_groups: list[list[_TextBlock]] = []
    pending_blocks: list[_TextBlock] = []

    def flush_pending() -> None:
        nonlocal pending_blocks
        if not pending_blocks:
            return
        body_groups.append(pending_blocks)
        pending_blocks = []

    for block in text_blocks:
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
    return body_groups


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
                    start_line=block.start_line,
                    end_line=block.end_line,
                    text=text,
                    source_heading_path=block.source_heading_path,
                )
            )
        start += max_chars
    return parts


def _make_overlap_block(
    previous_text: str,
    *,
    overlap_chars: int,
    source_heading_path: str | None,
) -> _TextBlock | None:
    if overlap_chars <= 0 or not previous_text:
        return None

    text = previous_text[-overlap_chars:]
    if not text.strip():
        return None

    return _TextBlock(
        start_line=0,
        end_line=0,
        text=text,
        source_heading_path=source_heading_path,
        is_overlap=True,
    )


def _split_section_text_blocks(section: SectionV2) -> list[_TextBlock]:
    blocks: list[_TextBlock] = []
    pending_lines: list[str] = []
    pending_start_line: int | None = None
    in_list_block = False
    member_heading_paths = section.member_heading_paths
    member_index = 0
    current_source_heading_path = (
        member_heading_paths[0]
        if member_heading_paths
        else section.source_heading_path
    )

    def flush(end_line: int) -> None:
        nonlocal pending_lines, pending_start_line, in_list_block
        text = "\n".join(pending_lines).strip()
        if text and pending_start_line is not None:
            blocks.append(
                _TextBlock(
                    start_line=pending_start_line,
                    end_line=end_line,
                    text=text,
                    source_heading_path=current_source_heading_path,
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

        heading_match = HEADING_RE.match(line)
        if heading_match:
            heading_text = heading_match.group(2).strip()
            next_member_index = _next_member_heading_index(
                member_heading_paths=member_heading_paths,
                current_index=member_index,
                heading_text=heading_text,
            )
            if next_member_index is not None:
                if pending_lines:
                    flush(line_no - 1)
                member_index = next_member_index
                current_source_heading_path = member_heading_paths[member_index]

        is_list_item = bool(LIST_ITEM_RE.match(line))
        if pending_lines and in_list_block != is_list_item:
            flush(line_no - 1)

        if pending_start_line is None:
            pending_start_line = line_no
        pending_lines.append(line)
        in_list_block = is_list_item

    flush(section.end_line)
    return blocks


def _next_member_heading_index(
    *,
    member_heading_paths: list[str],
    current_index: int,
    heading_text: str,
) -> int | None:
    for index in range(current_index + 1, len(member_heading_paths)):
        if _heading_leaf(member_heading_paths[index]) == heading_text:
            return index
    return None


def _heading_leaf(heading_path: str) -> str:
    return heading_path.rsplit(" > ", 1)[-1]


def _blocks_are_heading_prefix(blocks: list[_TextBlock]) -> bool:
    return all(HEADING_RE.match(line) for block in blocks for line in block.text.splitlines())


def _text_blocks_char_count(blocks: list[_TextBlock]) -> int:
    return len(_text_from_blocks(blocks))


def _text_from_blocks(blocks: list[_TextBlock]) -> str:
    if not blocks:
        return ""
    if blocks[0].is_overlap:
        body_text = "\n\n".join(block.text for block in blocks[1:]).strip()
        return f"{blocks[0].text}{body_text}".strip()
    return "\n\n".join(block.text for block in blocks).strip()


def _chunk_from_text_blocks(
    *,
    note_path: Path,
    section: SectionV2,
    blocks: list[_TextBlock],
    ordinal: int,
    is_oversized: bool,
) -> SectionChunkV2:
    text = _text_from_blocks(blocks)
    body_blocks = [block for block in blocks if not block.is_overlap]
    anchor_block = body_blocks[0] if body_blocks else blocks[0]
    overlap_prefix_chars = len(blocks[0].text) if blocks and blocks[0].is_overlap else 0
    chunk_id = "chunkv2_" + _short_hash(
        ":".join(
            [
                str(note_path),
                section.section_id,
                str(ordinal),
                str(anchor_block.start_line),
                str(body_blocks[-1].end_line if body_blocks else blocks[-1].end_line),
                _short_hash(text)[:12],
            ]
        )
    )
    return SectionChunkV2(
        chunk_id=chunk_id,
        section_id=section.section_id,
        chunking_strategy=V2_CHUNKING_STRATEGY,
        heading_path=section.heading_path,
        start_line=anchor_block.start_line,
        end_line=body_blocks[-1].end_line if body_blocks else blocks[-1].end_line,
        text=text,
        char_count=len(text),
        task_count=len(TASK_RE.findall(text)),
        wikilinks=_normalize_wikilinks(text),
        is_oversized=is_oversized,
        local_heading_path=anchor_block.source_heading_path,
        overlap_prefix_chars=overlap_prefix_chars,
    )


def _short_hash(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:16]
