"""T17 CLI: real hard-example set. Only the first stage (the recall table) exists.

    build_hard_set.py recall-table [--limit N] [--out DIR] [--resume]
    build_hard_set.py select        (second stage: pick / freeze / export -- NOT implemented)

``recall-table`` runs the main set's exact section-level recall over *every*
eligible new note in the window (not just the 64 sampled pool notes) and *every*
eligible section of each (body >=150 chars, same rule as T13), and stores the top
3 candidates of each new section as one row of ``recall_table.jsonl``. Nothing
is picked, no chat model is called.

Same inputs and rules as the main set (nothing re-defaulted here):

- New notes: ``timeline.classify_notes(...)`` verdict ``eligible``, with the
  window / ``min_chars`` taken from ``build_pool.py``'s own ``DEFAULT_*``
  constants and ``exclude_dirs`` from ``replay_config.json`` (what
  ``build_pool.py --version v2`` ran with). ``snapshot_commit`` /
  ``content_commit`` / ``path`` follow ``timeline.select_pool``'s entry
  construction (inlined there, so mirrored in :func:`new_note_entries`).
  Self-check: the 64 pool notes must come out field-for-field equal to
  ``v2/pool.jsonl`` (split included), else STOP before touching the clone.
- Split: the pool's own cut -- ``first_add_time`` >= the earliest test entry's
  ``first_add_time`` -> ``test``, else ``dev``.
- Per note, ascending ``(first_add_time, note_key)``: checkout the snapshot ->
  ``sync_index`` -> ``build_pairs._note_version_from_raw`` ->
  ``parse_new_note_stable`` -> ``build_pairs.eligible_sections`` -> per section
  ``recall_sections(k=10, max_per_note=2, min_candidate_body_chars=10,
  embedder=...)[:3]`` -- the same arguments ``build_pairs_v2`` passes.
- Main-set self-check: for every new section that is in the frozen
  ``v2/pairs.jsonl`` (``in_main_set``), the table's top 3
  ``(cand_note_key, cand_section_id, fused_rank)`` must equal the frozen
  pairs'; otherwise the report says how many differ, the table is not written,
  and the exit status is non-zero.

Resumable: each finished note is written to ``<out>/parts/<note_key>.json``
(temp file + atomic rename, so the file's existence is the completion mark);
``--resume`` skips those. Once every selected note is done, the parts are
merged in a fixed order (note time order -> section document order -> fused
rank) into ``recall_table.jsonl`` + ``recall_table.sha256`` +
``recall_table_report.md``. The table holds nothing time-dependent, so two runs
over the same input give byte-identical tables.

Privacy: the table, the report and stdout only ever carry note_keys,
section_ids, commit hashes, numbers and booleans -- never a title, path,
heading text or body text.

The replay clone (``shared_dir()/vault-clone``) is shared: its HEAD before the
run is restored in a ``finally`` block, even on error.
"""
from __future__ import annotations

import argparse
from datetime import datetime
import importlib.util
import json
import os
from pathlib import Path
import re
import sys
import time
from typing import Any, NamedTuple, Sequence

ROOT_DIR = Path(__file__).resolve().parents[2]
BACKEND_DIR = ROOT_DIR / "backend"
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.relations.candidates import (  # noqa: E402
    _heading_leaf,
    normalize_title_token,
    parse_new_note_stable,
    recall_sections,
    section_ref_from_v2,
)
from app.relations.contracts import CandidatePair, RecallInfo, SectionRef  # noqa: E402
from app.relations.jsonl import read_jsonl  # noqa: E402
from app.relations.ledger import Ledger  # noqa: E402
from app.relations.manifest import finish_manifest, new_run_id, sha256_file, start_manifest  # noqa: E402
from app.relations.paths import replay_dir, shared_dir  # noqa: E402
from app.relations.snapshot import (  # noqa: E402
    DEFAULT_EMBED_CACHE_FILENAME,
    CachedEmbedder,
    EmbedCache,
    checkout,
    commit_time_of,
    load_embedding_config,
    path_index_at,
    sync_index,
)
from app.relations.timeline import (  # noqa: E402
    ClassifiedNote,
    NoteLineage,
    PoolEntry,
    _first_parent_commit,
    build_lineage,
    classify_notes,
    read_blob,
)


def _load_sibling(module_name: str, filename: str) -> Any:
    """Load another ``eval/relations`` script (not a package) by file path."""
    path = Path(__file__).resolve().parent / filename
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"unable to load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_bp = _load_sibling("relations_build_pairs_for_hard_set", "build_pairs.py")
_bpool = _load_sibling("relations_build_pool_for_hard_set", "build_pool.py")

# Recall parameters: exactly build_pairs_v2's.
K_RECALL: int = _bp.DEFAULT_K_RECALL
K_EVAL: int = _bp.DEFAULT_K_EVAL_V2
MAX_PER_OLD_NOTE: int = _bp.MAX_CANDIDATES_PER_OLD_NOTE
MIN_CANDIDATE_BODY_CHARS: int = _bp.MIN_CANDIDATE_BODY_CHARS
MIN_NEW_SECTION_BODY_CHARS: int = _bp.MIN_NEW_SECTION_BODY_CHARS

