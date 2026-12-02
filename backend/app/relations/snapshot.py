"""T05 (first half): snapshot checkout/sync and the content-addressed vector cache.

See the task card
(``.handover/modules/relation/tasks/T05-快照索引与四路召回.md``) for the full
spec this implements. This module owns:

- ``checkout``: move the replay clone's working tree to one commit.
- ``sync_index``: bring a snapshot SQLite index up to date with whatever is
  currently checked out, reusing ``app.indexing.parser``/``store``'s
  ``parse_markdown_note`` / ``build_note_record`` / ``sync_note_and_v2_index``
  for the ``note`` + ``section_v2`` + ``chunk_v2`` tables, plus a new
  note-level ``relation_note_fts`` table (trigram-tokenized; this module's
  BM25 recall channel in ``candidates.py`` queries it) that only ever exists
  in the replay db -- it is created here directly, never added to
  ``app.indexing.store``'s product migrations.
- ``EmbedCache`` / ``CachedEmbedder``: a content-addressed (``sha256(model +
  "\\n" + text)``) float32 vector cache plus a cost-ledgered wrapper around
  ``app.retrieval.embeddings.embed_texts`` that only ever calls it for cache
  misses.
- ``commit_time_of`` / ``path_index_at``: resolve a lineage map
  (``app.relations.timeline.build_lineage``'s output) into the
  ``path -> note_key`` index ``candidates.recall()`` needs to attach a
  stable, rename-proof note_key to each snapshot-db row.

Deliberately does *not* touch the v1 ``chunk`` table, ``chunk_fts``,
``chunk_fts_v2`` or ``chunk_embedding_v2`` -- none of those are reused here
(the task card is explicit that vectors live only in the cache below, never
in the JSON-encoded ``chunk_embedding_v2`` product table), so this module
never calls ``sync_note_and_chunks``, ``rebuild_chunk_fts_index``,
``rebuild_chunk_fts_v2_index``, ``build_chunk_v2_embedding_records`` or
``upsert_chunk_v2_embeddings``.
"""
from __future__ import annotations

import array
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timezone
import hashlib
import math
import os
from pathlib import Path
import sqlite3
import subprocess
import time
from typing import Iterator, Literal

from app.config import get_settings
from app.indexing.parser import FRONTMATTER_RE, parse_markdown_note
from app.indexing.store import (
    ChunkV2Record,
    build_chunk_v2_records,
    build_note_record,
    build_section_v2_records,
    connect_sqlite,
    initialize_index_db,
    normalize_note_path,
    sync_note_and_v2_index,
)
from app.relations.ledger import Ledger, record_embedding_usage
from app.relations.timeline import NoteLineage
from app.retrieval.embeddings import EmbeddingBatchResult, EmbeddingProviderTarget, embed_texts

# Default location for the replay dataset's single shared vector cache
# (T11 rework): "data/private/replay/shared/embed_cache.sqlite3", i.e.
# ``app.relations.paths.shared_dir() / DEFAULT_EMBED_CACHE_FILENAME`` -- one
# cache shared by every dataset version (v1, v2, ...), not forked per
# version. Kept as a plain filename constant here (not importing
# ``paths.shared_dir``) so this module stays usable regardless of which
# directory convention a caller resolves, without guessing at one itself.
DEFAULT_EMBED_CACHE_FILENAME = "embed_cache.sqlite3"

_RELATION_NOTE_FTS_DDL = """
CREATE VIRTUAL TABLE IF NOT EXISTS relation_note_fts USING fts5(
    note_id UNINDEXED,
    title,
    body,
    tokenize = 'trigram'
);
"""

# T12: section-level FTS (replay db only, never a product migration). One row
# per ``section_v2`` section; ``heading`` is its heading_path ('' when None).
_RELATION_SECTION_FTS_DDL = """
CREATE VIRTUAL TABLE IF NOT EXISTS relation_section_fts USING fts5(
    section_id UNINDEXED,
    note_id UNINDEXED,
    heading,
    body,
    tokenize = 'trigram'
);
"""

_CACHE_TABLE_DDL = """
CREATE TABLE IF NOT EXISTS embedding_cache (
    cache_key TEXT PRIMARY KEY,
    dim INTEGER NOT NULL,
    vector BLOB NOT NULL
);
"""

