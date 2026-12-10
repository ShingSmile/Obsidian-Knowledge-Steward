"""T05 (second half): four-channel candidate recall + note-level RRF fusion.

See the task card
(``.handover/modules/relation/tasks/T05-快照索引与四路召回.md``) for the full
spec. ``recall()`` is a pure, offline function over a snapshot db built by
``snapshot.sync_index()``: it never calls the live embedding API itself (it
has no ``ledger``/``run_id`` to bill a real call to), so both the new
note's and the library's v2-segment vectors must already be warm in the
``EmbedCache`` it reads from (``snapshot.CachedEmbedder.embed()``, run by
the caller beforehand) -- if the new note's vectors are missing, this
raises rather than silently degrading to three channels (task card: "向量
接口不可用时报错停止，不降级成三路").

Four channels, each producing ``(note_id, score, detail)`` hits plus a
caller-visible rank; fused via note-level Reciprocal Rank Fusion
(``_RRF_K = 60``, distinct from the ``k`` parameter -- the final result
count):

- ``title``: title/alias/filename exact-match (after normalization) scores
  1.0, a >=4-char containment scores 0.5. Every match is kept (no top-N cut
  -- this is a precision-oriented signal, not a broad similarity scan).
- ``bm25``: queries the replay-only ``relation_note_fts`` table
  (``snapshot.py`` creates and populates it) with the new note's title's
  trigrams plus its body's 32 most frequent trigrams, OR'd together; top 20
  by ``bm25()``.
- ``vector``: cosine (dot product of unit-normalized vectors) between each
  of the new note's v2 segments and every library v2 segment, max per
  library note; top 20. Streams the library's ``chunk_v2`` rows off a
  cursor in bounded micro-batches and decodes each cached vector one at a
  time -- never materializes "all library vectors" as one Python list
  (task card: 0.9 GB RAM machine).
- ``link``: new note's own outlinks resolving to a library note; a library
  note's outlink resolving to the new note's title/alias (necessarily
  "dangling" in the snapshot, since the new note is never indexed into it);
  or >=2 outlink targets shared between the new note and a library note.
  Direct link (either direction) scores 1.0; shared-targets-only scores
  0.5. No top-N cut, same reasoning as the title channel.
"""
from __future__ import annotations

import array
from collections import Counter
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import tempfile
import threading
from typing import Sequence

import numpy as np
from pydantic import BaseModel

from app.indexing.parser import FRONTMATTER_RE, parse_markdown_note
from app.indexing.models import ParsedNote, SectionV2
from app.relations import paths as relation_paths
from app.relations.contracts import NoteVersion, RecallChannelHit, RecallInfo, SectionRef
from app.relations.snapshot import (
    DEFAULT_EMBED_CACHE_FILENAME,
    CachedEmbedder,
    EmbedCache,
    cache_key,
)
from app.tools.backlinks import normalize_wikilink_target

# RRF's smoothing constant (task card: "RRF（k=60）") -- NOT the same `k` as
# recall()'s own `k` parameter (how many fused candidates to return).
_RRF_K = 60
_BM25_TOP_N = 20
_VECTOR_TOP_N = 20
_BM25_TOP_TRIGRAMS = 32
_TITLE_CONTAINS_MIN_CHARS = 4
_VECTOR_LIBRARY_SCAN_BATCH_SIZE = 256

# Mirrors app.services.ingest_proposal.SEARCHABLE_TERM_RE / _normalize_title_token
# exactly, the same way app.relations.judges.rules.normalize_title_token does:
# reimplemented locally (not imported) so this offline module does not pull
# in ingest_proposal.py's app.config / app.context / DB-backed imports, and
# does not depend on judges/rules.py (a different, concurrently-developed
# task's file) either. Keep in sync if ingest_proposal.py's regex ever changes.
_SEARCHABLE_TERM_RE = re.compile(r"[0-9A-Za-z_一-鿿]+")


def normalize_title_token(value: str) -> str:
    """Casefolded concatenation of a title's alphanumeric/CJK runs."""
    return "".join(_SEARCHABLE_TERM_RE.findall(value)).casefold()


class CandidateHit(BaseModel):
    """One recalled-and-fused candidate for a new note."""

    note_key: str
    path: str
    recall: RecallInfo


@dataclass(frozen=True)
class _NoteRow:
    note_id: str
    path: str
    title: str
    aliases: tuple[str, ...]
    out_links: tuple[str, ...]