# Pool rules: exactly build_pool.py's defaults (the v2 pool ran with them).
WINDOW = (_bpool.DEFAULT_WINDOW_START, _bpool.DEFAULT_WINDOW_END)
MIN_NOTE_CHARS: int = _bpool.DEFAULT_MIN_CHARS

# one_contains_other: the shorter whitespace-free text must have at least this many chars.
CONTAINS_MIN_CHARS = 50

HARD_DIRNAME = "hard"
PARTS_DIRNAME = "parts"
TABLE_FILENAME = "recall_table.jsonl"
TABLE_HASH_FILENAME = "recall_table.sha256"
REPORT_FILENAME = "recall_table_report.md"

_CHANNELS = ("title", "bm25", "vector", "link")

# One row = one new section x one of its top-3 candidates. Field order is fixed.
ROW_FIELDS = (
    "new_note_key",
    "split",
    "in_pool",
    "new_section_id",
    "in_main_set",
    "new_body_chars",
    "new_text_chars",
    "new_dated_filename",
    "new_heading_empty",
    "fused_rank",
    "fused_score",
    "cand_note_key",
    "cand_section_id",
    "cand_body_chars",
    "cand_text_chars",
    "cand_dated_filename",
    "cand_heading_empty",
    "cand_starts_with_frontmatter",
    "title_rank",
    "title_score",
    "title_match_type",
    "bm25_rank",
    "bm25_score",
    "vector_rank",
    "vector_score",
    "link_rank",
    "link_score",
    "max_cosine",
    "same_leaf_heading",
    "days_apart",
    "identical_text",
    "one_contains_other",
    "snapshot_commit",
)

# Main-set self-check: these must match the frozen pairs exactly ...
_IDENTITY_FIELDS = ("cand_note_key", "cand_section_id", "fused_rank")
# ... and these are compared too, but only reported (not a failure).
_SCORE_FIELDS = (
    "fused_score",
    "title_rank",
    "title_score",
    "title_match_type",
    "bm25_rank",
    "bm25_score",
    "vector_rank",
    "vector_score",
    "link_rank",
    "link_score",
    "max_cosine",
)

_POOL_CHECK_FIELDS = ("first_add_commit", "content_commit", "snapshot_commit", "first_add_time", "path", "split")


# ---------------------------------------------------------------------------
# Pure per-row signals
# ---------------------------------------------------------------------------

_WHITESPACE_RE = re.compile(r"\s+")


def squash_whitespace(text: str) -> str:
    """``text`` with every (Unicode) whitespace character removed."""
    return _WHITESPACE_RE.sub("", text)


def identical_text(a: str, b: str) -> bool:
    """The two section texts (heading lines included) are equal once all whitespace is removed."""
    return squash_whitespace(a) == squash_whitespace(b)


def one_contains_other(a: str, b: str, *, min_chars: int = CONTAINS_MIN_CHARS) -> bool:
    """Whitespace-free, one text contains the other and the shorter one has >= ``min_chars`` chars.

    Identical texts count as containing each other (so ``identical_text`` with
    >= ``min_chars`` chars implies this).
    """
    shorter, longer = sorted((squash_whitespace(a), squash_whitespace(b)), key=len)
    return len(shorter) >= min_chars and shorter in longer


def same_leaf_heading(new_heading_path: str | None, cand_heading_path: str | None) -> bool:
    """Both sections' last heading level, normalized like the title channel
    (``candidates.normalize_title_token``), is the same and non-empty."""
    new_leaf = normalize_title_token(_heading_leaf(new_heading_path))
    cand_leaf = normalize_title_token(_heading_leaf(cand_heading_path))
    return bool(new_leaf) and new_leaf == cand_leaf


def heading_empty(heading_path: str | None) -> bool:
    """The section has no heading (the part of a note before its first heading)."""
    return not (heading_path or "").strip()


def days_apart(new_first_add_time: datetime, cand_first_add_time: datetime) -> float:
    """New note's first add minus the candidate note's, in days (3 decimals)."""
    return round((new_first_add_time - cand_first_add_time).total_seconds() / 86400, 3)


def channel_fields(recall: RecallInfo) -> dict[str, Any]:
    """Per channel rank / score (``None`` when the channel did not hit), plus the title match type."""
    hits = {hit.channel: hit for hit in recall.channels}
    fields: dict[str, Any] = {}
    for channel in _CHANNELS:
        hit = hits.get(channel)
        fields[f"{channel}_rank"] = hit.rank if hit is not None else None
        fields[f"{channel}_score"] = hit.score if hit is not None else None
        if channel == "title":
            fields["title_match_type"] = hit.detail.get("match_type") if hit is not None else None
    return fields


def recall_max_cosine(recall: RecallInfo) -> float | None:
    """Largest ``detail.max_cosine`` over the channels (``None`` when none has one)."""
    values = [
        float(hit.detail["max_cosine"])
        for hit in recall.channels
        if isinstance(hit.detail.get("max_cosine"), (int, float))
    ]
    return max(values) if values else None


