"""T06: judge-facing materials for one candidate pair.

(T13 adds :func:`build_materials_v2` for v2 section pairs -- see its own
comment block at the end of this module; everything above it is the v1,
whole-note rule set and is unchanged.)

See the task card
(``.handover/modules/relation/tasks/T06-候选对构建与冻结.md``) for the full
spec. ``build_materials()`` builds the one :class:`Materials` object that a
``(new_note, candidate)`` pair freezes into its ``CandidatePair.materials``
-- the single shared starting point both the B and C judges read, computed
once here and never recomputed (task card: "材料包在构建时一次算好并冻结，
B 和 C 读同一份，保证起点一致").

Rules (task card "拟议变化", verbatim):

- ``new_note_text``: the new note's frontmatter-stripped body, truncated to
  :data:`_NEW_NOTE_MAX_CHARS` characters; ``new_note_truncated`` is ``True``
  whenever that truncation actually cut something off (strictly more than
  the limit -- exactly at the limit is not "超过"). Stripping frontmatter
  here is defensive: ``NoteVersion.content`` is already meant to be
  frontmatter-free (T02), so this is a no-op when that holds; it costs
  nothing to also do it here, and keeps this function correct regardless
  of what a caller's ``NoteVersion.content`` actually contains.
- ``candidate_summary``: the candidate's title, its first
  :data:`_SUMMARY_MAX_HEADINGS` headings (one per line, in document order,
  each indented two spaces per heading level below 1), and the first
  :data:`_SUMMARY_BODY_CHARS` characters of its frontmatter-stripped body.
- ``candidate_segments``: the candidate's ``chunk_v2`` segments (read from
  ``db`` -- already synced, and already embedded, by
  ``app.relations.snapshot.sync_index``; never re-chunked or re-embedded
  from scratch here), ranked by the highest cosine similarity to *any* of
  the new note's own v2-chunk paragraphs, top
  :data:`_CANDIDATE_SEGMENT_COUNT` kept, each truncated to
  :data:`_CANDIDATE_SEGMENT_MAX_CHARS` characters. Fewer than
  :data:`_CANDIDATE_SEGMENT_COUNT` are returned, never padded, whenever the
  candidate has fewer v2 chunks than that, or the new note has none at all
  (task card: "如实写少于...不补位", the same rule the task card applies to
  a note's candidate count, applied here to its segment count).

Both the new note's own paragraph vectors and the candidate's v2-chunk
vectors go through the one injected ``embedder.embed()`` -- the former with
``new_note_key=new_note.note_key`` (task card §6 reminder: "给新笔记自己的
段落算向量时一定传 new_note_key"), the latter without (a library note's
segments are always a one-off, unattributed cost, same as
``snapshot.sync_index``'s own indexing calls). In the real run both calls
land on an already-warm cache (the caller warms the new note's vectors
before calling ``recall()``, and the candidate's v2 chunks were already
embedded when its snapshot was synced), so neither makes a real network
call here in practice -- but this module never assumes that; it is correct,
and offline-testable, either way.
"""
from __future__ import annotations

from pathlib import Path
import re
import sqlite3
import tempfile
from typing import Sequence

from app.indexing.models import ParsedNote
from app.indexing.parser import FRONTMATTER_RE, parse_markdown_note
from app.relations.contracts import Materials, NoteVersion, SectionRef, Segment
from app.relations.snapshot import CachedEmbedder

_NEW_NOTE_MAX_CHARS = 3000
_SUMMARY_MAX_HEADINGS = 10
_SUMMARY_BODY_CHARS = 200
_CANDIDATE_SEGMENT_COUNT = 3
_CANDIDATE_SEGMENT_MAX_CHARS = 600

# A chunk_v2 row whose *entire* text is the note's frontmatter block, and
# nothing else. ``FRONTMATTER_RE`` (anchored to a mandatory "\n" after the
# closing "---", meant for a full document that keeps going) does not match
# here: a chunk's text already had trailing whitespace stripped by the
# chunker, so the closing "---" is the last thing in the string. Matched
# against ``text.strip()`` as a whole-string anchor (``\Z``), not a prefix
# substitution.
_FRONTMATTER_ONLY_RE = re.compile(r"^---\n.*?\n---\s*\Z", re.DOTALL)


def _strip_frontmatter(text: str) -> str:
    return FRONTMATTER_RE.sub("", text, count=1)