def recall(
    db: Path,
    new_note: NoteVersion,
    *,
    lineage_index: dict[str, str],
    k: int = 10,
    embed_cache: EmbedCache | None = None,
    embed_model: str | None = None,
) -> list[CandidateHit]:
    """Four-channel recall + note-level RRF fusion for ``new_note``.

    ``lineage_index`` maps the snapshot's current vault-relative note paths
    to their stable ``note_key`` (``snapshot.path_index_at``'s return
    value, built by the caller for the exact commit ``db`` was synced to --
    ``recall()`` itself has no repo path to resolve that from). ``k`` is
    how many fused candidates to return (default 10, task card).

    ``embed_cache`` / ``embed_model`` default to the replay dataset's
    canonical shared cache (``app.relations.paths.shared_dir() /
    "embed_cache.sqlite3"``) and the ``KS_RELATION_EMBED_MODEL`` env var --
    additive optional parameters beyond the task card's literal signature,
    needed because ``recall()`` has no ``ledger``/``run_id`` to make a
    live, billable embedding call with, so it can only ever *read* a
    cache; see the T05 task report for this.
    """
    cache = embed_cache
    owns_cache = cache is None
    if owns_cache:
        cache = EmbedCache(relation_paths.shared_dir() / DEFAULT_EMBED_CACHE_FILENAME)
    model = embed_model if embed_model is not None else os.environ.get("KS_RELATION_EMBED_MODEL", "")

    connection = sqlite3.connect(db)
    connection.row_factory = sqlite3.Row
    try:
        note_rows = _load_note_rows(connection)
        parsed_new_note = _parse_new_note(new_note)
        new_tokens = _identity_tokens(title=new_note.title, aliases=new_note.aliases, path=new_note.path)

        title_hits = _title_channel(new_tokens=new_tokens, note_rows=note_rows)
        link_hits = _link_channel(
            new_outlinks=parsed_new_note.wikilinks,
            new_tokens=new_tokens,
            note_rows=note_rows,
        )
        bm25_hits = _bm25_channel(connection, new_note=new_note)
        vector_hits = _vector_channel(connection, parsed_new_note=parsed_new_note, cache=cache, model=model)

        channel_hits: dict[str, list[RecallChannelHit]] = {}
        for channel_name, ranked in (
            ("title", title_hits),
            ("bm25", bm25_hits),
            ("vector", vector_hits),
            ("link", link_hits),
        ):
            for rank, (note_id, score, detail) in enumerate(ranked, start=1):
                channel_hits.setdefault(note_id, []).append(
                    RecallChannelHit(channel=channel_name, rank=rank, score=score, detail=detail)
                )

        rrf_scores = {
            note_id: sum(1.0 / (_RRF_K + hit.rank) for hit in hits)
            for note_id, hits in channel_hits.items()
        }

        # A new note is never synced into the snapshot db, so this is a
        # defensive invariant guard (task card acceptance point: "新笔记
        # 自身不会成为候选"), not expected to ever actually trigger.
        new_note_ids = {row.note_id for row in note_rows.values() if row.path == new_note.path}

        ordered_note_ids = sorted(
            (note_id for note_id in rrf_scores if note_id not in new_note_ids),
            key=lambda note_id: (-rrf_scores[note_id], note_id),
        )

        results: list[CandidateHit] = []
        for note_id in ordered_note_ids[:k]:
            row = note_rows[note_id]
            note_key = lineage_index.get(row.path)
            if note_key is None:
                raise ValueError(
                    f"recall: lineage_index has no note_key for indexed note_id={note_id!r}"
                )
            results.append(
                CandidateHit(
                    note_key=note_key,
                    path=row.path,
                    recall=RecallInfo(
                        fused_rank=len(results) + 1,
                        fused_score=rrf_scores[note_id],
                        channels=sorted(channel_hits[note_id], key=lambda hit: hit.channel),
                    ),
                )
            )
        return results
    finally:
        connection.close()
        if owns_cache:
            cache.close()


def _load_note_rows(connection: sqlite3.Connection) -> dict[str, _NoteRow]:
    rows: dict[str, _NoteRow] = {}
    cursor = connection.execute(
        "SELECT note_id, path, title, aliases_json, out_links_json FROM note ORDER BY note_id;"
    )
    for row in cursor:
        rows[row["note_id"]] = _NoteRow(
            note_id=row["note_id"],
            path=row["path"],
            title=row["title"],
            aliases=tuple(_json_str_list(row["aliases_json"])),
            out_links=tuple(_json_str_list(row["out_links_json"])),
        )
    return rows


def _json_str_list(raw: str) -> list[str]:
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return []
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, str)]


def _parse_new_note(new_note: NoteVersion) -> ParsedNote:
    """Parse the new note's content via a temp file.

    The new note is never in the snapshot db (task card: "新笔记不在快照库
    里，解析时写临时文件再走 parse_markdown_note"), so there is no on-disk
    path to hand ``parse_markdown_note`` directly.
    """
    with tempfile.TemporaryDirectory() as temp_dir:
        filename = Path(new_note.path).name or f"{new_note.note_key}.md"
        temp_path = Path(temp_dir) / filename
        temp_path.write_text(new_note.content, encoding="utf-8")
        return parse_markdown_note(temp_path)


def parse_new_note_stable(new_note: NoteVersion) -> ParsedNote:
    """Parse the new note at a *deterministic* path.

    ``parse_markdown_note`` hashes the absolute file path into every
    ``section_id`` / ``chunk_id``, so parsing through a random temp dir (as
    ``_parse_new_note`` does) gives different ids on every call. This writes
    the note to ``shared_dir()/newnote-parse/<note_key>/<vault path>``
    instead -- next to the vault clone, whose location the library's own
    section ids already depend on -- so the same note always yields the same
    section ids for a given replay root (T12/T13 use these ids as the new
    section's identity, and T13 hashes them into ``pair_id``).

    Deliberately not the system temp dir: that follows ``TMPDIR``, which
    would make a frozen dataset's ids depend on the shell it was built from,
    and would park private note text outside ``data/private``. The file is
    removed again right after parsing.
    """
    root = relation_paths.shared_dir() / "newnote-parse" / new_note.note_key
    target = root / (new_note.path or f"{new_note.note_key}.md")
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(new_note.content, encoding="utf-8")
        return parse_markdown_note(target)
    finally:
        shutil.rmtree(root, ignore_errors=True)


def _identity_tokens(*, title: str, aliases: Sequence[str], path: str) -> set[str]:
    """{title, filename, every alias}, each normalized; empty tokens dropped."""
    raw_values = [title, Path(path).stem, *aliases]
    tokens = {normalize_title_token(value) for value in raw_values}
    tokens.discard("")
    return tokens


# ---------------------------------------------------------------------------
# Title / alias channel
# ---------------------------------------------------------------------------


def _title_channel(
    *, new_tokens: set[str], note_rows: dict[str, _NoteRow]
) -> list[tuple[str, float, dict[str, object]]]:
    hits: list[tuple[str, float, dict[str, object]]] = []
    for note_id, row in note_rows.items():
        candidate_tokens = _identity_tokens(title=row.title, aliases=row.aliases, path=row.path)
        score, detail = _title_score(new_tokens, candidate_tokens)
        if score > 0:
            hits.append((note_id, score, detail))
    hits.sort(key=lambda item: (-item[1], item[0]))
    return hits


def _title_score(
    new_tokens: set[str], candidate_tokens: set[str]
) -> tuple[float, dict[str, object]]:
    if new_tokens & candidate_tokens:
        return 1.0, {"match_type": "equal"}
    for new_token in new_tokens:
        if len(new_token) < _TITLE_CONTAINS_MIN_CHARS:
            continue
        for candidate_token in candidate_tokens:
            if len(candidate_token) < _TITLE_CONTAINS_MIN_CHARS:
                continue
            if new_token in candidate_token or candidate_token in new_token:
                return 0.5, {"match_type": "contains"}
    return 0.0, {}


# ---------------------------------------------------------------------------
# BM25 channel (relation_note_fts, trigram)
# ---------------------------------------------------------------------------


def _unique_trigrams_in_order(text: str) -> list[str]:
    if len(text) < 3:
        return []
    seen: dict[str, None] = {}
    for index in range(len(text) - 2):
        seen.setdefault(text[index : index + 3], None)
    return list(seen.keys())


