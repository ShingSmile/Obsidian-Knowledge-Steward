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
import sqlite3
import tempfile
from typing import Sequence

from pydantic import BaseModel

from app.indexing.parser import FRONTMATTER_RE, parse_markdown_note
from app.indexing.models import ParsedNote
from app.relations import paths as relation_paths
from app.relations.contracts import NoteVersion, RecallChannelHit, RecallInfo
from app.relations.snapshot import DEFAULT_EMBED_CACHE_FILENAME, EmbedCache, cache_key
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
    canonical shared cache (``app.relations.paths.replay_dir() /
    "embed_cache.sqlite3"``) and the ``KS_RELATION_EMBED_MODEL`` env var --
    additive optional parameters beyond the task card's literal signature,
    needed because ``recall()`` has no ``ledger``/``run_id`` to make a
    live, billable embedding call with, so it can only ever *read* a
    cache; see the T05 task report for this.
    """
    cache = embed_cache
    owns_cache = cache is None
    if owns_cache:
        cache = EmbedCache(relation_paths.replay_dir() / DEFAULT_EMBED_CACHE_FILENAME)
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
