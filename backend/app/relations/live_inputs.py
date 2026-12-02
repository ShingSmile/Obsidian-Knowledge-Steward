"""Builders for the judge's inputs, shared by the offline replay and the live analysis (W6b).

Moved here verbatim from ``eval/relations/build_pairs.py`` so the live
analysis (``app.writeback.analyze``) and the frozen replay build their
``NoteVersion`` / eligible new sections / candidate ``SectionRef`` with the
very same code -- two copies would drift apart, and the live behaviour would
then no longer match the evaluated numbers. ``build_pairs.py`` imports
everything back under its old names, so nothing that uses it changes.

Only the module location (and, for the three functions another module now
calls, a public name without the leading underscore) changed; every body,
regex, default and constant value is byte-for-byte what ``build_pairs.py``
had at ``c6ad7e8``:

- ``note_version_from_raw``   was ``build_pairs._note_version_from_raw``
- ``candidate_section_ref``   was ``build_pairs._candidate_section_ref``
- ``strip_leading_frontmatter`` was ``build_pairs._strip_leading_frontmatter``
- ``parse_frontmatter_tags_and_properties`` and its small helpers,
  ``_folder_of``, ``new_section_body_chars``, ``eligible_sections``: same names
- the v2 recall / eligibility constants below: same names, same values
"""
from __future__ import annotations

from pathlib import Path
import re
import sqlite3
import tempfile
from typing import Any, Sequence

from app.indexing.models import SectionV2
from app.indexing.parser import FRONTMATTER_RE, parse_markdown_note
from app.relations.candidates import section_body_char_count
from app.relations.contracts import NoteVersion, SectionRef

# ---------------------------------------------------------------------------
# v2 (section pairs) recall / eligibility parameters -- the one copy both the
# replay (``build_pairs.py --version v2``) and the live analysis use.
# ``DEFAULT_K_RECALL`` is also v1's ``--k-recall`` default (same value).
# ---------------------------------------------------------------------------

DEFAULT_K_RECALL = 10
DEFAULT_K_EVAL_V2 = 3
MAX_CANDIDATES_PER_OLD_NOTE = 2
MIN_NEW_SECTION_BODY_CHARS = 150
MIN_CANDIDATE_BODY_CHARS = 10


# ---------------------------------------------------------------------------
# Hand-rolled frontmatter `tags` / `properties` extraction.
#
# app.indexing.parser only extracts the `aliases` frontmatter key (see its
# own ALIASES_KEY_RE / _parse_frontmatter_aliases, "a small hand-rolled
# parser... rather than a full YAML parser" -- this project has no YAML
# dependency, task card: "不加依赖"). NoteVersion also needs `tags` and
# `properties` (T02: "元数据（入库时间、目录、标签、属性）放进 NoteVersion"),
# which nothing existing fills in. This mirrors that same hand-rolled,
# regex-only, line-oriented style rather than adding a YAML library:
# `tags` is parsed exactly like `aliases` (inline scalar/list, or a block
# list of indented `- item` lines); every *other* top-level frontmatter key
# becomes a `properties` entry (inline scalar/list only -- a key whose value
# is itself a nested mapping, rather than a scalar or a `- item` list, is
# left out of `properties`; Obsidian's own frontmatter editor never writes
# that shape, and catching it would mean writing a real YAML parser).
# ---------------------------------------------------------------------------

_TOP_LEVEL_KEY_RE = re.compile(r"^([A-Za-z0-9_\-]+)\s*:\s*(.*)$")
_BLOCK_LIST_ITEM_RE = re.compile(r"^\s+-(?:\s+(.*))?\s*$")