def _top_trigrams_by_frequency(text: str, *, limit: int) -> list[str]:
    if len(text) < 3:
        return []
    counts = Counter(text[index : index + 3] for index in range(len(text) - 2))
    return [trigram for trigram, _count in counts.most_common(limit)]


def _quote_fts5_phrase(term: str) -> str:
    return '"' + term.replace('"', '""') + '"'


def _bm25_query(new_note: NoteVersion) -> str | None:
    body = FRONTMATTER_RE.sub("", new_note.content, count=1)
    title_terms = _unique_trigrams_in_order(new_note.title)
    body_terms = _top_trigrams_by_frequency(body, limit=_BM25_TOP_TRIGRAMS)
    all_terms = list(dict.fromkeys([*title_terms, *body_terms]))
    if not all_terms:
        return None
    return " OR ".join(_quote_fts5_phrase(term) for term in all_terms)


def _bm25_channel(
    connection: sqlite3.Connection, *, new_note: NoteVersion
) -> list[tuple[str, float, dict[str, object]]]:
    query = _bm25_query(new_note)
    if query is None:
        return []
    cursor = connection.execute(
        """
        SELECT note_id, bm25(relation_note_fts) AS rank_score
        FROM relation_note_fts
        WHERE relation_note_fts MATCH ?
        ORDER BY rank_score ASC, note_id ASC
        LIMIT ?;
        """,
        (query, _BM25_TOP_N),
    )
    # SQLite's bm25() is "lower (more negative) is better"; negate so every
    # channel's `score` shares the same "higher is better" convention.
    return [
        (row["note_id"], -float(row["rank_score"]), {"bm25": float(row["rank_score"])})
        for row in cursor
    ]


# ---------------------------------------------------------------------------
# Vector channel (EmbedCache, streamed)
# ---------------------------------------------------------------------------


def _new_note_segment_vectors(
    parsed_new_note: ParsedNote, *, cache: EmbedCache, model: str
) -> list["array.array[float]"]:
    texts = [chunk.text for chunk in parsed_new_note.chunks_v2]
    if not texts:
        return []
    if not model:
        raise RuntimeError(
            "recall: no embed_model configured (KS_RELATION_EMBED_MODEL unset) -- "
            "cannot look up the new note's cached vectors."
        )
    keys = [cache_key(model, text) for text in texts]
    found = cache.get_many(keys)
    vectors = [found[key] for key in keys if key in found]
    if len(vectors) != len(texts):
        # The task card is explicit: a vector-channel failure must stop,
        # never silently degrade to the other three channels ("不降级成
        # 三路"). The caller is expected to have already warmed the new
        # note's vectors into `cache` via CachedEmbedder.embed() before
        # calling recall().
        raise RuntimeError(
            "recall: new note's v2 segment vectors are not fully cached "
            f"({len(vectors)}/{len(texts)} found) -- embed them first."
        )
    return vectors


def _dot(a: "array.array[float]", b: "array.array[float]") -> float:
    return sum(x * y for x, y in zip(a, b))


def _vector_channel(
    connection: sqlite3.Connection,
    *,
    parsed_new_note: ParsedNote,
    cache: EmbedCache,
    model: str,
) -> list[tuple[str, float, dict[str, object]]]:
    query_vectors = _new_note_segment_vectors(parsed_new_note, cache=cache, model=model)
    if not query_vectors:
        return []

    best_by_note: dict[str, float] = {}
    cursor = connection.execute("SELECT note_id, text FROM chunk_v2 ORDER BY note_id, chunk_id;")
    while True:
        batch = cursor.fetchmany(_VECTOR_LIBRARY_SCAN_BATCH_SIZE)
        if not batch:
            break
        keys = [cache_key(model, row["text"]) for row in batch]
        # Bounded micro-batch lookup -- never the whole library's keys in
        # one call, never all of its vectors held in memory at once.
        found = cache.get_many(keys)
        for row, key in zip(batch, keys):
            vector = found.get(key)
            if vector is None:
                # Should not happen after a complete sync_index() run; a
                # single missing library segment degrades gracefully
                # (that one segment just never contributes), unlike a
                # wholly-missing new note (see _new_note_segment_vectors).
                continue
            note_id = row["note_id"]
            best = best_by_note.get(note_id, float("-inf"))
            for query_vector in query_vectors:
                score = _dot(query_vector, vector)
                if score > best:
                    best = score
            best_by_note[note_id] = best

    ranked = sorted(best_by_note.items(), key=lambda item: (-item[1], item[0]))[:_VECTOR_TOP_N]
    return [(note_id, score, {"max_cosine": score}) for note_id, score in ranked]


# ---------------------------------------------------------------------------
# Link channel
# ---------------------------------------------------------------------------


def _normalized_leaf_tokens(raw_links: Sequence[str]) -> set[str]:
    tokens: set[str] = set()
    for raw_link in raw_links:
        normalized = normalize_wikilink_target(raw_link)
        if not normalized:
            continue
        leaf = normalized.rsplit("/", 1)[-1]
        token = normalize_title_token(leaf)
        if token:
            tokens.add(token)
    return tokens


def _link_channel(
    *,
    new_outlinks: Sequence[str],
    new_tokens: set[str],
    note_rows: dict[str, _NoteRow],
) -> list[tuple[str, float, dict[str, object]]]:
    new_note_targets = _normalized_leaf_tokens(new_outlinks)
    note_target_tokens = {
        note_id: _normalized_leaf_tokens(row.out_links) for note_id, row in note_rows.items()
    }

    hits: dict[str, dict[str, object]] = {}

    # (a) new note's own outlinks -> a library note's identity.
    for note_id, row in note_rows.items():
        candidate_tokens = _identity_tokens(title=row.title, aliases=row.aliases, path=row.path)
        if new_note_targets & candidate_tokens:
            hits.setdefault(note_id, {})["new_to_candidate"] = True

    # (b) a library note's outlink -> the new note's title/alias/filename
    # (necessarily "dangling" from the snapshot's point of view, since the
    # new note is never indexed into it).
    for note_id in note_rows:
        if note_target_tokens[note_id] & new_tokens:
            hits.setdefault(note_id, {})["candidate_to_new"] = True

    # (c) >=2 outlink targets shared between the new note and a library note.
    for note_id in note_rows:
        shared = new_note_targets & note_target_tokens[note_id]
        if len(shared) >= 2:
            hits.setdefault(note_id, {})["shared_outlink_count"] = len(shared)

    scored: list[tuple[str, float, dict[str, object]]] = []
    for note_id, detail in hits.items():
        direct = bool(detail.get("new_to_candidate") or detail.get("candidate_to_new"))
        score = 1.0 if direct else 0.5
        scored.append((note_id, score, detail))

    scored.sort(key=lambda item: (-item[1], item[0]))
    return scored