def build_row(
    *,
    entry: PoolEntry,
    in_pool: bool,
    in_main_set: bool,
    new_section: SectionRef,
    new_dated_filename: bool,
    cand_note_key: str,
    cand_section: SectionRef,
    cand_path: str,
    cand_first_add_time: datetime,
    recall: RecallInfo,
) -> dict[str, Any]:
    """One table row. Only ids, numbers and booleans -- no title, path or text."""
    row: dict[str, Any] = {
        "new_note_key": entry.note_key,
        "split": entry.split,
        "in_pool": in_pool,
        "new_section_id": new_section.section_id,
        "in_main_set": in_main_set,
        "new_body_chars": _bp.new_section_body_chars(new_section.text),
        "new_text_chars": len(new_section.text),
        "new_dated_filename": new_dated_filename,
        "new_heading_empty": heading_empty(new_section.heading_path),
        "fused_rank": recall.fused_rank,
        "fused_score": recall.fused_score,
        "cand_note_key": cand_note_key,
        "cand_section_id": cand_section.section_id,
        "cand_body_chars": _bp.new_section_body_chars(cand_section.text),
        "cand_text_chars": len(cand_section.text),
        "cand_dated_filename": _bp.is_dated_filename(cand_path),
        "cand_heading_empty": heading_empty(cand_section.heading_path),
        "cand_starts_with_frontmatter": _bp._starts_with_frontmatter(cand_section.text),
        **channel_fields(recall),
        "max_cosine": recall_max_cosine(recall),
        "same_leaf_heading": same_leaf_heading(new_section.heading_path, cand_section.heading_path),
        "days_apart": days_apart(entry.first_add_time, cand_first_add_time),
        "identical_text": identical_text(new_section.text, cand_section.text),
        "one_contains_other": one_contains_other(new_section.text, cand_section.text),
        "snapshot_commit": entry.snapshot_commit,
    }
    assert tuple(row) == ROW_FIELDS
    return row


# ---------------------------------------------------------------------------
# New-note scope, commits and split
# ---------------------------------------------------------------------------


def eligible_new_notes(
    lineages: dict[str, NoteLineage],
    clone: Path,
    *,
    window: tuple[datetime, datetime] = WINDOW,
    exclude_dirs: Sequence[str],
    min_chars: int = MIN_NOTE_CHARS,
) -> list[ClassifiedNote]:
    """Every ``classify_notes`` verdict ``eligible``, sorted by ``(first_add_time, note_key)``."""
    classified = classify_notes(lineages, clone, window=window, exclude_dirs=exclude_dirs, min_chars=min_chars)
    eligible = [item for item in classified if item.reason == "eligible"]
    eligible.sort(key=lambda item: (item.lineage.first_add_time, item.lineage.note_key))
    return eligible


def split_cut_time(pool: Sequence[PoolEntry]) -> datetime:
    """The pool's own dev/test cut: the earliest ``first_add_time`` of a test entry."""
    test_times = [entry.first_add_time for entry in pool if entry.split == "test"]
    if not test_times:
        raise ValueError("pool.jsonl has no test entry; cannot derive the dev/test cut")
    return min(test_times)


def new_note_entries(eligible: Sequence[ClassifiedNote], clone: Path, *, cut_time: datetime) -> list[PoolEntry]:
    """One :class:`PoolEntry` per eligible note, built exactly like
    ``timeline.select_pool`` builds its entries (that construction is inline
    there, so it is mirrored here); split = ``test`` iff ``first_add_time >=
    cut_time``. Keeps ``eligible``'s order."""
    entries: list[PoolEntry] = []
    for item in eligible:
        version = item.version
        if version is None:  # classify_notes always sets it for "eligible"
            raise ValueError(f"{item.lineage.note_key}: eligible note without a creation version")
        entries.append(
            PoolEntry(
                note_key=item.lineage.note_key,
                first_add_commit=item.lineage.first_add_commit,
                first_add_time=item.lineage.first_add_time,
                content_commit=version.commit,
                path=version.path,
                snapshot_commit=_first_parent_commit(clone, item.lineage.first_add_commit),
                split="test" if item.lineage.first_add_time >= cut_time else "dev",
            )
        )
    return entries


def check_against_pool(entries: Sequence[PoolEntry], pool: Sequence[PoolEntry]) -> list[str]:
    """``[]`` when every pool note is among ``entries`` with identical
    first_add_commit / content_commit / snapshot_commit / first_add_time / path /
    split. Messages name note_key and field only (never a value: paths are private)."""
    by_key = {entry.note_key: entry for entry in entries}
    problems: list[str] = []
    for pool_entry in pool:
        mine = by_key.get(pool_entry.note_key)
        if mine is None:
            problems.append(f"{pool_entry.note_key}: 池子笔记不在本次算出的合格笔记里")
            continue
        for field in _POOL_CHECK_FIELDS:
            if getattr(mine, field) != getattr(pool_entry, field):
                problems.append(f"{pool_entry.note_key}: {field} 与 pool.jsonl 不一致")
    return problems


# ---------------------------------------------------------------------------
# Frozen main set
# ---------------------------------------------------------------------------


def _signature(cand_note_key: str, cand_section_id: str, recall: RecallInfo) -> dict[str, Any]:
    return {
        "cand_note_key": cand_note_key,
        "cand_section_id": cand_section_id,
        "fused_rank": recall.fused_rank,
        "fused_score": recall.fused_score,
        **channel_fields(recall),
        "max_cosine": recall_max_cosine(recall),
    }