def _is_frontmatter_only_chunk(text: str) -> bool:
    """True when a candidate's ``chunk_v2`` row is nothing but frontmatter.

    A pre-existing ``app.indexing.parser`` behaviour (not changed here --
    same "do not touch parser.py" boundary T05 already drew for its own,
    different parser quirk): when a note's body starts with a heading, the
    v2 chunker puts the note's frontmatter into its own, unheaded chunk
    rather than attaching it to the first real section. Surfacing that
    chunk's raw YAML as a "relevant candidate segment" to a judge would be
    pure noise, so it is excluded here, before ranking -- this never
    changes what gets indexed or embedded, only what this module is
    willing to pick as a judge-facing segment.
    """
    return bool(_FRONTMATTER_ONLY_RE.match(text.strip()))


def _parse_note_text(content: str, *, path: str, note_key: str) -> ParsedNote:
    """Parse note text via a throwaway temp file.

    Neither the new note nor a candidate is an on-disk file by the time
    this runs (both are already-read ``NoteVersion.content`` strings), so
    there is no real path to hand ``parse_markdown_note`` directly -- same
    workaround as ``app.relations.candidates._parse_new_note`` and
    ``eval/relations/recall_debug.py``'s ``_build_new_note``, duplicated
    here (not imported) since that helper is private to ``candidates.py``.
    """
    with tempfile.TemporaryDirectory() as temp_dir:
        filename = Path(path).name or f"{note_key}.md"
        temp_path = Path(temp_dir) / filename
        temp_path.write_text(content, encoding="utf-8")
        return parse_markdown_note(temp_path)


def _new_note_text(new_note: NoteVersion) -> tuple[str, bool]:
    body = _strip_frontmatter(new_note.content).strip()
    if len(body) > _NEW_NOTE_MAX_CHARS:
        return body[:_NEW_NOTE_MAX_CHARS], True
    return body, False


def _indent_heading(level: int, text: str) -> str:
    return "  " * max(level - 1, 0) + text


def _candidate_summary(candidate: NoteVersion, parsed: ParsedNote) -> str:
    lines = [candidate.title]
    lines.extend(
        _indent_heading(heading.level, heading.text)
        for heading in parsed.headings[:_SUMMARY_MAX_HEADINGS]
    )
    body = _strip_frontmatter(candidate.content).strip()
    lines.append(body[:_SUMMARY_BODY_CHARS])
    return "\n".join(lines)


def _dot(a: Sequence[float], b: Sequence[float]) -> float:
    return sum(x * y for x, y in zip(a, b))


class _CandidateChunkRow:
    __slots__ = ("text", "heading_path", "start_line", "end_line")

    def __init__(self, text: str, heading_path: str | None, start_line: int, end_line: int) -> None:
        self.text = text
        self.heading_path = heading_path
        self.start_line = start_line
        self.end_line = end_line


def _candidate_chunk_rows(db: Path, candidate_path: str) -> list[_CandidateChunkRow]:
    """The candidate's ``chunk_v2`` rows, in document order.

    Reads from ``db`` rather than re-parsing ``candidate.content`` from
    scratch: ``db`` is the snapshot that ``app.relations.snapshot.sync_index``
    already built (and already embedded) for this exact commit, including
    the line-range fix for the handful of chunks a pre-existing parser bug
    would otherwise give an invalid ``end_line`` (see ``snapshot.py``'s
    ``_clamp_malformed_chunk_records``) -- re-parsing here would silently
    lose that fix.
    """
    connection = sqlite3.connect(db)
    try:
        note_row = connection.execute(
            "SELECT note_id FROM note WHERE path = ?;", (candidate_path,)
        ).fetchone()
        if note_row is None:
            # Deliberately does not include `candidate_path` in the message
            # (privacy: stdout/reports never carry a note's path).
            raise ValueError(
                "build_materials: no snapshot note row for the candidate's path (lookup failed) "
                "-- was it synced into `db` at this commit?"
            )
        note_id = note_row[0]
        cursor = connection.execute(
            "SELECT text, heading_path, start_line, end_line FROM chunk_v2 "
            "WHERE note_id = ? ORDER BY chunk_ordinal ASC;",
            (note_id,),
        )
        return [
            _CandidateChunkRow(row[0], row[1], row[2], row[3])
            for row in cursor.fetchall()
            if not _is_frontmatter_only_chunk(row[0])
        ]
    finally:
        connection.close()


