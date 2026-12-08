"""T04: replay timeline reconstruction and new-note pool selection.

Walks the author vault's git history on its mainline (first-parent only) to
build one :class:`NoteLineage` per distinct note (keyed by its *first* add
commit and path), then turns that into the dev/test pool of "new notes"
that the rest of the relation module replays judgments against.

Everything here is read-only against a local clone: ``build_lineage``,
``read_blob`` and ``select_pool`` only ever run read-only ``git``
subcommands (``log``, ``cat-file``, ``rev-parse``) against the clone path
they are given. Nothing here checks out, writes to, or otherwise mutates
the clone's working tree, and nothing here ever touches the author's own
checkout directly.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import math
from pathlib import Path, PurePosixPath
import random
import re
import subprocess
from typing import Literal, Sequence

from pydantic import BaseModel, Field

# A single commit that adds more than this many `.md` files is a bulk
# import (task card: an experience-based threshold, not tuned against any
# data). Those notes stay in the lineage map -- a later rename or edit must
# still resolve -- but are never eligible for the pool.
BULK_IMPORT_THRESHOLD = 10

# Default "the author has settled on this version" window used by
# creation_version(): how long after a note's first add we still look for
# edits before taking its content snapshot.
DEFAULT_CREATION_WINDOW = timedelta(hours=24)

# Non-printing separator used in the --format string below. It cannot
# appear in a commit hash or an ISO date, so splitting on it is safe; it is
# also never produced by `git log --raw` for a diff line, so a line
# starting with it is unambiguously a commit header, not a path.
_HEADER_PREFIX = "\x01"

# One line of `git log --raw` output, e.g.:
#   :100644 100644 <old_sha> <new_sha> R100\told/path.md\tnew/path.md
#   :000000 100644 <40 zeros> <new_sha> A\tpath.md
# Capture groups: new blob sha, status letter (score digits dropped), and
# the remainder (one path, or two tab-separated paths for a rename).
_RAW_LINE_RE = re.compile(r"^:\d{6} \d{6} [0-9a-f]+ ([0-9a-f]+) ([A-Z])\d*\t(.*)$")

# Obsidian/YAML frontmatter block at the very start of a note.
_FRONTMATTER_RE = re.compile(r"^---\n.*?\n---\n", re.DOTALL)


class NoteVersionRef(BaseModel):
    """One commit at which a note's content (or path) changed."""

    commit: str
    time: datetime
    path: str
    blob: str


class NoteLineage(BaseModel):
    """The full history of one note, keyed by its first add commit+path.

    ``note_key`` is stable across renames (``"n_" + sha1(first_path + "|"
    + first_add_commit)[:12]``, the T02 ID convention) so a note that
    changes directories still counts as the same note for pool/pair
    purposes.
    """

    note_key: str
    first_path: str
    first_add_commit: str
    first_add_time: datetime
    versions: list[NoteVersionRef] = Field(default_factory=list)
    deleted_at: datetime | None = None
    bulk_import: bool = False


# A lineage's pool verdict: either "eligible" or the one reason it was
# excluded. classify_notes() assigns exactly one of these per lineage, in
# this priority order (cheapest / least content-sensitive checks first).
PoolVerdict = Literal[
    "eligible",
    "bulk_import",
    "out_of_window",
    "excluded_dir",
    "dot_dir",
    "no_creation_version",
    "too_short",
]


@dataclass(frozen=True)
class ClassifiedNote:
    """One lineage's pool-eligibility verdict.

    Shared by ``select_pool`` (which only keeps ``reason == "eligible"``)
    and the CLI's reporting code (which counts every reason, including the
    exclusions) -- so the two never disagree about what is eligible.
    ``version`` is the note's creation_version(); it is only set when
    ``reason == "eligible"``.
    """

    lineage: NoteLineage
    reason: PoolVerdict
    version: NoteVersionRef | None = None


class PoolEntry(BaseModel):
    """One new note selected into the replay pool (one line of pool.jsonl)."""

    note_key: str
    first_add_commit: str
    first_add_time: datetime
    content_commit: str
    path: str
    snapshot_commit: str
    split: Literal["dev", "test"]


def _note_key(first_path: str, first_add_commit: str) -> str:
    """``"n_" + sha1(first_path + "|" + first_add_commit)[:12]`` (T02 ID convention)."""
    digest = hashlib.sha1(f"{first_path}|{first_add_commit}".encode("utf-8")).hexdigest()
    return f"n_{digest[:12]}"