# ===========================================================================
# T12: section-level recall (four channels + section-level RRF)
# ===========================================================================
#
# Same four channels as ``recall()`` but the unit is one ``section_v2``
# section. Candidates are library sections; the new note's own sections are
# never candidates; "empty shell" library sections (heading only / almost no
# body) are excluded from every channel. Ties inside the title and link
# channels (very common: one heading text appears in 100+ notes) are broken
# by the candidate section's max cosine against the new section, then by
# ``section_id`` -- so the order never depends on id luck.

_SECTION_FTS_TOP_N = 20
# Rows of the float32 vector matrix widened to float64 at a time when scoring
# (16 MB per block at 1024 dims, plus one product buffer of the same size).
_SECTION_VECTOR_SCORE_BLOCK_ROWS = 2048
_NEG_INF = float("-inf")
_WIKILINK_RE = re.compile(r"\[\[([^\]]+)\]\]")
_MD_HEADING_LINE_RE = re.compile(r"^[ \t]{0,3}#{1,6}(?:[ \t].*)?$", re.MULTILINE)
_WHITESPACE_RE = re.compile(r"\s+")


class SectionHit(BaseModel):
    """One recalled-and-fused candidate section for a new section."""

    note_key: str
    section_id: str
    heading_path: str
    recall: RecallInfo


def section_ref_from_v2(section: SectionV2) -> SectionRef:
    """``SectionV2`` (parser output) -> ``SectionRef`` (data contract)."""
    return SectionRef(
        section_id=section.section_id,
        heading_path=section.heading_path or "",
        start_line=section.start_line,
        end_line=section.end_line,
        text=section.text,
        char_count=section.char_count,
    )


def section_body_char_count(text: str) -> int:
    """Characters left after dropping Markdown heading lines and all whitespace."""
    without_headings = _MD_HEADING_LINE_RE.sub("", text)
    return len(_WHITESPACE_RE.sub("", without_headings))


def is_empty_shell_section(text: str, *, min_body_chars: int = 10) -> bool:
    return section_body_char_count(text) < min_body_chars


def _heading_leaf(heading_path: str | None) -> str:
    return (heading_path or "").split(" > ")[-1]


def _section_wikilinks(text: str) -> list[tuple[str, str | None]]:
    """``[(target_leaf_token, heading_token_or_None)]`` for every wikilink in ``text``."""
    links: list[tuple[str, str | None]] = []
    for match in _WIKILINK_RE.findall(text):
        cleaned = match.split("|", 1)[0].strip()
        if not cleaned:
            continue
        target_part, has_hash, heading_part = cleaned.partition("#")
        normalized = normalize_wikilink_target(target_part)
        if not normalized:
            continue
        target_token = normalize_title_token(normalized.rsplit("/", 1)[-1])
        if not target_token:
            continue
        heading_token: str | None = None
        if has_hash:
            heading_token = normalize_title_token(heading_part) or None
        links.append((target_token, heading_token))
    return links


@dataclass(frozen=True)
class _SectionRow:
    section_id: str
    note_id: str
    heading_path: str
    leaf_token: str
    link_targets: frozenset[str]


def _load_candidate_sections(
    connection: sqlite3.Connection,
    *,
    excluded_note_ids: set[str],
    excluded_section_ids: set[str],
    min_body_chars: int,
) -> tuple[dict[str, _SectionRow], int]:
    """Eligible library sections + how many empty shells were excluded."""
    rows: dict[str, _SectionRow] = {}
    shells = 0
    cursor = connection.execute(
        "SELECT section_id, note_id, heading_path, text FROM section_v2 ORDER BY section_id;"
    )
    for row in cursor:
        if row["note_id"] in excluded_note_ids or row["section_id"] in excluded_section_ids:
            continue
        if is_empty_shell_section(row["text"], min_body_chars=min_body_chars):
            shells += 1
            continue
        heading_path = row["heading_path"] or ""
        rows[row["section_id"]] = _SectionRow(
            section_id=row["section_id"],
            note_id=row["note_id"],
            heading_path=heading_path,
            leaf_token=normalize_title_token(_heading_leaf(heading_path)),
            link_targets=frozenset(target for target, _h in _section_wikilinks(row["text"])),
        )
    return rows, shells


def count_empty_shell_sections(
    db: Path, *, min_candidate_body_chars: int = 10, excluded_note_paths: Sequence[str] = ()
) -> int:
    """How many library sections ``recall_sections`` would drop as empty shells."""
    connection = sqlite3.connect(db)
    connection.row_factory = sqlite3.Row
    try:
        excluded_ids = {
            row["note_id"]
            for row in connection.execute("SELECT note_id, path FROM note;")
            if row["path"] in set(excluded_note_paths)
        }
        _rows, shells = _load_candidate_sections(
            connection,
            excluded_note_ids=excluded_ids,
            excluded_section_ids=set(),
            min_body_chars=min_candidate_body_chars,
        )
        return shells
    finally:
        connection.close()


class SectionVectorIndex:
    """Every library segment's vector as one float32 matrix, plus the
    ``section_id`` each row belongs to.

    One row per ``chunk_v2`` segment, in ``section_id, chunk_id`` order; only
    segments with a cached vector get a row. Built by
    ``build_section_vector_index``; read-only afterwards, so one index can
    serve every ``recall_sections`` call against the same synced db.
    """

    def __init__(self, matrix: np.ndarray, section_ids: Sequence[str]) -> None:
        if matrix.ndim != 2 or matrix.dtype != np.float32 or matrix.shape[0] != len(section_ids):
            raise ValueError("SectionVectorIndex: need a 2-D float32 matrix with one section_id per row")
        self.matrix = matrix
        self.section_ids = tuple(section_ids)
        # Row -> position in ``_sections`` (distinct ids, first-seen order), for
        # the per-section max; does not rely on a section's rows being adjacent.
        positions: dict[str, int] = {}
        self._row_section = np.fromiter(
            (positions.setdefault(section_id, len(positions)) for section_id in self.section_ids),
            dtype=np.intp,
            count=len(self.section_ids),
        )
        self._sections = tuple(positions)