def _candidate_segments(
    new_note: NoteVersion,
    candidate: NoteVersion,
    *,
    db: Path,
    embedder: CachedEmbedder,
) -> list[Segment]:
    new_parsed = _parse_note_text(new_note.content, path=new_note.path, note_key=new_note.note_key)
    new_texts = [chunk.text for chunk in new_parsed.chunks_v2]
    if not new_texts:
        return []
    new_vectors = embedder.embed(new_texts, new_note_key=new_note.note_key)

    rows = _candidate_chunk_rows(db, candidate.path)
    if not rows:
        return []
    candidate_vectors = embedder.embed([row.text for row in rows])

    scored = [
        (max(_dot(vector, new_vector) for new_vector in new_vectors), row)
        for row, vector in zip(rows, candidate_vectors)
    ]
    # Stable sort: ties keep the original (chunk_ordinal-ascending,
    # i.e. document order) order, for a fully deterministic result.
    scored.sort(key=lambda item: -item[0])

    return [
        Segment(
            source="candidate",
            heading_path=row.heading_path,
            start_line=row.start_line,
            end_line=row.end_line,
            text=row.text[:_CANDIDATE_SEGMENT_MAX_CHARS],
        )
        for _score, row in scored[:_CANDIDATE_SEGMENT_COUNT]
    ]


def build_materials(
    new_note: NoteVersion,
    candidate: NoteVersion,
    *,
    db: Path,
    embedder: CachedEmbedder,
) -> Materials:
    """Build the one frozen :class:`Materials` object for this pair."""
    new_text, truncated = _new_note_text(new_note)
    candidate_parsed = _parse_note_text(candidate.content, path=candidate.path, note_key=candidate.note_key)
    return Materials(
        new_note_text=new_text,
        new_note_truncated=truncated,
        candidate_summary=_candidate_summary(candidate, candidate_parsed),
        candidate_segments=_candidate_segments(new_note, candidate, db=db, embedder=embedder),
    )


# ===========================================================================
# T13: v2 (section-pair) materials
# ===========================================================================
#
# The judgment unit is one (new section, candidate section) pair. Rules (T13
# task card "拟议变化", verbatim):
#
# - ``new_note_text``: the new SECTION's text, cut to
#   :data:`_V2_SECTION_MAX_CHARS`; ``new_note_truncated`` is True only when
#   something was actually cut (strictly longer than the limit).
# - ``new_outline``: the new note's title + its first
#   :data:`_V2_OUTLINE_MAX_HEADINGS` headings (same one-per-line, two-spaces-
#   per-level indentation as v1's ``candidate_summary``).
# - ``candidate_summary``: the candidate note's title + its first
#   :data:`_V2_OUTLINE_MAX_HEADINGS` headings (no body preview -- the
#   candidate section itself is in ``candidate_segments``).
# - ``candidate_segments``: exactly one segment, the candidate SECTION's text
#   cut to :data:`_V2_SECTION_MAX_CHARS` (no separate truncation flag exists
#   in the contract for this side).
#
# Section texts are used exactly as the pair's ``SectionRef`` carries them,
# so the judge reads the same text the annotation page shows. No db / vector
# access: everything comes from the two notes and the two sections.

_V2_SECTION_MAX_CHARS = 1500
_V2_OUTLINE_MAX_HEADINGS = 20


def _note_outline(note: NoteVersion) -> str:
    parsed = _parse_note_text(note.content, path=note.path, note_key=note.note_key)
    lines = [note.title]
    lines.extend(
        _indent_heading(heading.level, heading.text)
        for heading in parsed.headings[:_V2_OUTLINE_MAX_HEADINGS]
    )
    return "\n".join(lines)


def build_materials_v2(
    new_note: NoteVersion,
    new_section: SectionRef,
    candidate: NoteVersion,
    candidate_section: SectionRef,
) -> Materials:
    """Build the one frozen v2 :class:`Materials` object for a section pair."""
    new_text = new_section.text
    truncated = len(new_text) > _V2_SECTION_MAX_CHARS
    return Materials(
        new_note_text=new_text[:_V2_SECTION_MAX_CHARS],
        new_note_truncated=truncated,
        new_outline=_note_outline(new_note),
        candidate_summary=_note_outline(candidate),
        candidate_segments=[
            Segment(
                source="candidate",
                heading_path=candidate_section.heading_path or None,
                start_line=candidate_section.start_line,
                end_line=candidate_section.end_line,
                text=candidate_section.text[:_V2_SECTION_MAX_CHARS],
            )
        ],
    )