def _run_git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return result.stdout


def read_blob(repo: Path, blob: str) -> str:
    """Return the text content of git blob ``blob`` inside ``repo``.

    Reads the object directly (``git cat-file -p``), so it works no matter
    which commit (if any) is currently checked out, and still works for a
    blob whose only remaining path was later deleted (the blob stays
    reachable through history as long as some commit's tree points to it).
    """
    return _run_git(repo, "cat-file", "-p", blob)


def file_at(repo: Path, commit: str, path: str) -> str | None:
    """Text of the file at vault-relative ``path`` in ``commit``, or ``None``.

    ``None`` means ``commit``'s tree has no file at exactly ``path`` (or the
    entry there is not a file). An unknown ``commit`` raises, like every
    other git call here. Read-only, same as :func:`read_blob` (T19: the
    revision set reads a note as it was in a given commit, and checks that
    a made-up file name is free in a snapshot).

    ``git ls-tree`` takes its path arguments literally (no wildcards); the
    returned name is still compared to ``path`` so only an exact match
    counts.
    """
    output = _run_git(repo, "ls-tree", "-z", "--full-tree", commit, "--", path)
    for record in output.split("\0"):
        if not record:
            continue
        meta, _, name = record.partition("\t")
        fields = meta.split(" ")
        if name == path and len(fields) == 3 and fields[1] == "blob":
            return read_blob(repo, fields[2])
    return None


@dataclass(frozen=True)
class _DiffEntry:
    status: str  # "A", "M", "D", "R", or (rarely) "T"; "C" never appears (-C not passed).
    paths: tuple[str, ...]  # (path,) for A/M/D/T; (old_path, new_path) for R.
    new_blob: str


def _parse_raw_log(output: str) -> list[tuple[str, datetime, list[_DiffEntry]]]:
    """Parse ``git log --raw --format=<_HEADER_PREFIX>%H<_HEADER_PREFIX>%cI`` output.

    Returns one ``(commit, commit_time, diff_entries)`` tuple per commit, in
    the order the lines appear (the caller passes ``--reverse``, so that is
    oldest-first). ``commit_time`` is the *committer* date (``%cI``), not
    the author date: for a merge commit this is when the content actually
    landed on the mainline, which is the definition ``first_add_time`` and
    the rest of this module use.
    """
    commits: list[tuple[str, datetime, list[_DiffEntry]]] = []
    current_entries: list[_DiffEntry] | None = None

    for line in output.splitlines():
        if line.startswith(_HEADER_PREFIX):
            _, commit_hash, date_str = line.split(_HEADER_PREFIX)
            commit_time = datetime.fromisoformat(date_str).astimezone(timezone.utc)
            current_entries = []
            commits.append((commit_hash, commit_time, current_entries))
            continue
        if not line.strip():
            continue
        if current_entries is None:  # pragma: no cover - defensive only
            continue
        match = _RAW_LINE_RE.match(line)
        if match is None:
            # Deliberately does not include `line` in the message: it may
            # contain a note path, and this can surface in a real-vault
            # run's error output.
            raise ValueError("build_lineage: unrecognized `git log --raw` diff line")
        new_blob, status, remainder = match.groups()
        paths = tuple(remainder.split("\t"))
        current_entries.append(_DiffEntry(status=status, paths=paths, new_blob=new_blob))

    return commits


def _new_lineage(note_key: str, path: str, commit: str, commit_time: datetime, blob: str) -> NoteLineage:
    return NoteLineage(
        note_key=note_key,
        first_path=path,
        first_add_commit=commit,
        first_add_time=commit_time,
        versions=[NoteVersionRef(commit=commit, time=commit_time, path=path, blob=blob)],
    )