def build_section_vector_index(db: Path, *, cache: EmbedCache, model: str) -> SectionVectorIndex:
    """Read every cached library segment vector of ``db`` into a ``SectionVectorIndex``.

    Streams ``chunk_v2`` and the cache in bounded batches and copies each
    cached vector's float32 values straight into a preallocated matrix row
    (0.9 GB RAM machine: no Python list of all vectors). A segment with no
    cached vector gets no row.
    """
    connection = sqlite3.connect(db)
    connection.row_factory = sqlite3.Row
    try:
        # One read transaction: the row count that sizes the matrix and the
        # rows that fill it see the same chunk_v2.
        connection.execute("BEGIN;")
        total = connection.execute("SELECT COUNT(*) FROM chunk_v2;").fetchone()[0]
        matrix: np.ndarray | None = None
        section_ids: list[str] = []
        cursor = connection.execute("SELECT section_id, text FROM chunk_v2 ORDER BY section_id, chunk_id;")
        while True:
            batch = cursor.fetchmany(_VECTOR_LIBRARY_SCAN_BATCH_SIZE)
            if not batch:
                break
            keys = [cache_key(model, row["text"]) for row in batch]
            found = cache.get_many(keys)
            for row, key in zip(batch, keys):
                vector = found.get(key)
                if vector is None:
                    continue
                if matrix is None:
                    # The dimension is only known from the first cached vector.
                    matrix = np.empty((total, len(vector)), dtype=np.float32)
                elif len(vector) != matrix.shape[1]:
                    raise ValueError(
                        f"build_section_vector_index: cached vectors of different lengths "
                        f"({len(vector)} vs {matrix.shape[1]}) for model {model!r}"
                    )
                matrix[len(section_ids)] = np.frombuffer(vector, dtype=np.float32)
                section_ids.append(row["section_id"])
    finally:
        connection.close()
    if matrix is None:
        matrix = np.empty((0, 0), dtype=np.float32)
    return SectionVectorIndex(matrix[: len(section_ids)], section_ids)


def _section_vector_table(
    vector_index: SectionVectorIndex,
    *,
    query_vectors: list["array.array[float]"],
    eligible: dict[str, _SectionRow],
) -> dict[str, float]:
    """Max cosine of any query vector vs any segment, per eligible library section.

    A section with no embedded segment is simply absent from the table.

    Scores are float64, computed block by block (the float32 matrix is never
    widened whole): a float32 x float32 product is exact in float64, so the
    only difference from summing the products as Python floats (``_dot``) is
    the summation order, i.e. the last few bits -- a float32 dot product
    would differ around 1e-7 and could reorder near-ties. Each row is
    multiplied elementwise and summed on its own rather than through a BLAS
    matrix product, whose rounding may depend on where a row sits in the
    matrix, so two identical vectors always get bit-identical scores (an
    exact tie, as with ``_dot``).
    """
    matrix = vector_index.matrix
    rows, dim = matrix.shape
    if not query_vectors or rows == 0:
        return {}
    queries = [np.asarray(vector, dtype=np.float64) for vector in query_vectors]
    if any(query.shape != (dim,) for query in queries):
        raise ValueError(f"recall_sections: query vectors do not have the index's {dim} dimensions")

    row_best = np.full(rows, _NEG_INF)
    product = np.empty((min(rows, _SECTION_VECTOR_SCORE_BLOCK_ROWS), dim))
    for start in range(0, rows, _SECTION_VECTOR_SCORE_BLOCK_ROWS):
        block = matrix[start : start + _SECTION_VECTOR_SCORE_BLOCK_ROWS].astype(np.float64)
        block_product = product[: len(block)]
        best = row_best[start : start + len(block)]
        for query in queries:
            np.multiply(block, query, out=block_product)
            # fmax: a NaN score never becomes a row's max.
            np.fmax(best, block_product.sum(axis=1), out=best)
    section_best = np.full(len(vector_index._sections), _NEG_INF)
    np.maximum.at(section_best, vector_index._row_section, row_best)
    return {
        section_id: score
        for section_id, score in zip(vector_index._sections, section_best.tolist())
        if section_id in eligible
    }


@dataclass(frozen=True, eq=False)
class SectionRecallContext:
    """The part of ``recall_sections`` that does not depend on which new section
    is recalled: the note table, the candidate sections (the new note's own
    sections and empty shells already dropped), the vector matrix, and lookup
    tables derived from them for the channels.

    Read-only; valid for one db, one new note (by path) and one empty-shell
    threshold -- ``recall_sections`` raises ``ValueError`` on any other.
    Built by ``build_section_recall_context``.
    """

    db: Path  # resolved
    new_note_path: str
    min_candidate_body_chars: int
    note_rows: dict[str, _NoteRow]
    new_note_ids: frozenset[str]
    eligible: dict[str, _SectionRow]
    # Every note's {title, filename, aliases} tokens (title and link channels).
    identity_by_note: dict[str, frozenset[str]]
    # Eligible sections per note, in section_id order (link channel).
    sections_by_note: dict[str, tuple[_SectionRow, ...]]
    # None only in the one-off context recall_sections loads for itself when
    # given no vector_index: the matrix is then built after the new section's
    # vectors, as before.
    vector_index: SectionVectorIndex | None


@dataclass(frozen=True, eq=False)
class _LibraryRecallTables:
    """The library-only part of a ``SectionRecallContext``: candidate sections
    with only the empty shells dropped (no new note's sections removed yet)."""

    note_rows: dict[str, _NoteRow]
    eligible: dict[str, _SectionRow]
    identity_by_note: dict[str, frozenset[str]]
    sections_by_note: dict[str, tuple[_SectionRow, ...]]
    vector_index: SectionVectorIndex