def load_main_set(pairs_path: Path) -> dict[tuple[str, str], list[dict[str, Any]]]:
    """``{(new_note_key, new_section_id): [candidate signature, ... by fused_rank]}`` of the frozen v2 pairs."""
    main_set: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for pair in read_jsonl(pairs_path, CandidatePair):
        assert isinstance(pair, CandidatePair)
        if pair.new_section is None or pair.candidate_section is None:
            raise ValueError(f"{pair.pair_id}: main-set pair without sections")
        main_set.setdefault((pair.new_note.note_key, pair.new_section.section_id), []).append(
            _signature(pair.candidate.note_key, pair.candidate_section.section_id, pair.recall)
        )
    for group in main_set.values():
        group.sort(key=lambda item: item["fused_rank"])
    return main_set


class MainSetCheck(NamedTuple):
    covered: int  # main-set new sections whose note was processed
    matched: int  # ... whose top 3 (cand_note_key, cand_section_id, fused_rank) equal the frozen pairs'
    mismatched: list[tuple[str, str]]  # (note_key, section_id): differing top 3, or section not reproduced
    missing: int  # ... of which: the section id is not among the note's eligible sections at all
    scores_identical: int  # matched sections whose fused score and every channel rank/score/cosine also match


def check_main_set(parts: Sequence[dict[str, Any]], main_set: dict[tuple[str, str], list[dict[str, Any]]]) -> MainSetCheck:
    processed: dict[str, set[str]] = {
        part["note_key"]: {section["section_id"] for section in part["sections"]} for part in parts
    }
    rows_by_section: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for part in parts:
        for row in part["rows"]:
            rows_by_section.setdefault((row["new_note_key"], row["new_section_id"]), []).append(row)

    covered = matched = missing = scores_identical = 0
    mismatched: list[tuple[str, str]] = []
    for key in sorted(key for key in main_set if key[0] in processed):
        covered += 1
        if key[1] not in processed[key[0]]:
            missing += 1
            mismatched.append(key)
            continue
        expected = main_set[key]
        got = sorted(rows_by_section.get(key, []), key=lambda row: row["fused_rank"])
        if [tuple(item[f] for f in _IDENTITY_FIELDS) for item in expected] != [
            tuple(row[f] for f in _IDENTITY_FIELDS) for row in got
        ]:
            mismatched.append(key)
            continue
        matched += 1
        if all(item[f] == row[f] for item, row in zip(expected, got) for f in _SCORE_FIELDS):
            scores_identical += 1
    return MainSetCheck(covered, matched, mismatched, missing, scores_identical)


# ---------------------------------------------------------------------------
# Per-note recall
# ---------------------------------------------------------------------------


def recall_table_note(
    entry: PoolEntry,
    *,
    in_pool: bool,
    main_section_ids: set[str],
    lineages: dict[str, NoteLineage],
    clone: Path,
    db: Path,
    embedder: CachedEmbedder,
    embed_cache: EmbedCache,
    embed_model: str,
    exclude_dirs: Sequence[str],
) -> dict[str, Any]:
    """Checkout -> sync -> parse -> every eligible section -> top-3 recall rows.

    Same steps and arguments as ``build_pairs_v2``'s per-note loop, minus the
    sampling (all eligible sections) and minus the materials. Returns one part
    (``note_key`` / commits / split / in_pool header, ``n_sections``, each
    eligible section's candidate count and recall seconds, the checkout+sync
    seconds, and the rows). Timings live only in the part, never in the table.
    """
    sync_started = time.monotonic()
    checkout(clone, entry.snapshot_commit)
    sync_index(db, clone, exclude_dirs=exclude_dirs, embedder=embedder)
    sync_s = round(time.monotonic() - sync_started, 3)

    new_lineage = lineages[entry.note_key]
    new_version_ref = next(version for version in new_lineage.versions if version.commit == entry.content_commit)
    new_note = _bp._note_version_from_raw(
        note_key=entry.note_key,
        path=entry.path,
        commit=entry.content_commit,
        first_add_time=entry.first_add_time,
        raw_text=read_blob(clone, new_version_ref.blob),
    )
    parsed = parse_new_note_stable(new_note)
    eligible = _bp.eligible_sections(parsed.sections_v2, min_body_chars=MIN_NEW_SECTION_BODY_CHARS)

    commit_time = commit_time_of(clone, entry.snapshot_commit)
    lineage_index = path_index_at(lineages, commit_time)
    new_dated = _bp.is_dated_filename(entry.path)

    sections: list[dict[str, Any]] = []
    rows: list[dict[str, Any]] = []
    for section in eligible:
        new_section = section_ref_from_v2(section)
        recall_started = time.monotonic()
        hits = recall_sections(
            db,
            new_section,
            new_note,
            lineage_index=lineage_index,
            k=K_RECALL,
            max_per_note=MAX_PER_OLD_NOTE,
            embed_cache=embed_cache,
            embed_model=embed_model,
            embedder=embedder,
            min_candidate_body_chars=MIN_CANDIDATE_BODY_CHARS,
        )[:K_EVAL]
        sections.append(
            {
                "section_id": new_section.section_id,
                "n_candidates": len(hits),
                "recall_s": round(time.monotonic() - recall_started, 3),
            }
        )
        for hit in hits:
            cand_section, cand_path = _bp._candidate_section_ref(db, hit.section_id)
            cand_lineage = lineages[hit.note_key]
            if _bp._version_as_of(cand_lineage, commit_time).path != cand_path:
                # Same defensive check as build_pairs_v2 (no path in the message).
                raise ValueError(
                    f"build_hard_set: section {hit.section_id} does not belong to candidate {hit.note_key}'s "
                    "snapshot version"
                )
            rows.append(
                build_row(
                    entry=entry,
                    in_pool=in_pool,
                    in_main_set=new_section.section_id in main_section_ids,
                    new_section=new_section,
                    new_dated_filename=new_dated,
                    cand_note_key=hit.note_key,
                    cand_section=cand_section,
                    cand_path=cand_path,
                    cand_first_add_time=cand_lineage.first_add_time,
                    recall=hit.recall,
                )
            )

    return {
        "note_key": entry.note_key,
        "snapshot_commit": entry.snapshot_commit,
        "content_commit": entry.content_commit,
        "split": entry.split,
        "in_pool": in_pool,
        "n_sections": len(parsed.sections_v2),
        "sync_s": sync_s,
        "sections": sections,
        "rows": rows,
    }