def build_lineage(repo: Path) -> dict[str, NoteLineage]:
    """Reconstruct every markdown note's lineage from ``repo``'s mainline.

    Runs (once) the history walk the task card specifies, with ``--raw``
    in place of ``--name-status`` so the same pass also yields the blob
    hash each :class:`NoteVersionRef` needs (``--name-status`` alone gives
    no blob; see the task report for this)::

        git -c core.quotepath=false log --first-parent \\
            --diff-merges=first-parent -M -l0 --reverse --raw --no-abbrev \\
            --format=<commit + commit time> -- '*.md'

    Walks ``--first-parent`` history only (side-branch-only commits are
    skipped; a note introduced on a side branch gets its ``first_add_*``
    at the merge commit that brings it onto the mainline, because
    ``--diff-merges=first-parent`` makes a merge commit's diff "what this
    merge changed relative to staying on the mainline"), oldest-first,
    maintaining a "current path -> note_key" map:

    - ``A`` (add): a new lineage is born, keyed by (path, commit), with
      its first version already in ``versions``.
    - ``M`` (modify, and the rare mode-only ``T``): appends a
      :class:`NoteVersionRef` to the owning lineage (found by its
      *current* path).
    - ``R`` (rename, ``-M``): repoints the path map to the same
      ``note_key`` *and* appends a :class:`NoteVersionRef` at the new path
      (2026-11-27 review: Obsidian's "create untitled, write, then rename"
      habit means a rename commit's content often already differs from
      the pre-rename version -- e.g. a title written into the body -- so
      skipping it would hand ``creation_version`` a stale, pre-rename
      snapshot).
    - ``D`` (delete): records ``deleted_at`` on the owning lineage; no
      version is appended (there is no content to read going forward).

    A single commit that adds more than :data:`BULK_IMPORT_THRESHOLD`
    ``.md`` files has every one of those notes marked ``bulk_import=True``.
    """
    output = _run_git(
        repo,
        "-c",
        "core.quotepath=false",
        "log",
        "--first-parent",
        "--diff-merges=first-parent",
        "-M",
        "-l0",
        "--reverse",
        "--raw",
        "--no-abbrev",
        "--format=" + _HEADER_PREFIX + "%H" + _HEADER_PREFIX + "%cI",
        "--",
        "*.md",
    )
    commits = _parse_raw_log(output)

    lineages: dict[str, NoteLineage] = {}
    path_to_key: dict[str, str] = {}

    for commit, commit_time, entries in commits:
        added_keys: list[str] = []

        for entry in entries:
            status = entry.status

            if status == "A":
                path = entry.paths[0]
                note_key = _note_key(path, commit)
                lineages[note_key] = _new_lineage(note_key, path, commit, commit_time, entry.new_blob)
                path_to_key[path] = note_key
                added_keys.append(note_key)

            elif status == "R":
                old_path, new_path = entry.paths
                note_key = path_to_key.pop(old_path, None)
                if note_key is None:
                    # No known lineage at the rename source (should not
                    # happen walking from the repo's very first commit;
                    # kept as a defensive fallback). Treat the destination
                    # as a fresh add rather than silently losing the note.
                    note_key = _note_key(new_path, commit)
                    lineages[note_key] = _new_lineage(
                        note_key, new_path, commit, commit_time, entry.new_blob
                    )
                    added_keys.append(note_key)
                else:
                    lineages[note_key].versions.append(
                        NoteVersionRef(commit=commit, time=commit_time, path=new_path, blob=entry.new_blob)
                    )
                path_to_key[new_path] = note_key

            elif status == "D":
                path = entry.paths[0]
                note_key = path_to_key.pop(path, None)
                if note_key is not None:
                    lineages[note_key] = lineages[note_key].model_copy(
                        update={"deleted_at": commit_time}
                    )

            elif status in ("M", "T"):
                path = entry.paths[0]
                note_key = path_to_key.get(path)
                if note_key is None:
                    # Modified a path with no known lineage (same
                    # defensive fallback as the rename case above).
                    note_key = _note_key(path, commit)
                    lineages[note_key] = _new_lineage(note_key, path, commit, commit_time, entry.new_blob)
                    path_to_key[path] = note_key
                    added_keys.append(note_key)
                else:
                    lineages[note_key].versions.append(
                        NoteVersionRef(commit=commit, time=commit_time, path=path, blob=entry.new_blob)
                    )

            else:  # pragma: no cover - "C" never appears (-C not passed); anything else is unexpected.
                raise ValueError(f"build_lineage: unrecognized git diff status letter {status!r}")

        if len(added_keys) > BULK_IMPORT_THRESHOLD:
            for note_key in added_keys:
                lineages[note_key] = lineages[note_key].model_copy(update={"bulk_import": True})

    return lineages


def creation_version(
    lineage: NoteLineage, within: timedelta = DEFAULT_CREATION_WINDOW
) -> NoteVersionRef | None:
    """The note's last version within ``within`` of its first add.

    This is the content snapshot a new note is judged from: whatever the
    author left behind once they stopped actively editing a freshly
    created note. Returns ``None`` only if ``lineage`` has no version at
    or before the deadline; a lineage built by :func:`build_lineage` always
    has at least its add-time version, whose time equals ``first_add_time``
    (<= any non-negative deadline), so this is a defensive case rather
    than one that occurs in practice.
    """
    deadline = lineage.first_add_time + within
    candidates = [version for version in lineage.versions if version.time <= deadline]
    if not candidates:
        return None
    return max(candidates, key=lambda version: version.time)