class _LibraryRecallMemory:
    """This process's most recent ``_LibraryRecallTables`` -- one slot, in memory only."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.key: tuple[object, ...] | None = None
        self.tables: _LibraryRecallTables | None = None


_LIBRARY_RECALL_MEMORY = _LibraryRecallMemory()


def build_section_recall_context(
    db: Path,
    new_note: NoteVersion,
    *,
    cache: EmbedCache,
    model: str,
    min_candidate_body_chars: int = 10,
    reuse: bool = True,
) -> SectionRecallContext:
    """Load the per-new-note part of section recall once, for every section of ``new_note``.

    With ``reuse`` (the default) the library-only part -- note table, candidate
    sections, identity tables, vector matrix -- is remembered in this process
    (the most recent one only) and used again while the index db file, the
    vector cache file, ``model`` and ``min_candidate_body_chars`` are all
    unchanged. A file counts as changed when its fingerprint
    (``_sqlite_file_fingerprint``) differs; the fingerprints are taken before
    and after reading, and tables read while either file changed are returned
    but not remembered. ``reuse=False`` neither uses nor remembers anything.
    ``recall_sections`` without a context never touches this memory.
    """
    if not reuse:
        tables = _load_library_recall_tables(
            db, cache=cache, model=model, min_candidate_body_chars=min_candidate_body_chars
        )
        return _section_recall_context_from(
            tables, db=db, new_note=new_note, min_candidate_body_chars=min_candidate_body_chars
        )
    db_path = Path(db).resolve()
    cache_path = Path(cache.path).resolve()
    memory = _LIBRARY_RECALL_MEMORY
    with memory.lock:
        fingerprint = (_sqlite_file_fingerprint(db_path), _sqlite_file_fingerprint(cache_path))
        key = (db_path, cache_path, model, min_candidate_body_chars, fingerprint)
        if memory.key == key and memory.tables is not None:
            tables = memory.tables
        else:
            # Forget the old tables first: never two vector matrices in memory.
            memory.key = memory.tables = None
            tables = _load_library_recall_tables(
                db_path, cache=cache, model=model, min_candidate_body_chars=min_candidate_body_chars
            )
            if (_sqlite_file_fingerprint(db_path), _sqlite_file_fingerprint(cache_path)) == fingerprint:
                memory.key, memory.tables = key, tables
    return _section_recall_context_from(
        tables, db=db, new_note=new_note, min_candidate_body_chars=min_candidate_body_chars
    )


def _sqlite_file_fingerprint(path: Path) -> tuple[object, ...]:
    """What tells one state of a SQLite file from another, for ``build_section_recall_context``.

    Size, mtime (ns) and inode of the file, and its header's file change
    counter (bytes 24-27, bumped by every commit in rollback-journal mode, so
    two commits within one mtime tick, or a commit that leaves size and mtime
    as they were, still differ); plus the size and mtime of the ``-wal`` file
    when there is one (WAL-mode commits leave the main file alone until a
    checkpoint).
    """
    stat = os.stat(path)
    with open(path, "rb") as handle:
        handle.seek(24)
        change_counter = handle.read(4)
    try:
        wal = os.stat(f"{path}-wal")
    except FileNotFoundError:
        wal_state = None
    else:
        wal_state = (wal.st_size, wal.st_mtime_ns)
    return (stat.st_size, stat.st_mtime_ns, stat.st_ino, change_counter, wal_state)


def _load_library_recall_tables(
    db: Path, *, cache: EmbedCache, model: str, min_candidate_body_chars: int
) -> _LibraryRecallTables:
    connection = sqlite3.connect(db)
    connection.row_factory = sqlite3.Row
    try:
        note_rows = _load_note_rows(connection)
        eligible, _shells = _load_candidate_sections(
            connection,
            excluded_note_ids=set(),
            excluded_section_ids=set(),
            min_body_chars=min_candidate_body_chars,
        )
    finally:
        connection.close()
    return _LibraryRecallTables(
        note_rows=note_rows,
        eligible=eligible,
        identity_by_note={
            note_id: frozenset(_identity_tokens(title=row.title, aliases=row.aliases, path=row.path))
            for note_id, row in note_rows.items()
        },
        sections_by_note=_sections_by_note(eligible),
        vector_index=build_section_vector_index(db, cache=cache, model=model),
    )


def _section_recall_context_from(
    tables: _LibraryRecallTables, *, db: Path, new_note: NoteVersion, min_candidate_body_chars: int
) -> SectionRecallContext:
    """One new note's context over shared library tables: its own sections dropped, order kept."""
    new_note_ids = frozenset(row.note_id for row in tables.note_rows.values() if row.path == new_note.path)
    eligible = tables.eligible
    sections_by_note = tables.sections_by_note
    if new_note_ids:
        eligible = {sid: row for sid, row in eligible.items() if row.note_id not in new_note_ids}
        sections_by_note = {
            note_id: sections for note_id, sections in sections_by_note.items() if note_id not in new_note_ids
        }
    return SectionRecallContext(
        db=Path(db).resolve(),
        new_note_path=new_note.path,
        min_candidate_body_chars=min_candidate_body_chars,
        note_rows=tables.note_rows,
        new_note_ids=new_note_ids,
        eligible=eligible,
        identity_by_note=tables.identity_by_note,
        sections_by_note=sections_by_note,
        vector_index=tables.vector_index,
    )


def _load_section_recall_context(
    connection: sqlite3.Connection,
    *,
    db: Path,
    new_note_path: str,
    min_candidate_body_chars: int,
    vector_index: SectionVectorIndex | None,
) -> SectionRecallContext:
    note_rows = _load_note_rows(connection)
    new_note_ids = frozenset(row.note_id for row in note_rows.values() if row.path == new_note_path)
    # The library section that shares the new section's id is dropped per call
    # (recall_sections), so one table serves every section of the note.
    eligible, _shells = _load_candidate_sections(
        connection,
        excluded_note_ids=set(new_note_ids),
        excluded_section_ids=set(),
        min_body_chars=min_candidate_body_chars,
    )
    return SectionRecallContext(
        db=Path(db).resolve(),
        new_note_path=new_note_path,
        min_candidate_body_chars=min_candidate_body_chars,
        note_rows=note_rows,
        new_note_ids=new_note_ids,
        eligible=eligible,
        identity_by_note={
            note_id: frozenset(_identity_tokens(title=row.title, aliases=row.aliases, path=row.path))
            for note_id, row in note_rows.items()
        },
        sections_by_note=_sections_by_note(eligible),
        vector_index=vector_index,
    )


def _sections_by_note(eligible: dict[str, _SectionRow]) -> dict[str, tuple[_SectionRow, ...]]:
    grouped: dict[str, list[_SectionRow]] = {}
    for section in eligible.values():
        grouped.setdefault(section.note_id, []).append(section)
    return {note_id: tuple(sections) for note_id, sections in grouped.items()}