# ---------------------------------------------------------------------------
# Parts (resume) and the merged table
# ---------------------------------------------------------------------------

_PART_HEADER = ("note_key", "snapshot_commit", "content_commit", "split", "in_pool")


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def part_path(parts_dir: Path, note_key: str) -> Path:
    return parts_dir / f"{note_key}.json"


def write_part(parts_dir: Path, part: dict[str, Any]) -> Path:
    """Write one finished note; temp file + atomic rename (existence = done)."""
    parts_dir.mkdir(parents=True, exist_ok=True)
    target = part_path(parts_dir, part["note_key"])
    temp = target.with_name(target.name + ".tmp")
    temp.write_text(_dumps(part) + "\n", encoding="utf-8")
    os.replace(temp, target)
    return target


def read_part(parts_dir: Path, entry: PoolEntry, *, in_pool: bool) -> dict[str, Any] | None:
    """The finished part for ``entry``, or ``None`` when absent or made from different inputs."""
    path = part_path(parts_dir, entry.note_key)
    if not path.exists():
        return None
    part = json.loads(path.read_text(encoding="utf-8"))
    expected = {
        "note_key": entry.note_key,
        "snapshot_commit": entry.snapshot_commit,
        "content_commit": entry.content_commit,
        "split": entry.split,
        "in_pool": in_pool,
    }
    if any(part.get(field) != expected[field] for field in _PART_HEADER):
        return None
    return part


def write_table(out_dir: Path, parts: Sequence[dict[str, Any]]) -> tuple[Path, Path, str]:
    """``recall_table.jsonl`` (rows in ``parts`` order) + ``recall_table.sha256``."""
    out_dir.mkdir(parents=True, exist_ok=True)
    table_path = out_dir / TABLE_FILENAME
    temp = table_path.with_name(table_path.name + ".tmp")
    with temp.open("w", encoding="utf-8") as handle:
        for part in parts:
            for row in part["rows"]:
                handle.write(_dumps({field: row[field] for field in ROW_FIELDS}))
                handle.write("\n")
    os.replace(temp, table_path)
    digest = sha256_file(table_path)
    hash_path = out_dir / TABLE_HASH_FILENAME
    hash_path.write_text(f"{digest}  {TABLE_FILENAME}\n", encoding="utf-8")
    return table_path, hash_path, digest


# ---------------------------------------------------------------------------
# Report (counts and quantiles only)
# ---------------------------------------------------------------------------


def _count(rows: Sequence[dict[str, Any]], predicate) -> int:  # noqa: ANN001
    return sum(1 for row in rows if predicate(row))


_SIGNALS: tuple[tuple[str, Any], ...] = (
    ("行数", lambda row: True),
    ("BM25 和向量都排第 1", lambda row: row["bm25_rank"] == 1 and row["vector_rank"] == 1),
    ("same_leaf_heading", lambda row: row["same_leaf_heading"]),
    ("identical_text", lambda row: row["identical_text"]),
    ("one_contains_other", lambda row: row["one_contains_other"]),
    ("cand_starts_with_frontmatter", lambda row: row["cand_starts_with_frontmatter"]),
    ("新旧两篇都是日期型文件名", lambda row: row["new_dated_filename"] and row["cand_dated_filename"]),
    ("标题通路命中（相等）", lambda row: row["title_match_type"] == "equal"),
    ("链接通路命中", lambda row: row["link_rank"] is not None),
)
_COSINE_THRESHOLDS = (0.8, 0.9, 0.95)


def _cosine_lines(label: str, rows: Sequence[dict[str, Any]]) -> list[str]:
    cosines = [row["max_cosine"] for row in rows if row["max_cosine"] is not None]
    fmt = _bp._fmt_float_stat
    cells = [fmt(_bp._nearest_rank(cosines, fraction)) for fraction in (0.5, 0.9, 0.99)]
    over = [str(sum(1 for value in cosines if value >= threshold)) for threshold in _COSINE_THRESHOLDS]
    return [f"| {label} | {len(rows)} | {len(rows) - len(cosines)} | " + " | ".join(cells + over) + " |"]