def _strip_value_quotes(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
        return value[1:-1].strip()
    return value


def _parse_inline_list_or_scalar(value: str) -> list[str] | str:
    value = value.strip()
    if value.startswith("[") and value.endswith("]"):
        inner = value[1:-1]
        if not inner.strip():
            return []
        return [_strip_value_quotes(item) for item in inner.split(",") if _strip_value_quotes(item)]
    return _strip_value_quotes(value)


def _consume_block_list(remaining_lines: list[str]) -> tuple[list[str], int]:
    """Items from consecutive indented ``- item`` lines, plus how many of
    ``remaining_lines`` were consumed (so the caller's line index always
    advances correctly, regardless of a blank/malformed bullet line)."""
    items: list[str] = []
    consumed = 0
    for line in remaining_lines:
        match = _BLOCK_LIST_ITEM_RE.match(line)
        if not match:
            break
        consumed += 1
        raw_value = match.group(1)
        if raw_value is None:
            continue
        value = _strip_value_quotes(raw_value)
        if value:
            items.append(value)
    return items, consumed


def parse_frontmatter_tags_and_properties(raw_text: str) -> tuple[list[str], dict[str, Any]]:
    """``(tags, properties)`` from ``raw_text``'s frontmatter block.

    ``aliases`` is deliberately skipped here (``NoteVersion.aliases`` comes
    from ``parse_markdown_note``'s own, already-reviewed parsing instead;
    duplicating it here could only disagree with that, never improve on it).
    """
    match = FRONTMATTER_RE.match(raw_text)
    if not match:
        return [], {}
    lines = match.group(0).splitlines()[1:-1]  # drop the opening/closing "---" lines

    tags: list[str] = []
    properties: dict[str, Any] = {}

    index = 0
    while index < len(lines):
        key_match = _TOP_LEVEL_KEY_RE.match(lines[index])
        if key_match is None:
            index += 1
            continue
        key, inline_value = key_match.group(1), key_match.group(2).strip()
        if inline_value:
            value: list[str] | str = _parse_inline_list_or_scalar(inline_value)
            index += 1
        else:
            value, consumed = _consume_block_list(lines[index + 1 :])
            index += 1 + consumed

        if key == "aliases":
            continue
        if key == "tags":
            tags = value if isinstance(value, list) else ([value] if value else [])
        else:
            properties[key] = value

    return tags, properties


def _folder_of(path: str) -> str:
    """Parent directory of a vault-relative path; "" at the vault root, no
    trailing slash (task card step 1, verbatim)."""
    folder = Path(path).parent.as_posix()
    return "" if folder == "." else folder


def note_version_from_raw(
    *, note_key: str, path: str, commit: str, first_add_time, raw_text: str
) -> NoteVersion:
    """Build one :class:`NoteVersion`, parsing ``raw_text`` (frontmatter
    included) exactly as ``snapshot.sync_index`` parses the same file off
    disk -- title/aliases/headings/chunks must agree with what the snapshot
    db already has for this note. ``.content`` is set to the
    frontmatter-stripped body (T02: "content（去 frontmatter 正文）"); tags
    and the rest of the frontmatter go to their own fields (see
    ``parse_frontmatter_tags_and_properties`` above).
    """
    with tempfile.TemporaryDirectory() as temp_dir:
        filename = Path(path).name or f"{note_key}.md"
        temp_path = Path(temp_dir) / filename
        temp_path.write_text(raw_text, encoding="utf-8")
        parsed = parse_markdown_note(temp_path)

    tags, properties = parse_frontmatter_tags_and_properties(raw_text)
    body = FRONTMATTER_RE.sub("", raw_text, count=1).strip()
    return NoteVersion(
        note_key=note_key,
        path=path,
        title=parsed.title,
        commit=commit,
        first_add_time=first_add_time,
        folder=_folder_of(path),
        tags=tags,
        aliases=list(parsed.aliases),
        properties=properties,
        content=body,
        char_count=len(body),
    )


def strip_leading_frontmatter(text: str) -> str:
    """``text`` minus a leading frontmatter block (``FRONTMATTER_RE``).

    A section's text has had trailing whitespace stripped by the parser, so a
    section that is *only* a frontmatter block ends in "---" with no newline,
    which ``FRONTMATTER_RE`` (needs "\\n" after the closing "---") would miss;
    one "\\n" is appended first so that case is stripped too.
    """
    return FRONTMATTER_RE.sub("", text if text.endswith("\n") else text + "\n", count=1)


def new_section_body_chars(text: str) -> int:
    """Body length of a section for the >=150 rule (T13, 主控 2026-11-30):
    drop a leading frontmatter block (``FRONTMATTER_RE``) first, then
    ``candidates.section_body_char_count`` (heading lines and all
    whitespace removed)."""
    return section_body_char_count(strip_leading_frontmatter(text))


def eligible_sections(
    sections: Sequence[SectionV2], *, min_body_chars: int = MIN_NEW_SECTION_BODY_CHARS
) -> list[SectionV2]:
    """The sections whose body reaches ``min_body_chars``, in document order."""
    return [section for section in sections if new_section_body_chars(section.text) >= min_body_chars]


def candidate_section_ref(db: Path, section_id: str) -> tuple[SectionRef, str]:
    """``(SectionRef, note path)`` for one library ``section_v2`` row."""
    connection = sqlite3.connect(db)
    try:
        row = connection.execute(
            "SELECT s.section_id, s.heading_path, s.start_line, s.end_line, s.text, s.char_count, n.path "
            "FROM section_v2 AS s JOIN note AS n ON n.note_id = s.note_id WHERE s.section_id = ?;",
            (section_id,),
        ).fetchone()
    finally:
        connection.close()
    if row is None:
        raise ValueError("build_pairs_v2: a recalled section_id has no section_v2 row in the snapshot db")
    section = SectionRef(
        section_id=row[0],
        heading_path=row[1] or "",
        start_line=row[2],
        end_line=row[3],
        text=row[4],
        char_count=row[5],
    )
    return section, row[6]
