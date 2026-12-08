"""T19: the revision replay set ``revision-v1``.

A section the author edited in place (same file, same heading path, body
changed) inside the replay window gives two section pairs with the same two
passages in swapped roles:

- ``update``: the vault is the commit's first parent (it holds the earlier
  version ``E``); the later full note arrives as a new note. The pair
  (new ``L`` section, vault ``E`` section) is labeled ``merge``, with
  ``accepted = [merge, supersede]``.
- ``stale``: the vault is the commit itself (it holds ``L``); the earlier
  full note arrives as a new note. The pair (new ``E`` section, vault ``L``
  section) is labeled ``none``, with ``accepted = [link, none]``.

This module holds the mining and filtering (:func:`find_revisions`), the
size cap (:func:`cap_sections`), the pair building with recall and program
labels (:func:`build_revision_pairs`) and the self-check
(:func:`check_revision_set`). The command line is
``eval/relations/build_revision_pairs.py``; it passes in what lives in the
eval scripts (the window from ``build_pool.py``; the per-note section cap
and ``make_pair_id_v2`` from ``build_pairs.py``) so there is one copy of
each.

Every rule uses an existing constant; nothing here is tuned on the vault.
Read-only against git objects except :func:`build_revision_pairs`, which
checks out snapshot commits in the given clone (the caller restores it).
Nothing here prints; errors never carry a note path or text.
"""
from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
import hashlib
from pathlib import Path, PurePosixPath
import random
import re
import subprocess
from typing import Literal

from app.indexing.models import SectionV2
from app.relations.candidates import (
    parse_new_note_stable,
    recall_sections,
    section_body_char_count,
    section_ref_from_v2,
)
from app.relations.contracts import CandidatePair, LabelRecord, NoteVersion, Relation
from app.relations.live_inputs import (
    DEFAULT_K_EVAL_V2,
    DEFAULT_K_RECALL,
    MAX_CANDIDATES_PER_OLD_NOTE,
    MIN_CANDIDATE_BODY_CHARS,
    MIN_NEW_SECTION_BODY_CHARS,
    candidate_section_ref,
    new_section_body_chars,
    note_version_from_raw,
)
from app.relations.materials import build_materials_v2
from app.relations.snapshot import CachedEmbedder, EmbedCache, checkout, commit_time_of, path_index_at, sync_index
from app.relations.timeline import (
    BULK_IMPORT_THRESHOLD,
    DEFAULT_CREATION_WINDOW,
    NoteLineage,
    NoteVersionRef,
    PoolEntry,
    _excluded_by_dir,
    _first_parent_commit,
    _has_dot_prefixed_dir,
    _largest_remainder_allocation,
    file_at,
    read_blob,
)

DATASET_VERSION = "revision-v1"
GUIDELINE_VERSION = "revision-v1"
SOURCE = "revision"

Direction = Literal["update", "stale"]
DIRECTIONS: tuple[Direction, ...] = ("update", "stale")
CATEGORY: dict[str, str] = {"update": "revision.update", "stale": "revision.stale"}
LABEL: dict[str, Relation] = {"update": Relation.MERGE, "stale": Relation.NONE}
ACCEPTED: dict[str, list[Relation]] = {
    "update": [Relation.MERGE, Relation.SUPERSEDE],
    "stale": [Relation.LINK, Relation.NONE],
}
DIRECTION_OF_CATEGORY: dict[str, Direction] = {"revision.update": "update", "revision.stale": "stale"}
# The stale copy "arrives" one second after the commit, so it is strictly
# later than everything in its snapshot (the commit itself).
STALE_TIME_OFFSET = timedelta(seconds=1)

PairIdFn = Callable[[str, str, str, str, str], str]

# Ordered keys of the mining counts (stdout table / stats.json order).
SCAN_COUNT_KEYS: tuple[str, ...] = (
    "modifications_in_window",
    "removed_excluded_dir",
    "removed_bulk_commit",
    "removed_creation_window",
    "modifications_kept",
    "skipped_no_heading_path",
    "skipped_duplicate_heading_path",
    "skipped_duplicate_heading_path_pseudo",
    "changed_sections",
    "removed_short_body",
    "removed_one_sided",
    "removed_repeat_revision",
    "removed_per_note_cap",
    "sections_kept",
)

BUILD_COUNT_KEYS: tuple[str, ...] = (
    "sections_in",
    "snapshots",
    "dropped_not_in_top_k",
    "dropped_update_missing_only",
    "dropped_stale_missing_only",
    "dropped_both_missing",
    "dropped_text_mismatch",
    "sections_out",
    "sections_out_dev",
    "sections_out_test",
    "pairs_update",
    "pairs_stale",
    "labels_update",
    "labels_stale",
)