def render_report(
    *,
    run_id: str,
    n_eligible_total: int,
    n_pool: int,
    limit: int | None,
    parts: Sequence[dict[str, Any]],
    main_check: MainSetCheck,
    n_main_sections_total: int,
    table_written: bool,
    elapsed_s: float,
    n_reused: int,
    ledger_rows: int,
) -> str:
    rows = [row for part in parts for row in part["rows"]]
    by_split = {split: [row for row in rows if row["split"] == split] for split in ("dev", "test")}

    def notes(in_pool: bool, split: str) -> int:
        return sum(1 for part in parts if part["in_pool"] is in_pool and part["split"] == split)

    sections = [section for part in parts for section in part["sections"]]
    zero_candidate_sections = sum(1 for section in sections if section["n_candidates"] == 0)
    main_sections_in_table = len(
        {(row["new_note_key"], row["new_section_id"]) for row in rows if row["in_main_set"]}
    )
    per_note = [part["elapsed_s"] for part in parts if isinstance(part.get("elapsed_s"), (int, float))]
    sync_seconds = [part["sync_s"] for part in parts if isinstance(part.get("sync_s"), (int, float))]
    recall_seconds = [section["recall_s"] for section in sections if isinstance(section.get("recall_s"), (int, float))]
    rank1 = [row for row in rows if row["fused_rank"] == 1]

    check_ok = not main_check.mismatched
    lines = [
        "# T17 第一段：章节召回表报告",
        "",
        f"- 运行: {run_id}",
        f"- 召回参数（同主集 build_pairs_v2）: recall_sections k={K_RECALL}、同一篇旧笔记 ≤{MAX_PER_OLD_NOTE}、"
        f"候选章节正文 ≥{MIN_CANDIDATE_BODY_CHARS} 字、取前 {K_EVAL}；新章节 = 正文 ≥{MIN_NEW_SECTION_BODY_CHARS} 字"
        "（去开头 frontmatter、标题行和全部空白）的全部章节",
        f"- 新笔记范围: classify_notes 判为 eligible 的全部笔记（窗口 {WINDOW[0].date().isoformat()} 起、"
        f"{WINDOW[1].date().isoformat()} 前；正文 ≥{MIN_NOTE_CHARS} 字；同 build_pool.py --version v2）",
        "- 分位数口径：最近秩（nearest-rank）",
        f"- 召回表: {'已写出' if table_written else '未写出（主集一致性自检不通过）'}",
        "",
        "## 规模",
        "",
        f"- 窗口内合格新笔记: {n_eligible_total} 篇；本次处理: {len(parts)} 篇"
        + (f"（--limit {limit}）" if limit is not None else ""),
        "",
        "| | dev | test | 合计 |",
        "|---|---|---|---|",
        f"| 池内 | {notes(True, 'dev')} | {notes(True, 'test')} | {notes(True, 'dev') + notes(True, 'test')} |",
        f"| 池外 | {notes(False, 'dev')} | {notes(False, 'test')} | {notes(False, 'dev') + notes(False, 'test')} |",
        "",
        f"- 全部章节: {sum(part['n_sections'] for part in parts)}；合格章节（新章节）: {len(sections)}"
        f"（其中召回 0 个候选的 {zero_candidate_sections}）",
        f"- 表行数: {len(rows)}（dev {len(by_split['dev'])} / test {len(by_split['test'])}）",
        "",
        "## 自检",
        "",
        f"- 池子自检: 池子 {n_pool} 篇的 first_add_commit / content_commit / snapshot_commit / first_add_time / "
        "path / split 与 pool.jsonl 逐字段一致（不一致时不会走到这一步）",
        f"- 主集新章节: 冻结主集共 {n_main_sections_total} 个；本次处理到的 {main_check.covered} 个；"
        f"表里 in_main_set 的新章节 {main_sections_in_table} 个",
        f"- 主集一致性（前 {K_EVAL} 的 cand_note_key / cand_section_id / fused_rank）: "
        f"{'通过' if check_ok else '不通过'}；一致 {main_check.matched}、不一致 {len(main_check.mismatched)}"
        f"（其中新章节没复现出来的 {main_check.missing}）",
        f"- 附带核对（不作为失败条件）: 一致的章节里融合分、各路名次 / 分数、最大余弦也全相同的 "
        f"{main_check.scores_identical} 个",
        "",
        "## 信号分布（行 = 一个新章节的一个候选）",
        "",
        "| 信号 | 全部 | dev | test | 只看第 1 名候选 |",
        "|---|---|---|---|---|",
    ]
    for label, predicate in _SIGNALS:
        lines.append(
            f"| {label} | {_count(rows, predicate)} | {_count(by_split['dev'], predicate)} | "
            f"{_count(by_split['test'], predicate)} | {_count(rank1, predicate)} |"
        )
    lines += [
        "",
        "- BM25 和向量都排第 1：每个新章节至多 1 个候选，所以这一行也是章节数。",
        "- one_contains_other 含 identical_text（较短一段 ≥50 字时）。",
        "",
        "## 最大余弦",
        "",
        "| 范围 | 行数 | 无余弦 | p50 | p90 | p99 | ≥0.8 | ≥0.9 | ≥0.95 |",
        "|---|---|---|---|---|---|---|---|---|",
        *_cosine_lines("全部行", rows),
        *_cosine_lines("每个新章节第 1 名候选", rank1),
        "",
        "## 耗时",
        "",
        f"- 本次运行: {elapsed_s / 60:.1f} 分钟（{elapsed_s:.0f} 秒）；本次新算 {len(parts) - n_reused} 篇、"
        f"续跑沿用 {n_reused} 篇",
        f"- 各篇处理耗时之和: {sum(per_note):.0f} 秒；每篇 p50 / p90 / 最大: "
        + (
            f"{_bp._nearest_rank(per_note, 0.5):.1f} / {_bp._nearest_rank(per_note, 0.9):.1f} / {max(per_note):.1f} 秒"
            if per_note
            else "— / — / —"
        ),
        f"- 其中 checkout + sync_index 之和: {sum(sync_seconds):.0f} 秒；各新章节召回之和: {sum(recall_seconds):.0f} 秒"
        "（每个新章节 p50 / p90 / 最大: "
        + (
            f"{_bp._nearest_rank(recall_seconds, 0.5):.1f} / {_bp._nearest_rank(recall_seconds, 0.9):.1f} / "
            f"{max(recall_seconds):.1f} 秒）"
            if recall_seconds
            else "— / — / —）"
        ),
        f"- 本次运行账本行数: {ledger_rows}",
        "",
    ]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _positive_int(text: str) -> int:
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("must be >= 1")
    return value


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="build_hard_set.py", description="T17 real hard-example set.")
    sub = parser.add_subparsers(dest="command", required=True)
    table = sub.add_parser(
        "recall-table",
        help="Stage 1: top-3 section recall for every eligible section of every eligible new note.",
    )
    table.add_argument(
        "--limit",
        type=_positive_int,
        default=None,
        help="Only the first N eligible notes in (first_add_time, note_key) order (smoke runs).",
    )
    table.add_argument(
        "--out", type=Path, default=None, help="Output directory (default: replay_dir('v2')/hard)."
    )
    table.add_argument(
        "--resume", action="store_true", help="Reuse finished per-note parts under <out>/parts/ and continue."
    )
    sub.add_parser("select", help="Stage 2: pick, freeze and export the hard set (not implemented yet).")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_arg_parser().parse_args(argv)
    if args.command == "recall-table":
        return _main_recall_table(args, argv)
    print("STOP: 第二段（挑选、成集、导出标注页）尚未实现。")
    return 2