def _lineage_paths(lineage: NoteLineage) -> set[str]:
    """Every path this note has ever occupied (first add + every version)."""
    paths = {lineage.first_path}
    paths.update(version.path for version in lineage.versions)
    return paths


def _excluded_by_dir(paths: set[str], exclude_dirs: Sequence[str]) -> bool:
    """True if any of ``paths`` has an ``exclude_dirs`` entry as an ancestor directory.

    Matches at any depth (e.g. both ``模板/x.md`` and ``子目录/模板/x.md``
    are excluded by a ``模板/`` entry), since the configured names are
    structural/reserved folder names, not full paths.
    """
    excluded_names = {name.strip("/") for name in exclude_dirs}
    if not excluded_names:
        return False
    for path in paths:
        parent_dirs = PurePosixPath(path).parts[:-1]
        if excluded_names.intersection(parent_dirs):
            return True
    return False


def _has_dot_prefixed_dir(paths: set[str]) -> bool:
    """True if any of ``paths`` has a directory component starting with ``.``.

    Matches at any depth, same as :func:`_excluded_by_dir` -- but unlike
    that check, this is not limited to the configured ``exclude_dirs``
    names: it catches *any* hidden/plugin directory (Obsidian's own
    ``.obsidian/``, a ``.pdftool/``-style plugin's generated notes, ...),
    which is never authored vault content regardless of what it is called.
    Only directory components count (``parts[:-1]``); a note file whose own
    name happens to start with ``.`` is unaffected by this rule.
    """
    for path in paths:
        parent_dirs = PurePosixPath(path).parts[:-1]
        if any(part.startswith(".") for part in parent_dirs):
            return True
    return False


def _strip_frontmatter(text: str) -> str:
    return _FRONTMATTER_RE.sub("", text, count=1)


def classify_notes(
    lineages: dict[str, NoteLineage],
    repo: Path,
    *,
    window: tuple[datetime, datetime],
    exclude_dirs: Sequence[str],
    min_chars: int,
) -> list[ClassifiedNote]:
    """Sort every lineage into the pool or exactly one exclusion-reason bucket.

    Used by both ``select_pool`` (keeps only ``reason == "eligible"``) and
    the ``build_pool.py`` CLI's report (counts every reason), so the
    "合格池大小" / "各排除原因计数" the CLI prints is always consistent
    with what actually gets sampled.

    Checks run window -> bulk_import -> excluded_dir -> dot_dir ->
    creation_version -> length: cheapest and least content-sensitive first,
    so ``read_blob`` (the only step that touches note content) only ever
    runs for a note that already passed every other filter.

    ``window`` is a half-open ``(start, end)`` interval on ``first_add_time``.
    """
    window_start, window_end = window
    results: list[ClassifiedNote] = []

    for lineage in lineages.values():
        if not (window_start <= lineage.first_add_time < window_end):
            results.append(ClassifiedNote(lineage, "out_of_window"))
            continue
        if lineage.bulk_import:
            results.append(ClassifiedNote(lineage, "bulk_import"))
            continue
        if _excluded_by_dir(_lineage_paths(lineage), exclude_dirs):
            results.append(ClassifiedNote(lineage, "excluded_dir"))
            continue
        if _has_dot_prefixed_dir(_lineage_paths(lineage)):
            results.append(ClassifiedNote(lineage, "dot_dir"))
            continue
        version = creation_version(lineage)
        if version is None:
            results.append(ClassifiedNote(lineage, "no_creation_version"))
            continue
        body = _strip_frontmatter(read_blob(repo, version.blob)).strip()
        if len(body) < min_chars:
            results.append(ClassifiedNote(lineage, "too_short"))
            continue
        results.append(ClassifiedNote(lineage, "eligible", version))

    return results


def _month_key(moment: datetime) -> str:
    return f"{moment.year:04d}-{moment.month:02d}"