# SQLite's variable-count limit is in the tens of thousands by default on
# this machine's sqlite3 build, but batching the IN-clause defensively
# means EmbedCache.get_many never depends on that -- and never builds one
# Python list out of "the whole library's keys" either.
_CACHE_SQL_IN_CLAUSE_BATCH_SIZE = 500

# Task card: "每批文本别太多（例如 16 条）" for real embedding calls.
_EMBED_BATCH_SIZE = 16
# 1 initial attempt + 3 retries, exponential backoff (1s/2s/4s). The task
# card asks specifically for 429/5xx retry; app.retrieval.embeddings'
# EmbeddingBatchResult does not expose the HTTP status code of a failed
# attempt (it collapses every failure into `disabled_reason`), so this
# retries on *any* failed attempt rather than only 429/5xx -- see the T05
# task report for this simplification.
_EMBED_MAX_ATTEMPTS = 4
_EMBED_RETRY_BASE_DELAY_SECONDS = 1.0


def checkout(clone: Path, commit: str) -> None:
    """``git -C <clone> checkout -q --detach <commit>``, verbatim."""
    subprocess.run(
        ["git", "-C", str(clone), "checkout", "-q", "--detach", commit],
        check=True,
        capture_output=True,
        text=True,
    )


@dataclass(frozen=True)
class SyncStats:
    """Counts from one ``sync_index`` call, for CLI/report output."""

    scanned_notes: int
    created_notes: int
    updated_notes: int
    skipped_unchanged_notes: int
    deleted_notes: int
    embedded_segment_count: int
    cached_segment_count: int
    # Count of chunk_v2 records whose end_line was clamped to start_line --
    # see _clamp_malformed_chunk_records' docstring. Expected to be zero:
    # the app.indexing.parser pseudo-section line-number bug that used to
    # produce such chunks was fixed in W1 (2026-12-01); the clamp stays as a
    # safety net, so non-zero means a new parser line-number regression. The
    # text itself is kept and indexed/embedded normally -- only the
    # line-number metadata is corrected.
    clamped_chunk_count: int = 0
    # T12: rows written into ``relation_section_fts`` for notes that already
    # had ``section_v2`` rows but none in the FTS table (an older replay db,
    # or unchanged notes skipped by the content-hash check).
    section_fts_backfilled_rows: int = 0