def _main_recall_table(args: argparse.Namespace, argv: list[str] | None) -> int:
    started = time.monotonic()
    base_dir = replay_dir("v2")
    clone_dir = shared_dir() / "vault-clone"
    db_path = shared_dir() / _bp.DEFAULT_SNAPSHOT_DB_FILENAME
    cache_path = shared_dir() / DEFAULT_EMBED_CACHE_FILENAME
    config_path = base_dir.parent / "replay_config.json"
    pool_path = base_dir / "pool.jsonl"
    pairs_path = base_dir / _bp.PAIRS_FILENAME
    pairs_hash_path = base_dir / _bp.PAIRS_HASH_FILENAME
    out_dir: Path = args.out if args.out is not None else base_dir / HARD_DIRNAME
    parts_dir = out_dir / PARTS_DIRNAME

    embed_settings = load_embedding_config()
    if not (embed_settings.base_url and embed_settings.model):
        print(
            "STOP: KS_RELATION_EMBED_BASE_URL / KS_RELATION_EMBED_MODEL 未配置。"
            "先 `set -a; source backend/.env; set +a` 再运行。"
        )
        return 1

    recorded_hash = pairs_hash_path.read_text(encoding="utf-8").split()[0] if pairs_hash_path.exists() else ""
    if recorded_hash != sha256_file(pairs_path):
        print(f"STOP: 冻结主集 {_bp.PAIRS_FILENAME} 与 {_bp.PAIRS_HASH_FILENAME} 不一致，不能用它做一致性自检。")
        return 1

    pool = [entry for entry in read_jsonl(pool_path, PoolEntry) if isinstance(entry, PoolEntry)]
    pool_keys = {entry.note_key for entry in pool}
    main_set = load_main_set(pairs_path)
    main_ids_by_note: dict[str, set[str]] = {}
    for note_key, section_id in main_set:
        main_ids_by_note.setdefault(note_key, set()).add(section_id)
    exclude_dirs = _bpool._load_exclude_dirs(config_path)

    # Full lineage map first, from the clone's current HEAD -- before any checkout.
    lineages = build_lineage(clone_dir)
    eligible = eligible_new_notes(lineages, clone_dir, exclude_dirs=exclude_dirs)
    entries = new_note_entries(eligible, clone_dir, cut_time=split_cut_time(pool))
    problems = check_against_pool(entries, pool)
    if problems:
        for problem in problems:
            print(f"STOP: 池子自检不通过：{problem}")
        return 1
    print(
        f"池子自检通过: 池子 {len(pool)} 篇与 pool.jsonl 逐字段一致；窗口内合格新笔记 {len(entries)} 篇",
        flush=True,
    )
    selected = entries[: args.limit] if args.limit is not None else entries

    existing_parts = sorted(parts_dir.glob("*.json")) if parts_dir.exists() else []
    if existing_parts and not args.resume:
        print(
            f"STOP: {parts_dir} 下已有 {len(existing_parts)} 篇的中间结果。续跑请加 --resume；"
            "要从头重跑，先删掉这个目录（或换 --out）。"
        )
        return 1

    run_id = new_run_id("hard")
    run_dir = base_dir / "runs" / run_id
    ledger = Ledger(run_dir / "ledger.jsonl")
    manifest = start_manifest(
        run_id,
        argv=sys.argv[1:] if argv is None else list(argv),
        inputs=[pool_path, pairs_path, config_path],
        config={
            "stage": "recall-table",
            "out_dir": str(out_dir),
            "limit": args.limit,
            "resume": bool(args.resume),
            "window_start": WINDOW[0].isoformat(),
            "window_end": WINDOW[1].isoformat(),
            "min_note_chars": MIN_NOTE_CHARS,
            "exclude_dirs": list(exclude_dirs),
            "k_recall": K_RECALL,
            "k_eval": K_EVAL,
            "max_per_note": MAX_PER_OLD_NOTE,
            "min_new_section_body_chars": MIN_NEW_SECTION_BODY_CHARS,
            "min_candidate_body_chars": MIN_CANDIDATE_BODY_CHARS,
            "contains_min_chars": CONTAINS_MIN_CHARS,
            "embed_provider": embed_settings.provider,
            "embed_model": embed_settings.model,
            "n_eligible_notes": len(entries),
            "n_selected_notes": len(selected),
        },
    )

    original_head = _bp._run_git(clone_dir, "rev-parse", "HEAD").strip()
    cache = EmbedCache(cache_path)
    parts: list[dict[str, Any]] = []
    n_reused = 0
    try:
        embedder = CachedEmbedder(embed_settings, cache, ledger, run_id)
        for index, entry in enumerate(selected, start=1):
            in_pool = entry.note_key in pool_keys
            prefix = f"[{index}/{len(selected)}] {entry.note_key} {entry.split} {'池内' if in_pool else '池外'}"
            part = read_part(parts_dir, entry, in_pool=in_pool) if args.resume else None
            if part is not None:
                parts.append(part)
                n_reused += 1
                print(f"{prefix} 已完成，跳过", flush=True)
                continue
            note_started = time.monotonic()
            part = recall_table_note(
                entry,
                in_pool=in_pool,
                main_section_ids=main_ids_by_note.get(entry.note_key, set()),
                lineages=lineages,
                clone=clone_dir,
                db=db_path,
                embedder=embedder,
                embed_cache=cache,
                embed_model=embed_settings.model,
                exclude_dirs=exclude_dirs,
            )
            part["elapsed_s"] = round(time.monotonic() - note_started, 3)
            write_part(parts_dir, part)
            parts.append(part)
            note_check = check_main_set([part], main_set)
            warning = f"；主集不一致 {len(note_check.mismatched)} 个章节" if note_check.mismatched else ""
            print(
                f"{prefix} 合格章节 {len(part['sections'])} 行 {len(part['rows'])} "
                f"主集章节 {note_check.covered} 用时 {part['elapsed_s']:.1f}s（同步 {part['sync_s']:.1f}s）{warning}",
                flush=True,
            )
    finally:
        cache.close()
        checkout(clone_dir, original_head)

    main_check = check_main_set(parts, main_set)
    table_written = not main_check.mismatched
    table_path = out_dir / TABLE_FILENAME
    hash_path = out_dir / TABLE_HASH_FILENAME
    digest = ""
    out_dir.mkdir(parents=True, exist_ok=True)
    if table_written:
        table_path, hash_path, digest = write_table(out_dir, parts)
    else:
        # Never leave an older table next to a report that says this run failed.
        table_path.unlink(missing_ok=True)
        hash_path.unlink(missing_ok=True)

    report_path = out_dir / REPORT_FILENAME
    report_path.write_text(
        render_report(
            run_id=run_id,
            n_eligible_total=len(entries),
            n_pool=len(pool),
            limit=args.limit,
            parts=parts,
            main_check=main_check,
            n_main_sections_total=len(main_set),
            table_written=table_written,
            elapsed_s=time.monotonic() - started,
            n_reused=n_reused,
            ledger_rows=len(ledger.records()),
        ),
        encoding="utf-8",
    )
    outputs = [table_path, hash_path, report_path] if table_written else [report_path]
    manifest_path = run_dir / "manifest.json"
    finish_manifest(manifest, outputs=outputs, write_to=manifest_path)

    n_rows = sum(len(part["rows"]) for part in parts)
    n_sections = sum(len(part["sections"]) for part in parts)
    print(
        f"笔记 {len(parts)} 篇（池内 {sum(1 for p in parts if p['in_pool'])}）；合格章节 {n_sections}；表行数 {n_rows}"
    )
    print(
        f"主集一致性: 覆盖 {main_check.covered} 个主集新章节，一致 {main_check.matched}，"
        f"不一致 {len(main_check.mismatched)}（没复现出来 {main_check.missing}）；分数也全相同 {main_check.scores_identical}"
    )
    print(f"写入: {report_path}")
    print(f"写入: {manifest_path}")
    if not table_written:
        for note_key, section_id in main_check.mismatched:
            print(f"  不一致: {note_key} {section_id}")
        print("STOP: 主集一致性自检不通过（召回不可复现），未写出 recall_table.jsonl。")
        return 1
    print(f"recall_table.sha256: {digest}")
    print(f"写入: {table_path}")
    print(f"写入: {hash_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