def _largest_remainder_allocation(counts: dict[str, int], n: int) -> dict[str, int]:
    """Hamilton's largest-remainder method: proportional seats summing to ``n``.

    Ties on the fractional remainder are broken by ``key`` (ascending), so
    the allocation -- and therefore the sample, for a fixed ``seed`` -- is
    fully deterministic.
    """
    total = sum(counts.values())
    exact_shares = {key: n * count / total for key, count in counts.items()}
    allocation = {key: math.floor(share) for key, share in exact_shares.items()}
    remaining_seats = n - sum(allocation.values())
    by_remainder_desc = sorted(counts, key=lambda key: (-(exact_shares[key] - allocation[key]), key))
    for key in by_remainder_desc[:remaining_seats]:
        allocation[key] += 1
    return allocation


def _stratified_sample(eligible: list[ClassifiedNote], *, n: int, seed: int) -> list[ClassifiedNote]:
    """Sample ``n`` notes out of ``eligible``, stratified by calendar month.

    Deterministic for a given ``(eligible, n, seed)``: months are visited
    in sorted order and each month's candidates are sorted by ``note_key``
    before sampling, so the result does not depend on incidental input
    ordering, only on content and ``seed``.
    """
    if len(eligible) < n:
        raise ValueError(f"eligible pool too small for n={n}: only {len(eligible)} note(s)")
    if len(eligible) == n:
        return list(eligible)

    buckets: dict[str, list[ClassifiedNote]] = {}
    for candidate in eligible:
        buckets.setdefault(_month_key(candidate.lineage.first_add_time), []).append(candidate)

    allocation = _largest_remainder_allocation({month: len(bucket) for month, bucket in buckets.items()}, n)

    rng = random.Random(seed)
    sampled: list[ClassifiedNote] = []
    for month in sorted(buckets):
        bucket = sorted(buckets[month], key=lambda candidate: candidate.lineage.note_key)
        sampled.extend(rng.sample(bucket, k=allocation[month]))
    return sampled


def _first_parent_commit(repo: Path, commit: str) -> str:
    return _run_git(repo, "rev-parse", f"{commit}^1").strip()


def select_pool(
    lineages: dict[str, NoteLineage],
    repo: Path,
    *,
    window: tuple[datetime, datetime],
    exclude_dirs: Sequence[str],
    min_chars: int,
    n: int,
    seed: int,
) -> list[PoolEntry]:
    """Build the dev/test replay pool: eligibility -> stratified sample -> split.

    ``repo`` is not in the task card's signature for this function; it was
    added because ``min_chars`` filtering has to read each candidate's
    creation-version blob (``read_blob(repo, blob)``) and ``snapshot_commit``
    has to resolve ``first_add_commit``'s first parent -- both need the
    clone's path, which nothing else passed to ``select_pool`` provides.
    See the task report for this gap.

    Raises ``ValueError`` if the eligible pool (post window/bulk/dir/length
    filtering) has fewer than ``n`` notes.

    Selected notes are sorted by ``first_add_time`` (ties broken by
    ``note_key``). The cut point is the ``first_add_time`` of the note at
    sorted position ``floor(0.7 * n)`` (0-indexed, i.e. the
    ``floor(0.7*n) + 1``-th note); a note strictly earlier than that time
    is ``"dev"``, everything else -- including any note that shares the
    exact same ``first_add_time`` as the cut point, even one sorted before
    it -- is ``"test"`` (2026-11-27 review: a real run had one commit add
    several pool notes at once, splitting that one moment across dev and
    test; this guarantees every "test" note's first_add_time is strictly
    later than every "dev" note's, at the cost of "dev" sometimes having
    fewer than ``floor(0.7*n)`` notes when a tie lands on the cut point).
    """
    classified = classify_notes(lineages, repo, window=window, exclude_dirs=exclude_dirs, min_chars=min_chars)
    eligible = [item for item in classified if item.reason == "eligible"]
    sampled = _stratified_sample(eligible, n=n, seed=seed)
    sampled.sort(key=lambda item: (item.lineage.first_add_time, item.lineage.note_key))

    cutpoint_time = sampled[math.floor(0.7 * n)].lineage.first_add_time if sampled else None

    entries: list[PoolEntry] = []
    for item in sampled:
        version = item.version
        assert version is not None  # classify_notes only tags "eligible" with a version set.
        split: Literal["dev", "test"] = "dev" if item.lineage.first_add_time < cutpoint_time else "test"
        entries.append(
            PoolEntry(
                note_key=item.lineage.note_key,
                first_add_commit=item.lineage.first_add_commit,
                first_add_time=item.lineage.first_add_time,
                content_commit=version.commit,
                path=version.path,
                snapshot_commit=_first_parent_commit(repo, item.lineage.first_add_commit),
                split=split,
            )
        )
    return entries