def sync_index(
    db: Path,
    worktree: Path,
    *,
    exclude_dirs: Sequence[str],
    embedder: "CachedEmbedder",
) -> SyncStats:
    """Bring ``db``'s snapshot index up to date with ``worktree``'s checkout.

    For every ``*.md`` file under ``worktree`` (skipping any path with an
    ``exclude_dirs`` entry as an ancestor directory component -- same
    semantics as ``app.relations.timeline``'s own exclude-dir filter, just
    applied per-path during the walk rather than per-lineage): a note whose
    raw-text sha1 matches the row already in ``db`` is skipped outright
    (task card: "内容哈希没变的笔记跳过"); otherwise it is parsed, synced
    into ``note``/``section_v2``/``chunk_v2`` (reusing
    ``parse_markdown_note`` / ``build_note_record`` /
    ``sync_note_and_v2_index``), its ``relation_note_fts`` row is replaced,
    and its v2 chunk texts are handed to ``embedder.embed()`` (cache misses
    only trigger a real call -- see ``CachedEmbedder``).

    After every current file has been synced or skipped, any ``note`` row
    whose path was *not* seen this pass is deleted (task card: "删除库里有、
    快照里没有的笔记"), along with its ``relation_note_fts`` row (FTS5 has
    no foreign key to cascade that automatically).
    """
    worktree = Path(worktree).resolve()
    initialize_index_db(db)
    connection = connect_sqlite(db)
    try:
        _ensure_relation_note_fts(connection)
        _ensure_relation_section_fts(connection)

        markdown_paths = sorted(
            path
            for path in worktree.rglob("*.md")
            if not _is_excluded(path, worktree=worktree, exclude_dirs=exclude_dirs)
        )

        seen_paths: set[str] = set()
        created_notes = 0
        updated_notes = 0
        skipped_unchanged_notes = 0
        clamped_chunk_count = 0

        for note_path in markdown_paths:
            normalized_path = normalize_note_path(note_path, vault_root=worktree)
            seen_paths.add(normalized_path)

            raw_text = note_path.read_text(encoding="utf-8")
            content_hash = hashlib.sha1(raw_text.encode("utf-8")).hexdigest()

            existing_row = connection.execute(
                "SELECT content_hash FROM note WHERE path = ?;",
                (normalized_path,),
            ).fetchone()
            if existing_row is not None and existing_row["content_hash"] == content_hash:
                skipped_unchanged_notes += 1
                continue

            parsed_note = parse_markdown_note(note_path)
            note_record = build_note_record(note_path, parsed_note, vault_root=worktree)

            section_records = build_section_v2_records(note_record.note_id, parsed_note)
            chunk_records, clamped = _clamp_malformed_chunk_records(
                build_chunk_v2_records(note_record.note_id, parsed_note)
            )
            clamped_chunk_count += clamped
            sync_result = sync_note_and_v2_index(
                connection,
                note_record=note_record,
                section_records=section_records,
                chunk_records=chunk_records,
            )
            if sync_result.note_created:
                created_notes += 1
            else:
                updated_notes += 1

            _sync_relation_section_fts_rows(
                connection,
                note_id=sync_result.note_id,
                sections=[
                    (record.section_id, record.heading_path or "", record.text)
                    for record in section_records
                ],
            )

            body = FRONTMATTER_RE.sub("", raw_text, count=1)
            _sync_relation_note_fts_row(
                connection,
                note_id=sync_result.note_id,
                title=note_record.title,
                body=body,
            )

            texts = [chunk.text for chunk in chunk_records]
            if texts:
                embedder.embed(texts)

        deleted_notes = _delete_missing_notes(connection, seen_paths=seen_paths)
        section_fts_backfilled_rows = _backfill_relation_section_fts(connection)

        return SyncStats(
            scanned_notes=len(markdown_paths),
            created_notes=created_notes,
            updated_notes=updated_notes,
            skipped_unchanged_notes=skipped_unchanged_notes,
            deleted_notes=deleted_notes,
            # `embedder` only needs to satisfy `.embed(texts)` to be usable
            # here; the cache_hit_count/cache_miss_count counters are a
            # CachedEmbedder-specific bonus for this stats line, so a
            # minimal duck-typed embedder without them still works (reports
            # 0 rather than raising AttributeError).
            embedded_segment_count=getattr(embedder, "cache_miss_count", 0),
            cached_segment_count=getattr(embedder, "cache_hit_count", 0),
            clamped_chunk_count=clamped_chunk_count,
            section_fts_backfilled_rows=section_fts_backfilled_rows,
        )
    finally:
        connection.close()


def _clamp_malformed_chunk_records(
    chunk_records: list[ChunkV2Record],
) -> tuple[list[ChunkV2Record], int]:
    """Clamp ``end_line`` to ``start_line`` for any chunk with ``end_line < start_line``.

    Discovered running this module against the real replay vault (2026-11-27
    T05 task report): a bug in ``app.indexing.parser``'s v2 chunker. The
    root cause (corrected in W1, 2026-12-01; the original note here blamed
    merging non-contiguous sections, which was wrong): a section longer than
    ``section_max_chars`` is split into pseudo sections whose ``text`` is
    their text blocks re-joined with one blank line, and the chunker then
    re-split that joined text with ``_split_section_text_blocks``, deriving
    each block's line number as ``section.start_line + offset``. Wherever the
    original file had no blank line between two blocks (a paragraph followed
    directly by a list) the derived numbers ran too high, wherever it had
    several blank lines they ran too low, and the last block's end line was
    still forced to the pseudo section's real end line -- so a chunk could
    come out with ``end_line < start_line``. That violates ``chunk_v2``'s
    ``CHECK (end_line >= start_line)`` and would otherwise abort the whole
    sync. Affected ~15 of several thousand chunks across 490 real notes at
    commit ac21694 -- always a chunk with a non-zero ``overlap_prefix_chars``
    (i.e. one that absorbed the previous chunk's overlap tail), never a
    ``section_v2`` row.

    2026-11-27 审查补充 (task card §6): the first version of this function
    *dropped* these chunks; review correctly called that out as silently
    losing content from the index. This version keeps every chunk -- its
    ``text`` (and everything else) is untouched, only the invalid
    ``end_line`` is corrected to equal ``start_line`` so the row satisfies
    the CHECK constraint -- so the clamped chunk still gets indexed into
    ``chunk_v2``, still gets a ``relation_note_fts`` contribution via its
    note's body, and still gets embedded like any other chunk; only its
    *line-range metadata* is approximate (collapsed to a single line)
    rather than the (unrecoverable, given the upstream bug) true range.

    This started as a narrow, caller-side workaround (T05 left the parser
    out of scope). The product-side fix landed in W1 (2026-12-01):
    pseudo-section chunks now reuse the text blocks the pseudo section was
    cut from, with their real line numbers, so this function is expected to
    clamp nothing. It is kept only as a safety net; its behaviour is
    unchanged.
    """
    fixed: list[ChunkV2Record] = []
    clamped = 0
    for record in chunk_records:
        if record.end_line < record.start_line:
            fixed.append(replace(record, end_line=record.start_line))
            clamped += 1
        else:
            fixed.append(record)
    return fixed, clamped