def _check_section_recall_context(
    context: SectionRecallContext,
    *,
    db: Path,
    new_note: NoteVersion,
    min_candidate_body_chars: int,
    vector_index: SectionVectorIndex | None,
) -> None:
    if context.new_note_path != new_note.path:
        raise ValueError("recall_sections: context was built for another new note")
    if context.min_candidate_body_chars != min_candidate_body_chars:
        raise ValueError(
            f"recall_sections: context was built with min_candidate_body_chars="
            f"{context.min_candidate_body_chars}, not {min_candidate_body_chars}"
        )
    if context.db != Path(db).resolve():
        raise ValueError("recall_sections: context was built for another index db")
    if vector_index is not None and vector_index is not context.vector_index:
        raise ValueError("recall_sections: vector_index is not the context's own matrix")


def recall_sections(
    db: Path,
    new_section: SectionRef,
    new_note: NoteVersion,
    *,
    lineage_index: dict[str, str],
    k: int = 10,
    max_per_note: int = 2,
    embed_cache: EmbedCache | None = None,
    embed_model: str | None = None,
    embedder: CachedEmbedder | None = None,
    min_candidate_body_chars: int = 10,
    vector_index: SectionVectorIndex | None = None,
    context: SectionRecallContext | None = None,
) -> list[SectionHit]:
    """Four-channel section-level recall + section-level RRF for ``new_section``.

    See the T12 task card. ``embedder`` (a ``CachedEmbedder``) embeds the new
    section's own segments, billing real calls to ``new_note.note_key``; when
    omitted, the segments must already be in ``embed_cache`` (else this
    raises -- never a silent three-channel degrade).

    ``vector_index`` is ``build_section_vector_index(db, ...)`` built once by
    a caller recalling many sections against the same synced ``db``; when
    omitted, one is built for this call and dropped. Same result either way.

    ``context`` is ``build_section_recall_context(db, new_note, ...)`` built
    once by a caller recalling several sections of one new note: it carries
    the note and candidate-section tables and the vector matrix (so
    ``vector_index`` must then be ``None`` or that same matrix). When
    omitted, the same tables are loaded for this call. Same result either way.
    """
    if context is not None:
        _check_section_recall_context(
            context,
            db=db,
            new_note=new_note,
            min_candidate_body_chars=min_candidate_body_chars,
            vector_index=vector_index,
        )
    cache = embed_cache
    owns_cache = cache is None
    if owns_cache:
        cache = EmbedCache(relation_paths.shared_dir() / DEFAULT_EMBED_CACHE_FILENAME)
    model = embed_model if embed_model is not None else os.environ.get("KS_RELATION_EMBED_MODEL", "")

    connection = sqlite3.connect(db)
    connection.row_factory = sqlite3.Row
    try:
        if context is None:
            context = _load_section_recall_context(
                connection,
                db=db,
                new_note_path=new_note.path,
                min_candidate_body_chars=min_candidate_body_chars,
                vector_index=vector_index,
            )
        note_rows = context.note_rows
        eligible = context.eligible
        sections_by_note = context.sections_by_note
        vector_index = context.vector_index
        # The library section with the caller's new-section id, if any, is not
        # a candidate (rarely present: a section id hashes the file it was
        # parsed from).
        if new_section.section_id in eligible:
            eligible = {sid: row for sid, row in eligible.items() if sid != new_section.section_id}
            sections_by_note = _sections_by_note(eligible)

        parsed_new_note = parse_new_note_stable(new_note)
        parsed_section = next(
            (s for s in parsed_new_note.sections_v2 if s.section_id == new_section.section_id), None
        ) or next(
            (
                s
                for s in parsed_new_note.sections_v2
                if (s.start_line, s.end_line, s.text)
                == (new_section.start_line, new_section.end_line, new_section.text)
            ),
            None,
        )
        if parsed_section is None:
            raise ValueError("recall_sections: new_section is not a section of new_note")
        # Library ids can never collide with the new note's (it is not indexed).
        new_section = new_section.model_copy(update={"section_id": parsed_section.section_id})
        query_vectors = _new_section_vectors(
            parsed_new_note,
            new_section=new_section,
            new_note_key=new_note.note_key,
            cache=cache,
            model=model,
            embedder=embedder,
        )
        cosine: dict[str, float] = {}
        if query_vectors:
            if vector_index is None:
                vector_index = build_section_vector_index(db, cache=cache, model=model)
            cosine = _section_vector_table(vector_index, query_vectors=query_vectors, eligible=eligible)

        def tie_key(section_id: str) -> tuple[float, str]:
            return (-cosine.get(section_id, _NEG_INF), section_id)

        new_note_tokens = _identity_tokens(title=new_note.title, aliases=new_note.aliases, path=new_note.path)
        new_leaf = normalize_title_token(_heading_leaf(new_section.heading_path))
        new_title_tokens = set(new_note_tokens)
        if new_leaf:
            new_title_tokens.add(new_leaf)

        title_hits = _section_title_channel(
            new_title_tokens=new_title_tokens,
            eligible=eligible,
            identity_by_note=context.identity_by_note,
            tie_key=tie_key,
        )
        bm25_hits = _section_bm25_channel(
            connection, new_section=new_section, new_note=new_note, eligible=eligible
        )
        vector_hits = [
            (section_id, score, {"max_cosine": score})
            for section_id, score in sorted(
                cosine.items(), key=lambda item: (-item[1], item[0])
            )[:_VECTOR_TOP_N]
        ]
        link_hits = _section_link_channel(
            new_section=new_section,
            new_note_tokens=new_note_tokens,
            eligible=eligible,
            sections_by_note=sections_by_note,
            identity_by_note=context.identity_by_note,
            cosine=cosine,
            tie_key=tie_key,
        )

        channel_hits: dict[str, list[RecallChannelHit]] = {}
        for channel_name, ranked in (
            ("title", title_hits),
            ("bm25", bm25_hits),
            ("vector", vector_hits),
            ("link", link_hits),
        ):
            for rank, (section_id, score, detail) in enumerate(ranked, start=1):
                # Every hit carries the candidate's max cosine when it has one,
                # whichever channel found it: a title- or BM25-only candidate
                # outside the vector top-N would otherwise have no similarity
                # on record, and dataset reports need it for every candidate.
                if section_id in cosine and "max_cosine" not in detail:
                    detail = {**detail, "max_cosine": cosine[section_id]}
                channel_hits.setdefault(section_id, []).append(
                    RecallChannelHit(channel=channel_name, rank=rank, score=score, detail=detail)
                )
        rrf_scores = {
            section_id: sum(1.0 / (_RRF_K + hit.rank) for hit in hits)
            for section_id, hits in channel_hits.items()
        }
        ordered = sorted(rrf_scores, key=lambda section_id: (-rrf_scores[section_id], section_id))

        results: list[SectionHit] = []
        per_note: Counter[str] = Counter()
        for section_id in ordered:
            if len(results) >= k:
                break
            section = eligible[section_id]
            if per_note[section.note_id] >= max_per_note:
                continue
            per_note[section.note_id] += 1
            row = note_rows[section.note_id]
            note_key = lineage_index.get(row.path)
            if note_key is None:
                raise ValueError(
                    f"recall_sections: lineage_index has no note_key for indexed note_id={section.note_id!r}"
                )
            results.append(
                SectionHit(
                    note_key=note_key,
                    section_id=section_id,
                    heading_path=section.heading_path,
                    recall=RecallInfo(
                        fused_rank=len(results) + 1,
                        fused_score=rrf_scores[section_id],
                        channels=sorted(channel_hits[section_id], key=lambda hit: hit.channel),
                    ),
                )
            )
        return results
    finally:
        connection.close()
        if owns_cache:
            cache.close()