_SYNC_SUM_FIELDS = (
    "scanned_notes",
    "created_notes",
    "updated_notes",
    "skipped_unchanged_notes",
    "deleted_notes",
    "clamped_chunk_count",
    "section_fts_backfilled_rows",
)

_COPY_STEM_RE = re.compile(r"^(?P<stem>.*) (?P<n>[1-9][0-9]*)$")


# ---------------------------------------------------------------------------
# Mining
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Revision:
    """One section edited in place: ``early_text`` at ``parent``, ``late_text`` at ``commit``.

    ``note_key`` is the edited file's lineage key, ``path`` its path in both
    commits (an in-place modification never renames). ``position`` is the
    section's index among the later version's sections (document order).
    """

    note_key: str
    path: str
    commit: str
    parent: str
    commit_time: datetime
    heading_path: str
    early_text: str
    late_text: str
    position: int


@dataclass
class RevisionScan:
    revisions: list[Revision]
    counts: dict[str, int]


def _revision_order(revision: Revision) -> tuple[datetime, str, str, int]:
    return (revision.commit_time, revision.commit, revision.note_key, revision.position)


def _modifications(
    lineages: Mapping[str, NoteLineage], window_start: datetime, window_end: datetime
) -> list[tuple[NoteLineage, NoteVersionRef]]:
    """Every in-window ``(lineage, version)`` that is an in-place modification.

    ``build_lineage`` appends a version for an add (the first one), a
    modification and a rename; a modification is a later version at the
    same path as the one before it. ``window`` is half-open on commit time.
    """
    found: list[tuple[NoteLineage, NoteVersionRef]] = []
    for lineage in lineages.values():
        for previous, version in zip(lineage.versions, lineage.versions[1:]):
            if version.path != previous.path:
                continue
            if window_start <= version.time < window_end:
                found.append((lineage, version))
    found.sort(key=lambda item: (item[1].time, item[1].commit, item[0].note_key))
    return found