def _ensure_relation_note_fts(connection: sqlite3.Connection) -> None:
    """Create the replay-only ``relation_note_fts`` table if missing.

    A direct ``CREATE VIRTUAL TABLE``, not an entry in
    ``app.indexing.store.MIGRATIONS``: the task card is explicit that this
    table only ever exists in the replay db, never in the product
    schema/migrations ("新表只在回放库，不进产品迁移").
    """
    with connection:
        connection.execute(_RELATION_NOTE_FTS_DDL)


def _sync_relation_note_fts_row(
    connection: sqlite3.Connection, *, note_id: str, title: str, body: str
) -> None:
    """Replace ``note_id``'s row (FTS5 has no native upsert)."""
    with connection:
        connection.execute("DELETE FROM relation_note_fts WHERE note_id = ?;", (note_id,))
        connection.execute(
            "INSERT INTO relation_note_fts (note_id, title, body) VALUES (?, ?, ?);",
            (note_id, title, body),
        )


def _ensure_relation_section_fts(connection: sqlite3.Connection) -> None:
    with connection:
        connection.execute(_RELATION_SECTION_FTS_DDL)


def _sync_relation_section_fts_rows(
    connection: sqlite3.Connection,
    *,
    note_id: str,
    sections: Sequence[tuple[str, str, str]],
) -> None:
    """Replace every section row of ``note_id`` (delete first, then insert).

    ``sections`` is ``(section_id, heading_path_or_empty, text)``.
    """
    with connection:
        connection.execute("DELETE FROM relation_section_fts WHERE note_id = ?;", (note_id,))
        connection.executemany(
            "INSERT INTO relation_section_fts (section_id, note_id, heading, body) VALUES (?, ?, ?, ?);",
            [(section_id, note_id, heading, text) for section_id, heading, text in sections],
        )


def _backfill_relation_section_fts(connection: sqlite3.Connection) -> int:
    """Fill ``relation_section_fts`` for notes that have sections but no FTS rows.

    ``sync_index`` skips notes whose content hash is unchanged, so a replay
    db built before T12 would otherwise never get section rows for them.
    Returns the number of FTS rows written.
    """
    have = {row[0] for row in connection.execute("SELECT DISTINCT note_id FROM relation_section_fts;")}
    wanted = [row[0] for row in connection.execute("SELECT DISTINCT note_id FROM section_v2 ORDER BY note_id;")]
    written = 0
    for note_id in wanted:
        if note_id in have:
            continue
        rows = connection.execute(
            "SELECT section_id, COALESCE(heading_path, ''), text FROM section_v2 "
            "WHERE note_id = ? ORDER BY section_ordinal;",
            (note_id,),
        ).fetchall()
        _sync_relation_section_fts_rows(
            connection, note_id=note_id, sections=[(r[0], r[1], r[2]) for r in rows]
        )
        written += len(rows)
    return written