def _new_section_vectors(
    parsed_new_note: ParsedNote,
    *,
    new_section: SectionRef,
    new_note_key: str,
    cache: EmbedCache,
    model: str,
    embedder: CachedEmbedder | None,
) -> list["array.array[float]"]:
    texts = [c.text for c in parsed_new_note.chunks_v2 if c.section_id == new_section.section_id]
    if not texts:
        return []
    if embedder is not None:
        return [
            array.array("f", vector) for vector in embedder.embed(texts, new_note_key=new_note_key)
        ]
    if not model:
        raise RuntimeError("recall_sections: no embed_model configured (KS_RELATION_EMBED_MODEL unset).")
    keys = [cache_key(model, text) for text in texts]
    found = cache.get_many(keys)
    if any(key not in found for key in keys):
        raise RuntimeError(
            "recall_sections: new section's segment vectors are not fully cached -- embed them first."
        )
    return [found[key] for key in keys]


def _section_title_channel(
    *,
    new_title_tokens: set[str],
    eligible: dict[str, _SectionRow],
    identity_by_note: dict[str, frozenset[str]],
    tie_key,  # noqa: ANN001
) -> list[tuple[str, float, dict[str, object]]]:
    hits: list[tuple[str, float, dict[str, object]]] = []
    for section_id, section in eligible.items():
        candidate_tokens = set(identity_by_note[section.note_id])
        if section.leaf_token:
            candidate_tokens.add(section.leaf_token)
        score, detail = _title_score(new_title_tokens, candidate_tokens)
        if score > 0:
            hits.append((section_id, score, detail))
    hits.sort(key=lambda item: (-item[1], *tie_key(item[0])))
    return hits


def _section_bm25_channel(
    connection: sqlite3.Connection,
    *,
    new_section: SectionRef,
    new_note: NoteVersion,
    eligible: dict[str, _SectionRow],
) -> list[tuple[str, float, dict[str, object]]]:
    heading_text = _heading_leaf(new_section.heading_path) or new_note.title
    title_terms = _unique_trigrams_in_order(heading_text)
    body_terms = _top_trigrams_by_frequency(new_section.text, limit=_BM25_TOP_TRIGRAMS)
    all_terms = list(dict.fromkeys([*title_terms, *body_terms]))
    if not all_terms:
        return []
    query = " OR ".join(_quote_fts5_phrase(term) for term in all_terms)
    cursor = connection.execute(
        """
        SELECT section_id, bm25(relation_section_fts) AS rank_score
        FROM relation_section_fts
        WHERE relation_section_fts MATCH ?
        ORDER BY rank_score ASC, section_id ASC;
        """,
        (query,),
    )
    hits: list[tuple[str, float, dict[str, object]]] = []
    for row in cursor:
        if row["section_id"] not in eligible:
            continue
        hits.append((row["section_id"], -float(row["rank_score"]), {"bm25": float(row["rank_score"])}))
        if len(hits) >= _SECTION_FTS_TOP_N:
            break
    return hits


def _section_link_channel(
    *,
    new_section: SectionRef,
    new_note_tokens: set[str],
    eligible: dict[str, _SectionRow],
    sections_by_note: dict[str, tuple[_SectionRow, ...]],
    identity_by_note: dict[str, frozenset[str]],
    cosine: dict[str, float],
    tie_key,  # noqa: ANN001
) -> list[tuple[str, float, dict[str, object]]]:
    new_links = _section_wikilinks(new_section.text)
    new_targets = {target for target, _h in new_links}

    hits: dict[str, dict[str, object]] = {}

    # (a) the new section's own links.
    for target, heading_token in new_links:
        for note_id, identity in identity_by_note.items():
            if target not in identity:
                continue
            sections = sections_by_note.get(note_id, ())
            if heading_token is not None:
                for section in sections:
                    if section.leaf_token == heading_token:
                        hits.setdefault(section.section_id, {})["new_to_candidate"] = "heading"
            elif sections:
                best = min(sections, key=lambda s: tie_key(s.section_id))
                if best.section_id in cosine:
                    hits.setdefault(best.section_id, {})["new_to_candidate"] = "note_nearest"

    # (b) a library section's link to the new note's title/alias/filename, and
    # (c) >=2 shared link targets.
    for section_id, section in eligible.items():
        if section.link_targets & new_note_tokens:
            hits.setdefault(section_id, {})["candidate_to_new"] = True
        shared = new_targets & section.link_targets
        if len(shared) >= 2:
            hits.setdefault(section_id, {})["shared_outlink_count"] = len(shared)

    scored: list[tuple[str, float, dict[str, object]]] = []
    for section_id, detail in hits.items():
        direct = bool(detail.get("new_to_candidate") or detail.get("candidate_to_new"))
        scored.append((section_id, 1.0 if direct else 0.5, detail))
    scored.sort(key=lambda item: (-item[1], *tie_key(item[0])))
    return scored