def _md_files_changed(repo: Path, parent: str, commit: str) -> int:
    """How many ``.md`` files ``commit`` changes against its first parent.

    Every status counts (add, modify, rename, delete); rename detection is
    the same as ``build_lineage``'s (``-M -l0``), so a move counts once.
    """
    result = subprocess.run(
        [
            "git", "-C", str(repo), "-c", "core.quotepath=false", "diff-tree", "-r", "--no-commit-id",
            "--name-only", "-z", "-M", "-l0", parent, commit, "--", "*.md",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return sum(1 for name in result.stdout.split("\0") if name)


def _sections_of(raw_text: str, *, path: str, note_key: str, when: datetime) -> list[SectionV2]:
    """The note's v2 sections, parsed exactly as a new note is (frontmatter
    removed by ``note_version_from_raw``, then ``parse_new_note_stable``)."""
    note = note_version_from_raw(
        note_key=f"revscan_{note_key}", path=path, commit="", first_add_time=when, raw_text=raw_text
    )
    return list(parse_new_note_stable(note).sections_v2)


def _text_lines(text: str) -> set[str]:
    """Non-blank lines, each with leading/trailing whitespace removed."""
    return {line.strip() for line in text.split("\n") if line.strip()}


def has_two_sided_change(early_text: str, late_text: str) -> bool:
    """True when each version has a non-blank line the other does not."""
    early, late = _text_lines(early_text), _text_lines(late_text)
    return bool(early - late) and bool(late - early)


def find_revisions(
    repo: Path,
    lineages: Mapping[str, NoteLineage],
    *,
    window_start: datetime,
    window_end: datetime,
    exclude_dirs: Sequence[str],
    seed: int,
    max_sections_per_note: int,
    min_body_chars: int = MIN_NEW_SECTION_BODY_CHARS,
) -> RevisionScan:
    """Mine the in-window in-place section edits and apply the card's filters.

    Per modification ``(commit, file)``, in this order: excluded or
    dot-prefixed directory; bulk commit (more than ``BULK_IMPORT_THRESHOLD``
    ``.md`` files changed); not more than ``DEFAULT_CREATION_WINDOW`` after
    the file's first add. Then both versions are parsed and every heading
    path that occurs exactly once in each, with different text, is a
    changed section. A changed section without a heading path, or whose
    heading path occurs more than once in either version, is skipped and
    counted (never guessed). Per section, in this order: both bodies
    ``>= min_body_chars``; each version has a line the other lacks; one
    revision per ``(file, heading path)`` (seeded draw); at most
    ``max_sections_per_note`` sections per ``(commit, file)`` (seeded draw).
    Each step's removals are counted under :data:`SCAN_COUNT_KEYS`.
    """
    counts = {key: 0 for key in SCAN_COUNT_KEYS}
    modifications = _modifications(lineages, window_start, window_end)
    counts["modifications_in_window"] = len(modifications)

    parents: dict[str, str] = {}
    changed_files: dict[str, int] = {}
    changed: list[Revision] = []

    for lineage, version in modifications:
        if _excluded_by_dir({version.path}, exclude_dirs) or _has_dot_prefixed_dir({version.path}):
            counts["removed_excluded_dir"] += 1
            continue
        parent = parents.get(version.commit)
        if parent is None:
            parent = _first_parent_commit(repo, version.commit)
            parents[version.commit] = parent
        n_changed = changed_files.get(version.commit)
        if n_changed is None:
            n_changed = _md_files_changed(repo, parent, version.commit)
            changed_files[version.commit] = n_changed
        if n_changed > BULK_IMPORT_THRESHOLD:
            counts["removed_bulk_commit"] += 1
            continue
        if version.time - lineage.first_add_time <= DEFAULT_CREATION_WINDOW:
            counts["removed_creation_window"] += 1
            continue
        counts["modifications_kept"] += 1

        early_raw = file_at(repo, parent, version.path)
        late_raw = file_at(repo, version.commit, version.path)
        if early_raw is None or late_raw is None:
            raise ValueError(f"find_revisions: {lineage.note_key} has no file at its path in {version.commit[:12]}")
        early_sections = _sections_of(
            early_raw, path=version.path, note_key=lineage.note_key, when=lineage.first_add_time
        )
        late_sections = _sections_of(
            late_raw, path=version.path, note_key=lineage.note_key, when=lineage.first_add_time
        )
        changed.extend(
            _changed_sections(
                early_sections,
                late_sections,
                lineage=lineage,
                version=version,
                parent=parent,
                counts=counts,
            )
        )

    counts["changed_sections"] = len(changed)

    long_enough: list[Revision] = []
    for revision in changed:
        if (
            new_section_body_chars(revision.early_text) < min_body_chars
            or new_section_body_chars(revision.late_text) < min_body_chars
        ):
            counts["removed_short_body"] += 1
            continue
        long_enough.append(revision)

    two_sided: list[Revision] = []
    for revision in long_enough:
        if not has_two_sided_change(revision.early_text, revision.late_text):
            counts["removed_one_sided"] += 1
            continue
        two_sided.append(revision)

    one_per_section = _one_revision_per_section(two_sided, seed=seed)
    counts["removed_repeat_revision"] = len(two_sided) - len(one_per_section)

    capped = _cap_per_note(one_per_section, seed=seed, max_sections_per_note=max_sections_per_note)
    counts["removed_per_note_cap"] = len(one_per_section) - len(capped)
    counts["sections_kept"] = len(capped)
    return RevisionScan(revisions=sorted(capped, key=_revision_order), counts=counts)


def _changed_sections(
    early_sections: Sequence[SectionV2],
    late_sections: Sequence[SectionV2],
    *,
    lineage: NoteLineage,
    version: NoteVersionRef,
    parent: str,
    counts: dict[str, int],
) -> list[Revision]:
    early_by_path: dict[str | None, list[SectionV2]] = {}
    for section in early_sections:
        early_by_path.setdefault(section.heading_path, []).append(section)
    late_by_path: dict[str | None, list[SectionV2]] = {}
    first_position: dict[str | None, int] = {}
    for position, section in enumerate(late_sections):
        late_by_path.setdefault(section.heading_path, []).append(section)
        first_position.setdefault(section.heading_path, position)

    found: list[Revision] = []
    for heading_path, late_group in late_by_path.items():
        early_group = early_by_path.get(heading_path)
        if not early_group:
            continue
        if [section.text for section in early_group] == [section.text for section in late_group]:
            continue
        if not heading_path:
            counts["skipped_no_heading_path"] += 1
            continue
        if len(early_group) != 1 or len(late_group) != 1:
            counts["skipped_duplicate_heading_path"] += 1
            if any(section.is_pseudo for section in (*early_group, *late_group)):
                counts["skipped_duplicate_heading_path_pseudo"] += 1
            continue
        found.append(
            Revision(
                note_key=lineage.note_key,
                path=version.path,
                commit=version.commit,
                parent=parent,
                commit_time=version.time,
                heading_path=heading_path,
                early_text=early_group[0].text,
                late_text=late_group[0].text,
                position=first_position[heading_path],
            )
        )
    return found


def _one_revision_per_section(revisions: Sequence[Revision], *, seed: int) -> list[Revision]:
    """Keep one revision per ``(file, heading path)``; with several, a seeded
    draw (``random.Random(f"{seed}:{note_key}:{heading_path}")``) over them
    in time order, so the pick does not depend on input order."""
    groups: dict[tuple[str, str], list[Revision]] = {}
    for revision in revisions:
        groups.setdefault((revision.note_key, revision.heading_path), []).append(revision)
    kept: list[Revision] = []
    for (note_key, heading_path), group in groups.items():
        ordered = sorted(group, key=_revision_order)
        if len(ordered) == 1:
            kept.append(ordered[0])
            continue
        kept.append(random.Random(f"{seed}:{note_key}:{heading_path}").choice(ordered))
    return kept


def _cap_per_note(revisions: Sequence[Revision], *, seed: int, max_sections_per_note: int) -> list[Revision]:
    """At most ``max_sections_per_note`` sections per ``(commit, file)``; with
    more, a seeded draw (``random.Random(f"{seed}:{commit}:{note_key}")``)
    over them in document order."""
    groups: dict[tuple[str, str], list[Revision]] = {}
    for revision in revisions:
        groups.setdefault((revision.commit, revision.note_key), []).append(revision)
    kept: list[Revision] = []
    for (commit, note_key), group in groups.items():
        ordered = sorted(group, key=lambda revision: revision.position)
        if len(ordered) <= max_sections_per_note:
            kept.extend(ordered)
            continue
        rng = random.Random(f"{seed}:{commit}:{note_key}")
        picked = sorted(rng.sample(range(len(ordered)), max_sections_per_note))
        kept.extend(ordered[index] for index in picked)
    return kept


# ---------------------------------------------------------------------------
# Split and size cap
# ---------------------------------------------------------------------------


def dev_cutoff(pool: Sequence[PoolEntry]) -> datetime:
    """The latest ``first_add_time`` among the replay pool's dev notes."""
    dev_times = [entry.first_add_time for entry in pool if entry.split == "dev"]
    if not dev_times:
        raise ValueError("dev_cutoff: the pool has no dev note")
    return max(dev_times)


def split_of(commit_time: datetime, cutoff: datetime) -> Literal["dev", "test"]:
    """``dev`` when the revision's commit is not later than ``cutoff``."""
    return "dev" if commit_time <= cutoff else "test"


def cap_sections(
    revisions: Sequence[Revision], *, max_sections: int, seed: int, cutoff: datetime
) -> list[Revision]:
    """At most ``max_sections`` revisions; above that, a seeded draw with dev
    and test keeping their proportions (largest remainder, same helper as
    the pool's month strata; ``random.Random(f"{seed}:{split}")`` per split)."""
    ordered = sorted(revisions, key=_revision_order)
    if len(ordered) <= max_sections:
        return ordered
    by_split: dict[str, list[Revision]] = {}
    for revision in ordered:
        by_split.setdefault(split_of(revision.commit_time, cutoff), []).append(revision)
    allocation = _largest_remainder_allocation({split: len(group) for split, group in by_split.items()}, max_sections)
    picked: list[Revision] = []
    for split in sorted(by_split):
        group = by_split[split]
        rng = random.Random(f"{seed}:{split}")
        picked.extend(group[index] for index in sorted(rng.sample(range(len(group)), allocation[split])))
    return sorted(picked, key=_revision_order)


# ---------------------------------------------------------------------------
# The made-up new note
# ---------------------------------------------------------------------------


def copy_path(path: str, exists: Callable[[str], bool]) -> str:
    """``path`` with `` 1`` after the file name's stem (`` 2``, `` 3``, ... if
    taken) -- the name Obsidian gives a duplicated file. Same folder."""
    posix = PurePosixPath(path)
    number = 1
    while True:
        candidate = str(posix.with_name(f"{posix.stem} {number}{posix.suffix}"))
        if not exists(candidate):
            return candidate
        number += 1


def is_copy_path(new_path: str, original_path: str) -> bool:
    """True when ``new_path`` is ``original_path`` renamed by :func:`copy_path`'s rule."""
    new, original = PurePosixPath(new_path), PurePosixPath(original_path)
    if new.parent != original.parent or new.suffix != original.suffix:
        return False
    match = _COPY_STEM_RE.match(new.stem)
    return match is not None and match.group("stem") == original.stem


def revision_note_key(note_key: str, commit: str, direction: str) -> str:
    """``"rev_" + sha1(note_key|commit|direction)[:12]``: the made-up new
    note's key, recomputable from the edited file's lineage key, the
    revision commit and the direction."""
    digest = hashlib.sha1(f"{note_key}|{commit}|{direction}".encode("utf-8")).hexdigest()
    return f"rev_{digest[:12]}"


# ---------------------------------------------------------------------------
# Pairs, recall and program labels
# ---------------------------------------------------------------------------


@dataclass
class RevisionBuild:
    pairs: list[CandidatePair]
    labels: list[LabelRecord]
    counts: dict[str, int]
    sync_totals: dict[str, int] = field(default_factory=dict)
    embed_counts: dict[str, int] = field(default_factory=dict)


@dataclass
class _Group:
    """One ``(commit, file)``: its kept sections share one made-up note per direction."""

    note_key: str
    path: str
    commit: str
    parent: str
    commit_time: datetime
    revisions: list[Revision]
    early_raw: str = ""
    late_raw: str = ""
    early_commit: str = ""
    new_path: str = ""
    split: str = ""


@dataclass
class _Outcome:
    pairs: list[CandidatePair]
    designated: CandidatePair | None
    text_mismatch: bool = False


def _version_at(lineage: NoteLineage, when: datetime) -> NoteVersionRef:
    """The lineage's last version at or before ``when`` (same rule as
    ``snapshot.path_index_at`` and ``build_pairs._version_as_of``)."""
    versions = [version for version in lineage.versions if version.time <= when]
    if not versions:
        raise ValueError("build_revision_pairs: candidate lineage has no version at or before its snapshot")
    return max(versions, key=lambda version: version.time)


def _prepare_group(clone: Path, lineages: Mapping[str, NoteLineage], group: _Group, cutoff: datetime) -> None:
    group.early_raw = file_at(clone, group.parent, group.path) or ""
    group.late_raw = file_at(clone, group.commit, group.path) or ""
    if not group.early_raw or not group.late_raw:
        raise ValueError(f"build_revision_pairs: {group.note_key} missing in {group.commit[:12]} or its parent")
    versions = lineages[group.note_key].versions
    index = next(
        (i for i, version in enumerate(versions) if version.commit == group.commit and version.path == group.path),
        None,
    )
    if index is None or index == 0:
        raise ValueError(f"build_revision_pairs: {group.note_key} has no earlier version before {group.commit[:12]}")
    previous = versions[index - 1]
    if read_blob(clone, previous.blob) != group.early_raw:
        raise ValueError(f"build_revision_pairs: {group.note_key}'s earlier version does not match the parent commit")
    group.early_commit = previous.commit
    group.new_path = copy_path(
        group.path,
        lambda candidate: file_at(clone, group.parent, candidate) is not None
        or file_at(clone, group.commit, candidate) is not None,
    )
    group.split = split_of(group.commit_time, cutoff)


def build_revision_pairs(
    revisions: Sequence[Revision],
    *,
    clone: Path,
    db: Path,
    lineages: Mapping[str, NoteLineage],
    embedder: CachedEmbedder,
    embed_cache: EmbedCache,
    embed_model: str,
    exclude_dirs: Sequence[str],
    cutoff: datetime,
    make_pair_id: PairIdFn,
    tool_version: str,
    k_recall: int = DEFAULT_K_RECALL,
    k_eval: int = DEFAULT_K_EVAL_V2,
    max_per_note: int = MAX_CANDIDATES_PER_OLD_NOTE,
    min_candidate_body_chars: int = MIN_CANDIDATE_BODY_CHARS,
    progress: Callable[[int, int], None] | None = None,
) -> RevisionBuild:
    """Both directions for every revision: snapshot checkout + ``sync_index``,
    the made-up new note, ``recall_sections`` top ``k_eval`` (same arguments
    as ``build_pairs_v2``), one ``CandidatePair`` per hit, and one program
    label on the designated pair (the edited file's section with the same
    heading path). A revision whose designated pair is missing from either
    direction's top ``k_eval`` loses both directions (counted).

    Snapshots are visited in commit-time order so consecutive syncs stay
    small. Output order: revision group (commit time, commit, file) ->
    direction (update, stale) -> section document order -> fused rank;
    labels follow their pairs. The caller restores the clone's checkout.
    """
    counts = {key: 0 for key in BUILD_COUNT_KEYS}
    counts["sections_in"] = len(revisions)

    groups: dict[tuple[str, str], _Group] = {}
    for revision in sorted(revisions, key=_revision_order):
        key = (revision.commit, revision.note_key)
        group = groups.get(key)
        if group is None:
            group = _Group(
                note_key=revision.note_key,
                path=revision.path,
                commit=revision.commit,
                parent=revision.parent,
                commit_time=revision.commit_time,
                revisions=[],
            )
            groups[key] = group
        group.revisions.append(revision)
    ordered_groups = list(groups.values())
    for group in ordered_groups:
        group.revisions.sort(key=lambda revision: revision.position)
        _prepare_group(clone, lineages, group, cutoff)

    snapshot_times: dict[str, datetime] = {}
    jobs: dict[str, list[tuple[int, Direction]]] = {}
    for index, group in enumerate(ordered_groups):
        for direction, snapshot in (("update", group.parent), ("stale", group.commit)):
            if snapshot not in snapshot_times:
                snapshot_times[snapshot] = commit_time_of(clone, snapshot)
            jobs.setdefault(snapshot, []).append((index, direction))  # type: ignore[arg-type]
    snapshots = sorted(jobs, key=lambda commit: (snapshot_times[commit], commit))
    counts["snapshots"] = len(snapshots)

    outcomes: dict[tuple[int, int, str], _Outcome] = {}
    sync_totals = {name: 0 for name in _SYNC_SUM_FIELDS}
    start_hits, start_misses = embedder.cache_hit_count, embedder.cache_miss_count
    sync_hits = sync_misses = 0

    for done, snapshot in enumerate(snapshots):
        checkout(clone, snapshot)
        hits_before, misses_before = embedder.cache_hit_count, embedder.cache_miss_count
        stats = sync_index(db, clone, exclude_dirs=exclude_dirs, embedder=embedder)
        sync_hits += embedder.cache_hit_count - hits_before
        sync_misses += embedder.cache_miss_count - misses_before
        for name in _SYNC_SUM_FIELDS:
            sync_totals[name] += int(getattr(stats, name))
        snapshot_time = snapshot_times[snapshot]
        lineage_index = path_index_at(lineages, snapshot_time)
        candidate_notes: dict[str, NoteVersion] = {}

        def candidate_note(note_key: str) -> NoteVersion:
            note = candidate_notes.get(note_key)
            if note is None:
                lineage = lineages[note_key]
                version = _version_at(lineage, snapshot_time)
                raw = read_blob(clone, version.blob)
                if file_at(clone, snapshot, version.path) != raw:
                    # Commit times out of order around this snapshot; never
                    # freeze a candidate whose text is not the snapshot's.
                    raise ValueError(
                        f"build_revision_pairs: candidate {note_key} does not match snapshot {snapshot[:12]}"
                    )
                note = note_version_from_raw(
                    note_key=note_key,
                    path=version.path,
                    commit=version.commit,
                    first_add_time=lineage.first_add_time,
                    raw_text=raw,
                )
                candidate_notes[note_key] = note
            return note

        for group_index, direction in jobs[snapshot]:
            group = ordered_groups[group_index]
            if direction == "update":
                raw, new_commit, first_add = group.late_raw, group.commit, group.commit_time
            else:
                raw, new_commit, first_add = group.early_raw, group.early_commit, group.commit_time + STALE_TIME_OFFSET
            new_note = note_version_from_raw(
                note_key=revision_note_key(group.note_key, group.commit, direction),
                path=group.new_path,
                commit=new_commit,
                first_add_time=first_add,
                raw_text=raw,
            )
            parsed_sections = parse_new_note_stable(new_note).sections_v2
            for revision_index, revision in enumerate(group.revisions):
                new_text = revision.late_text if direction == "update" else revision.early_text
                expected_candidate_text = revision.early_text if direction == "update" else revision.late_text
                matches = [s for s in parsed_sections if s.heading_path == revision.heading_path]
                if len(matches) != 1 or matches[0].text != new_text:
                    raise ValueError("build_revision_pairs: the made-up note does not hold the revised section once")
                new_section = section_ref_from_v2(matches[0])
                hits = recall_sections(
                    db,
                    new_section,
                    new_note,
                    lineage_index=lineage_index,
                    k=k_recall,
                    max_per_note=max_per_note,
                    embed_cache=embed_cache,
                    embed_model=embed_model,
                    embedder=embedder,
                    min_candidate_body_chars=min_candidate_body_chars,
                )[:k_eval]
                outcome = _Outcome(pairs=[], designated=None)
                for hit in hits:
                    candidate = candidate_note(hit.note_key)
                    candidate_section, section_note_path = candidate_section_ref(db, hit.section_id)
                    if section_note_path != candidate.path:
                        raise ValueError(
                            f"build_revision_pairs: section {hit.section_id} does not belong to candidate "
                            f"{hit.note_key}'s snapshot version"
                        )
                    pair = CandidatePair(
                        pair_id=make_pair_id(
                            new_note.note_key,
                            new_section.section_id,
                            candidate.note_key,
                            candidate_section.section_id,
                            snapshot,
                        ),
                        dataset_version=DATASET_VERSION,
                        source=SOURCE,
                        split=group.split,  # type: ignore[arg-type]
                        snapshot_commit=snapshot,
                        new_note=new_note,
                        candidate=candidate,
                        new_section=new_section,
                        candidate_section=candidate_section,
                        recall=hit.recall,
                        materials=build_materials_v2(new_note, new_section, candidate, candidate_section),
                    )
                    outcome.pairs.append(pair)
                    if hit.note_key == group.note_key and candidate_section.heading_path == revision.heading_path:
                        if candidate_section.text != expected_candidate_text:
                            outcome.text_mismatch = True
                        else:
                            outcome.designated = pair
                outcomes[(group_index, revision_index, direction)] = outcome
        if progress is not None:
            progress(done + 1, len(snapshots))

    pairs: list[CandidatePair] = []
    labels: list[LabelRecord] = []
    for group_index, group in enumerate(ordered_groups):
        kept_indexes: list[int] = []
        for revision_index in range(len(group.revisions)):
            update = outcomes[(group_index, revision_index, "update")]
            stale = outcomes[(group_index, revision_index, "stale")]
            if update.text_mismatch or stale.text_mismatch:
                counts["dropped_text_mismatch"] += 1
                continue
            if update.designated is None or stale.designated is None:
                counts["dropped_not_in_top_k"] += 1
                if update.designated is None and stale.designated is None:
                    counts["dropped_both_missing"] += 1
                elif update.designated is None:
                    counts["dropped_update_missing_only"] += 1
                else:
                    counts["dropped_stale_missing_only"] += 1
                continue
            kept_indexes.append(revision_index)
        for direction in DIRECTIONS:
            for revision_index in kept_indexes:
                outcome = outcomes[(group_index, revision_index, direction)]
                assert outcome.designated is not None
                pairs.extend(outcome.pairs)
                labels.append(_program_label(outcome.designated, direction, tool_version=tool_version))
                counts[f"pairs_{direction}"] += len(outcome.pairs)
                counts[f"labels_{direction}"] += 1
        counts["sections_out"] += len(kept_indexes)
        counts[f"sections_out_{group.split}"] += len(kept_indexes)

    total_hits = embedder.cache_hit_count - start_hits
    total_misses = embedder.cache_miss_count - start_misses
    return RevisionBuild(
        pairs=pairs,
        labels=labels,
        counts=counts,
        sync_totals=sync_totals,
        embed_counts={
            "sync_cache_hits": sync_hits,
            "sync_cache_misses": sync_misses,
            "section_cache_hits": total_hits - sync_hits,
            "section_cache_misses": total_misses - sync_misses,
        },
    )


def _program_label(pair: CandidatePair, direction: Direction, *, tool_version: str) -> LabelRecord:
    """The designated pair's program label. ``labeled_at`` is the made-up
    note's arrival time, so a rebuild writes the very same record."""
    return LabelRecord(
        pair_id=pair.pair_id,
        annotator="program",
        label=LABEL[direction],
        sure=True,
        guideline_version=GUIDELINE_VERSION,
        tool_version=tool_version,
        labeled_at=pair.new_note.first_add_time,
        accepted=list(ACCEPTED[direction]),
        category=CATEGORY[direction],
    )


# ---------------------------------------------------------------------------
# Self-check (task card §5)
# ---------------------------------------------------------------------------

CHECK_RULES: tuple[str, ...] = (
    f"每对都有两个章节，dataset_version 全是 {DATASET_VERSION}、source 是 {SOURCE}，pair_id 不重复、能由字段重算",
    "每个新章节恰好有一对带标签；带标签的对，候选和新章节在同一个原文件、标题路径相同",
    "每个节的两个方向都在；两个方向的正文互换",
    "update / stale 的标签和 accepted 符合约定（stale 的新笔记比 update 晚 1 秒）",
    "两个方向的新笔记路径相同",
    "切分和切分点一致；每个原文件、每个标题路径只出现一次修订",
    f"新章节正文不少于 {MIN_NEW_SECTION_BODY_CHARS} 字；候选不是空壳（正文不少于 {MIN_CANDIDATE_BODY_CHARS} 字）",
)


def check_revision_set(
    pairs: Sequence[CandidatePair],
    labels: Sequence[LabelRecord],
    *,
    cutoff: datetime,
    make_pair_id: PairIdFn,
) -> list[int]:
    """Violation count per rule of :data:`CHECK_RULES` (same order).

    Units: rule 1 and 7 count pairs; rule 2 counts new sections plus bad or
    orphan labels; rule 3 and 5 count revisions; rule 4 counts labels plus
    revisions with the wrong time offset; rule 6 counts pairs on the wrong
    side of the cut plus extra revisions of one section.
    """
    violations = [0] * len(CHECK_RULES)
    pair_by_id: dict[str, CandidatePair] = {}
    id_counts = Counter(pair.pair_id for pair in pairs)

    for pair in pairs:
        pair_by_id.setdefault(pair.pair_id, pair)
        bad = (
            pair.new_section is None
            or pair.candidate_section is None
            or pair.dataset_version != DATASET_VERSION
            or pair.source != SOURCE
            or not pair.pair_id
            or id_counts[pair.pair_id] > 1
        )
        if not bad:
            assert pair.new_section is not None and pair.candidate_section is not None
            bad = pair.pair_id != make_pair_id(
                pair.new_note.note_key,
                pair.new_section.section_id,
                pair.candidate.note_key,
                pair.candidate_section.section_id,
                pair.snapshot_commit,
            )
        if bad:
            violations[0] += 1
        if pair.new_section is not None and pair.candidate_section is not None:
            if (
                new_section_body_chars(pair.new_section.text) < MIN_NEW_SECTION_BODY_CHARS
                or section_body_char_count(pair.candidate_section.text) < MIN_CANDIDATE_BODY_CHARS
            ):
                violations[6] += 1

    # Rule 2 (labels <-> new sections) and rule 4 (label contents).
    labels_by_pair: dict[str, list[LabelRecord]] = {}
    for label in labels:
        labels_by_pair.setdefault(label.pair_id, []).append(label)
    labeled: list[tuple[CandidatePair, LabelRecord, Direction]] = []
    for pair_id, group in labels_by_pair.items():
        pair = pair_by_id.get(pair_id)
        if pair is None or len(group) > 1:
            violations[1] += len(group)
            continue
        label = group[0]
        direction = DIRECTION_OF_CATEGORY.get(label.category or "")
        if (
            direction is None
            or label.annotator != "program"
            or not label.sure
            or label.guideline_version != GUIDELINE_VERSION
            or label.label != LABEL[direction]
            or label.accepted != ACCEPTED[direction]
        ):
            violations[3] += 1
        if direction is None:
            continue
        labeled.append((pair, label, direction))

    labeled_per_section = Counter(
        (pair.new_note.note_key, pair.new_section.section_id) for pair, _label, _d in labeled if pair.new_section
    )
    sections = {
        (pair.new_note.note_key, pair.new_section.section_id) for pair in pairs if pair.new_section is not None
    }
    violations[1] += sum(1 for key in sections if labeled_per_section.get(key, 0) != 1)
    for pair, _label, _direction in labeled:
        if (
            pair.new_section is None
            or pair.candidate_section is None
            or not is_copy_path(pair.new_note.path, pair.candidate.path)
            or not pair.candidate_section.heading_path
            or pair.new_section.heading_path != pair.candidate_section.heading_path
        ):
            violations[1] += 1

    # Rules 3-6 per revision: (edited file, heading path, revision commit).
    by_revision: dict[tuple[str, str, str], dict[str, list[CandidatePair]]] = {}
    direction_of_note: dict[str, Direction] = {}
    for pair, _label, direction in labeled:
        if pair.candidate_section is None:
            continue
        revision_commit = pair.new_note.commit if direction == "update" else pair.candidate.commit
        key = (pair.candidate.note_key, pair.candidate_section.heading_path, revision_commit)
        by_revision.setdefault(key, {}).setdefault(direction, []).append(pair)
        direction_of_note[pair.new_note.note_key] = direction

    revisions_per_section: Counter[tuple[str, str]] = Counter()
    for (note_key, heading_path, _commit), directions in by_revision.items():
        revisions_per_section[(note_key, heading_path)] += 1
        update_pairs, stale_pairs = directions.get("update", []), directions.get("stale", [])
        if len(update_pairs) != 1 or len(stale_pairs) != 1:
            violations[2] += 1
            continue
        update, stale = update_pairs[0], stale_pairs[0]
        assert update.new_section and update.candidate_section and stale.new_section and stale.candidate_section
        if (
            update.new_section.text != stale.candidate_section.text
            or update.candidate_section.text != stale.new_section.text
        ):
            violations[2] += 1
        if stale.new_note.first_add_time - update.new_note.first_add_time != STALE_TIME_OFFSET:
            violations[3] += 1
        if update.new_note.path != stale.new_note.path:
            violations[4] += 1
    violations[5] += sum(count - 1 for count in revisions_per_section.values() if count > 1)

    for pair in pairs:
        direction = direction_of_note.get(pair.new_note.note_key)
        if direction is None:
            violations[5] += 1
            continue
        commit_time = pair.new_note.first_add_time - (STALE_TIME_OFFSET if direction == "stale" else timedelta(0))
        if pair.split != split_of(commit_time, cutoff):
            violations[5] += 1

    return violations