def _delete_missing_notes(connection: sqlite3.Connection, *, seen_paths: set[str]) -> int:
    rows = connection.execute("SELECT note_id, path FROM note ORDER BY note_id;").fetchall()
    deleted = 0
    with connection:
        for row in rows:
            if row["path"] in seen_paths:
                continue
            connection.execute("DELETE FROM relation_note_fts WHERE note_id = ?;", (row["note_id"],))
            connection.execute("DELETE FROM relation_section_fts WHERE note_id = ?;", (row["note_id"],))
            connection.execute("DELETE FROM note WHERE note_id = ?;", (row["note_id"],))
            deleted += 1
    return deleted


def _is_excluded(note_path: Path, *, worktree: Path, exclude_dirs: Sequence[str]) -> bool:
    excluded_names = {name.strip("/") for name in exclude_dirs if name.strip("/")}
    if not excluded_names:
        return False
    relative_parts = note_path.relative_to(worktree).parts[:-1]
    return bool(excluded_names.intersection(relative_parts))


def cache_key(model: str, text: str) -> str:
    """``sha256(model + "\\n" + text)`` (task card formula, verbatim)."""
    return hashlib.sha256(f"{model}\n{text}".encode("utf-8")).hexdigest()


def _unit_normalize(vector: Sequence[float]) -> "array.array[float]":
    magnitude = math.sqrt(sum(float(value) * float(value) for value in vector))
    if magnitude == 0.0:
        return array.array("f", (float(value) for value in vector))
    return array.array("f", (float(value) / magnitude for value in vector))


def _chunked(items: Sequence[str], size: int) -> Iterator[list[str]]:
    for start in range(0, len(items), size):
        yield list(items[start : start + size])


class EmbedCache:
    """SQLite-backed float32 vector cache, content-addressed by ``cache_key``.

    Vectors are stored unit-normalized (so cosine similarity == dot
    product) as ``array('f').tobytes()`` -- compact float32 binary, not
    JSON (task card: avoid the product ``chunk_embedding_v2`` table's
    slow-to-decode, memory-heavy JSON) and not numpy (this machine's 0.9 GB
    RAM / 2-core constraint).
    """

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._connection = sqlite3.connect(self.path)
        with self._connection:
            self._connection.execute(_CACHE_TABLE_DDL)

    def get_many(self, keys: Sequence[str]) -> dict[str, "array.array[float]"]:
        """Return whatever subset of ``keys`` is already cached, decoded.

        Reads happen in bounded batches (never one SQL round trip per key,
        never the whole cache in a single ``IN (...)``); each hit is
        decoded to an ``array('f')`` directly off the cursor row, never
        collected into a Python ``list`` of plain floats.
        """
        unique_keys = list(dict.fromkeys(keys))
        found: dict[str, array.array[float]] = {}
        for batch in _chunked(unique_keys, _CACHE_SQL_IN_CLAUSE_BATCH_SIZE):
            placeholders = ",".join("?" for _ in batch)
            cursor = self._connection.execute(
                f"SELECT cache_key, vector FROM embedding_cache WHERE cache_key IN ({placeholders});",
                batch,
            )
            for row_key, blob in cursor:
                vector: array.array[float] = array.array("f")
                vector.frombytes(blob)
                found[row_key] = vector
        return found

    def put_many(self, items: Mapping[str, Sequence[float]]) -> None:
        """Unit-normalize and store each ``cache_key -> vector`` pair."""
        if not items:
            return
        rows = []
        for key, vector in items.items():
            normalized = _unit_normalize(vector)
            rows.append((key, len(normalized), normalized.tobytes()))
        with self._connection:
            self._connection.executemany(
                "INSERT OR REPLACE INTO embedding_cache (cache_key, dim, vector) VALUES (?, ?, ?);",
                rows,
            )

    def close(self) -> None:
        self._connection.close()

    def __enter__(self) -> "EmbedCache":
        return self

    def __exit__(self, *_exc_info: object) -> None:
        self.close()


@dataclass(frozen=True)
class EmbeddingConfig:
    """``KS_RELATION_EMBED_*`` config -- deliberately no ``KS_CLOUD_*`` fallback.

    Unlike ``app.relations.llm.load_chat_config`` (which falls back to
    ``KS_CLOUD_*`` for the chat client), this never does: chat and
    embeddings come from different providers in this setup (task card:
    "不复用 KS_CLOUD_*：对话和向量来自不同服务商"), so an unset
    ``KS_RELATION_EMBED_*`` var means embeddings are simply unavailable.
    """

    provider: str
    base_url: str
    api_key: str
    model: str


def load_embedding_config(env: Mapping[str, str] | None = None) -> EmbeddingConfig:
    """Build an ``EmbeddingConfig`` by reading only ``KS_RELATION_EMBED_*``."""
    source: Mapping[str, str] = env if env is not None else os.environ
    return EmbeddingConfig(
        provider=source.get("KS_RELATION_EMBED_PROVIDER", ""),
        base_url=source.get("KS_RELATION_EMBED_BASE_URL", ""),
        api_key=source.get("KS_RELATION_EMBED_API_KEY", ""),
        model=source.get("KS_RELATION_EMBED_MODEL", ""),
    )


class CachedEmbedder:
    """Content-cached, cost-ledgered wrapper around ``embed_texts``.

    ``.embed(texts)`` returns one unit-normalized vector per input text
    (same order), checking ``cache`` first and only calling the live
    embedding API -- always exactly one target, built from ``settings``,
    with no fallback to a second provider (task card: "只给一个目标，失败
    不回退") -- for cache misses, in batches of at most
    ``_EMBED_BATCH_SIZE`` texts. Every real HTTP attempt, including ones
    that fail and get retried, is appended to ``ledger`` via
    ``record_embedding_usage`` (``system="index"``, task card:
    "每次真实调用都记账"). ``cache_hit_count`` / ``cache_miss_count`` track
    cumulative totals across every ``.embed()`` call on this instance, for
    caller-side reporting (``sync_index``'s ``SyncStats``).

    ``.embed()``'s optional ``new_note_key`` (task card §6, 2026-11-27 审查
    补充) attributes that call's real-attempt cost to one specific new
    note -- pass it when vectorising a new note's own segments, leave it
    unset (``None``) for library-indexing calls, which stay billed as a
    one-off, unattributed cost.
    """

    def __init__(
        self,
        settings: EmbeddingConfig,
        cache: EmbedCache,
        ledger: Ledger,
        run_id: str,
    ) -> None:
        self._settings = settings
        self._cache = cache
        self._ledger = ledger
        self._run_id = run_id
        self._target = EmbeddingProviderTarget(
            provider_key="relation_embed",
            provider_name=settings.provider or "relation_embed",
            base_url=settings.base_url,
            model_name=settings.model,
            api_key=settings.api_key or None,
        )
        self.cache_hit_count = 0
        self.cache_miss_count = 0

    def embed(self, texts: Sequence[str], *, new_note_key: str | None = None) -> list[list[float]]:
        """Embed ``texts``, cache misses only.

        ``new_note_key`` attributes every *real* call this ``embed()``
        invocation makes to that note's per-note cost (task card §6,
        2026-11-27 审查补充: "给新笔记自己的段落算向量时传入 new_note_key").
        Leave it ``None`` for library-indexing calls, which stay billed as
        a one-off cost unattributed to any note. A cache *hit* never calls
        ``record_embedding_usage`` at all (there is no real call to bill),
        so ``new_note_key`` has no effect on text already cached.
        """
        text_list = list(texts)
        if not text_list:
            return []

        keys = [cache_key(self._settings.model, text) for text in text_list]
        cached = self._cache.get_many(keys)

        vectors: list[array.array[float] | None] = [cached.get(key) for key in keys]
        self.cache_hit_count += sum(1 for vector in vectors if vector is not None)
        missing_indexes = [index for index, vector in enumerate(vectors) if vector is None]
        self.cache_miss_count += len(missing_indexes)

        for start in range(0, len(missing_indexes), _EMBED_BATCH_SIZE):
            batch_indexes = missing_indexes[start : start + _EMBED_BATCH_SIZE]
            batch_texts = [text_list[index] for index in batch_indexes]
            batch_embeddings = self._embed_batch_with_retry(batch_texts, new_note_key=new_note_key)

            to_store: dict[str, Sequence[float]] = {}
            for offset, index in enumerate(batch_indexes):
                raw_vector = batch_embeddings[offset]
                to_store[keys[index]] = raw_vector
                vectors[index] = _unit_normalize(raw_vector)
            self._cache.put_many(to_store)

        return [list(vector) for vector in vectors if vector is not None]

    def _embed_batch_with_retry(
        self, texts: list[str], *, new_note_key: str | None
    ) -> list[list[float]]:
        if not (self._settings.base_url and self._settings.model):
            raise RuntimeError(
                "embedding provider not configured: set KS_RELATION_EMBED_BASE_URL "
                "and KS_RELATION_EMBED_MODEL (see backend/.env)."
            )

        last_reason = "unknown"
        for attempt in range(_EMBED_MAX_ATTEMPTS):
            start = time.monotonic()
            result = embed_texts(texts, settings=get_settings(), provider_targets=[self._target])
            latency_ms = int((time.monotonic() - start) * 1000)

            if not result.disabled and len(result.embeddings) == len(texts):
                self._record_usage(
                    result=result, latency_ms=latency_ms, status="ok", new_note_key=new_note_key
                )
                return result.embeddings

            last_reason = result.disabled_reason or "embedding_response_count_mismatch"
            self._record_usage(
                result=result,
                latency_ms=latency_ms,
                status="failed",
                error=last_reason,
                new_note_key=new_note_key,
            )

            if attempt < _EMBED_MAX_ATTEMPTS - 1:
                time.sleep(_EMBED_RETRY_BASE_DELAY_SECONDS * (2**attempt))
                continue

        # 向量接口不可用时报错停止，不降级（task card）。
        raise RuntimeError(
            f"embedding provider unavailable after {_EMBED_MAX_ATTEMPTS} attempts: {last_reason}"
        )

    def _record_usage(
        self,
        *,
        result: EmbeddingBatchResult,
        latency_ms: int,
        status: Literal["ok", "failed"],
        error: str | None = None,
        new_note_key: str | None = None,
    ) -> None:
        usage = result.usage or {}
        prompt_tokens = usage.get("prompt_tokens")
        input_tokens = prompt_tokens if isinstance(prompt_tokens, int) else 0
        record_embedding_usage(
            self._ledger,
            run_id=self._run_id,
            provider=result.provider_name or self._settings.provider,
            model=result.model_name or self._settings.model,
            input_tokens=input_tokens,
            latency_ms=latency_ms,
            status=status,
            error=error,
            new_note_key=new_note_key,
        )


def commit_time_of(repo: Path, commit: str) -> datetime:
    """``commit``'s committer date in ``repo`` (``%cI``, UTC).

    Matches ``app.relations.timeline.build_lineage``'s own definition of a
    commit's "time" (committer date, not author date), so a
    ``path_index_at`` built from this lines up with that module's
    ``NoteVersionRef.time`` values.
    """
    result = subprocess.run(
        ["git", "-C", str(repo), "show", "-s", "--format=%cI", commit],
        capture_output=True,
        text=True,
        check=True,
    )
    return datetime.fromisoformat(result.stdout.strip()).astimezone(timezone.utc)


def path_index_at(lineages: Mapping[str, NoteLineage], commit_time: datetime) -> dict[str, str]:
    """Resolve every lineage's path as of ``commit_time`` into a ``path -> note_key`` map.

    For each lineage: skip it if it was already deleted at or before
    ``commit_time``; otherwise take its last version with
    ``time <= commit_time`` (mirrors ``app.relations.timeline.creation_version``'s
    own "last version within the deadline" rule) and map that version's
    path to the lineage's ``note_key``. The result is exactly the
    ``path -> note_key`` index a ``sync_index()``'d snapshot db at that same
    commit should contain -- both are built from the same git history.
    """
    path_to_key: dict[str, str] = {}
    for note_key, lineage in lineages.items():
        if lineage.deleted_at is not None and lineage.deleted_at <= commit_time:
            continue
        versions_at_time = [version for version in lineage.versions if version.time <= commit_time]
        if not versions_at_time:
            continue
        current_version = max(versions_at_time, key=lambda version: version.time)
        path_to_key[current_version.path] = note_key
    return path_to_key
