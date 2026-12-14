"""M4a: section pairs for the teacher's training data, from one snapshot of the vault.

Every note of one snapshot commit takes one turn as "the new note"; its
eligible sections (``live_inputs.eligible_sections``, the v2 rule), at most
``k_sections`` of them drawn with the caller's ``sample_sections`` (the v2
formula from ``eval/relations/build_pairs.py``), are each recalled against a
section index of that same snapshot with ``candidates.recall_sections`` and
the v2 arguments (top 10, at most 2 per old note, empty shells dropped), and
the top ``k_eval`` hits become pairs, exactly as ``build_pairs_v2`` builds
them. The new note's own sections are never its candidates (``recall_sections``
drops the indexed note whose path is the new note's).

Two ways to choose the new notes (``mode``):

- ``early`` (dataset ``teacher-early-v1``, split ``dev``): every note visible
  in the snapshot except those on the exclusion list (the replay set's new
  notes). Listed notes are never written into the snapshot's working copy,
  so they are not indexed: they are neither new notes nor candidates, and
  every new section still gets its full ``k_eval`` candidates from the rest.
- ``holdout`` (dataset ``teacher-holdout-v1``, split ``test``): only notes
  whose first add time (``timeline.build_lineage``) is not earlier than
  ``added_since``; nothing is excluded.

A note matches the exclusion list when its ``note_key`` is on it, or its path
in the snapshot equals a listed path after Unicode NFC normalisation (the
key catches a listed note renamed after it was replayed).

Visible new notes: not under an ``exclude_dirs`` folder or a dot-prefixed
folder (the v2 pool's rules), judged on the note's path in the snapshot.
The library side is what ``snapshot.sync_index`` indexes from the working
copy, as in the v2 replay.

The working copy is written from git objects (``ls-tree`` + ``cat-file``):
the clone's own working tree is never touched. Its absolute location enters
every library ``section_id`` (``parser.py``), so callers keep it fixed.
Nothing here prints or returns a note's title, path or text, except inside
the pairs themselves.
"""
from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path, PurePosixPath
import shutil
import subprocess
import unicodedata

from app.indexing.models import SectionV2
from app.relations.candidates import (
    build_section_vector_index,
    count_empty_shell_sections,
    parse_new_note_stable,
    recall_sections,
    section_body_char_count,
    section_ref_from_v2,
)
from app.relations.contracts import CandidatePair, NoteVersion
from app.relations.jsonl import read_jsonl
from app.relations.live_inputs import (
    DEFAULT_K_EVAL_V2,
    DEFAULT_K_RECALL,
    MAX_CANDIDATES_PER_OLD_NOTE,
    MIN_CANDIDATE_BODY_CHARS,
    MIN_NEW_SECTION_BODY_CHARS,
    candidate_section_ref,
    eligible_sections,
    new_section_body_chars,
    note_version_from_raw,
)
from app.relations.materials import build_materials_v2
from app.relations.snapshot import CachedEmbedder, EmbedCache, commit_time_of, path_index_at, sync_index
from app.relations.timeline import NoteLineage, NoteVersionRef, build_lineage, read_blob

EARLY = "early"
HOLDOUT = "holdout"
MODES = (EARLY, HOLDOUT)
DATASET_VERSIONS = {EARLY: "teacher-early-v1", HOLDOUT: "teacher-holdout-v1"}
# Existing contract values (CandidatePair.split / source): the training data is
# development data, the holdout set is measured on, and both come from the
# replay clone's history.
SPLITS = {EARLY: "dev", HOLDOUT: "test"}
SOURCE = "replay"
NO_LIMIT = 0  # k_sections: every eligible section

SampleFn = Callable[..., list[SectionV2]]
PairIdFn = Callable[[str, str, str, str, str], str]
WriteFn = Callable[[CandidatePair], None]


class TeacherPairsError(ValueError):
    """Bad input or a broken invariant; the message carries no note text or path."""


def nfc(path: str) -> str:
    return unicodedata.normalize("NFC", path)


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "core.quotepath=false", *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    ).stdout


# ---------------------------------------------------------------------------
# Inputs: the exclusion list and the default snapshot
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Exclusion:
    note_keys: frozenset[str] = frozenset()
    nfc_paths: frozenset[str] = frozenset()

    def __len__(self) -> int:
        return len(self.note_keys)

    def matches(self, note_key: str, path: str) -> bool:
        return note_key in self.note_keys or nfc(path) in self.nfc_paths


def _replay_pairs(path: Path) -> list[CandidatePair]:
    pairs = [pair for pair in read_jsonl(path, CandidatePair) if isinstance(pair, CandidatePair)]
    if not pairs:
        raise TeacherPairsError("排除名单的来源文件里没有章节对")
    return pairs


def load_exclusion(pairs_path: Path) -> Exclusion:
    """Every new note of a replay pairs file (any split): its key and NFC path."""
    pairs = _replay_pairs(pairs_path)
    return Exclusion(
        note_keys=frozenset(pair.new_note.note_key for pair in pairs),
        nfc_paths=frozenset(nfc(pair.new_note.path) for pair in pairs),
    )


def early_snapshot_commit(pairs_path: Path) -> str:
    """The ``snapshot_commit`` of the test pair whose new note entered first."""
    tests = [pair for pair in _replay_pairs(pairs_path) if pair.split == "test"]
    if not tests:
        raise TeacherPairsError("排除名单的来源文件里没有 test 段的章节对，定不了快照")
    first = min(pair.new_note.first_add_time for pair in tests)
    commits = {pair.snapshot_commit for pair in tests if pair.new_note.first_add_time == first}
    if len(commits) != 1 or not next(iter(commits)):
        raise TeacherPairsError(f"test 段最早入库的新笔记对应 {len(commits)} 个快照提交，应恰好 1 个")
    return next(iter(commits))


# ---------------------------------------------------------------------------
# The snapshot: its notes, who is a new note, and its working copy
# ---------------------------------------------------------------------------


def tree_markdown(clone: Path, commit: str) -> tuple[dict[str, str], int]:
    """``({path: blob} of every regular ``.md`` file in ``commit``'s tree, symlinks skipped)``."""
    blobs: dict[str, str] = {}
    symlinks = 0
    for record in _git(clone, "ls-tree", "-r", "-z", "--full-tree", commit).split("\0"):
        if not record:
            continue
        meta, _, path = record.partition("\t")
        mode, kind, blob = meta.split(" ")
        if kind != "blob" or not path.endswith(".md"):
            continue
        if mode == "120000":
            symlinks += 1
            continue
        blobs[path] = blob
    return blobs, symlinks


def _hidden_dir(path: str, exclude_dirs: Sequence[str]) -> str | None:
    parents = PurePosixPath(path).parts[:-1]
    names = {name.strip("/") for name in exclude_dirs if name.strip("/")}
    if names.intersection(parents):
        return "excluded_dir"
    if any(part.startswith(".") for part in parents):
        return "dot_dir"
    return None


def _version_at(lineage: NoteLineage, when: datetime) -> NoteVersionRef:
    """Last version at or before ``when`` (the rule of ``snapshot.path_index_at``)."""
    versions = [version for version in lineage.versions if version.time <= when]
    if not versions:
        raise TeacherPairsError("快照里的笔记在快照时刻之前没有版本")
    return max(versions, key=lambda version: version.time)


@dataclass
class Selection:
    mode: str
    snapshot_commit: str
    snapshot_time: datetime
    lineages: dict[str, NoteLineage]
    path_index: dict[str, str]  # snapshot path -> note_key
    tree: dict[str, str]  # snapshot .md path -> blob (all of them)
    library_paths: list[str]  # what the working copy holds (the tree minus the excluded notes)
    new_notes: list[str]  # note_keys, in (first add time, note_key) order
    counts: dict[str, int] = field(default_factory=dict)


def select(
    clone: Path,
    snapshot_commit: str,
    *,
    mode: str,
    exclude_dirs: Sequence[str],
    exclusion: Exclusion = Exclusion(),
    added_since: datetime | None = None,
) -> Selection:
    """Who is in the library and who takes a turn as the new note (no writes)."""
    if mode not in MODES:
        raise TeacherPairsError(f"未知的取法：{mode}")
    if mode == HOLDOUT and (added_since is None or len(exclusion)):
        raise TeacherPairsError("留出集要给首次加入时间的下限，且不排除任何笔记")
    if mode == EARLY and added_since is not None:
        raise TeacherPairsError("训练集不按首次加入时间筛")
    commit = _git(clone, "rev-parse", "--verify", f"{snapshot_commit}^{{commit}}").strip()
    lineages = build_lineage(clone)
    when = commit_time_of(clone, commit)
    path_index = path_index_at(lineages, when)
    tree, symlinks = tree_markdown(clone, commit)
    unknown = sorted(set(tree) - set(path_index))
    if unknown:
        raise TeacherPairsError(f"快照里有 {len(unknown)} 篇笔记不在主线谱系里")

    counts = Counter({"tree_markdown": len(tree), "tree_symlinks": symlinks, "exclusion_list": len(exclusion)})
    excluded: set[str] = set()
    for path in tree:
        if exclusion.matches(path_index[path], path):
            excluded.add(path)
            counts["excluded_by_path" if nfc(path) in exclusion.nfc_paths else "excluded_by_key_only"] += 1
    counts["excluded_notes"] = len(excluded)
    counts["exclusion_not_in_snapshot"] = len(exclusion.note_keys - {path_index[path] for path in tree})

    new_notes: list[str] = []
    for path in sorted(tree):
        if path in excluded:
            continue
        reason = _hidden_dir(path, exclude_dirs)
        if reason is not None:
            counts[f"out_of_scope_{reason}"] += 1
            continue
        lineage = lineages[path_index[path]]
        if added_since is not None and lineage.first_add_time < added_since:
            counts["out_of_scope_added_before"] += 1
            continue
        new_notes.append(lineage.note_key)
    new_notes.sort(key=lambda key: (lineages[key].first_add_time, key))
    counts["new_note_pool"] = len(new_notes)
    return Selection(
        mode=mode,
        snapshot_commit=commit,
        snapshot_time=when,
        lineages=lineages,
        path_index=path_index,
        tree=tree,
        library_paths=sorted(path for path in tree if path not in excluded),
        new_notes=new_notes,
        counts=dict(counts),
    )


def materialize(clone: Path, selection: Selection, worktree: Path) -> int:
    """Write the library's ``.md`` files, as in the snapshot, into a fresh ``worktree``.

    ``worktree`` is removed first. The excluded notes are never written.
    Returns the number of files written.
    """
    worktree = Path(worktree)
    if worktree.exists():
        shutil.rmtree(worktree)
    worktree.mkdir(parents=True)
    written = 0
    with subprocess.Popen(
        ["git", "-C", str(clone), "cat-file", "--batch"], stdin=subprocess.PIPE, stdout=subprocess.PIPE
    ) as process:
        assert process.stdin is not None and process.stdout is not None
        for path in selection.library_paths:
            blob = selection.tree[path]
            process.stdin.write(f"{blob}\n".encode("ascii"))
            process.stdin.flush()
            header = process.stdout.readline().split()
            if len(header) != 3 or header[1] != b"blob":
                raise TeacherPairsError("git cat-file 读不出快照里的一个笔记")
            data = process.stdout.read(int(header[2]))
            process.stdout.read(1)  # the newline after each object
            target = worktree / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            written += 1
    if process.returncode != 0:
        raise TeacherPairsError("git cat-file 异常退出")
    return written


# ---------------------------------------------------------------------------
# The pairs
# ---------------------------------------------------------------------------

_SYNC_FIELDS = (
    "scanned_notes",
    "created_notes",
    "updated_notes",
    "skipped_unchanged_notes",
    "deleted_notes",
    "clamped_chunk_count",
    "section_fts_backfilled_rows",
)
CHANNELS = ("title", "bm25", "vector", "link")


@dataclass
class BuildResult:
    counts: dict[str, int]
    # How many new sections got 0..k_eval candidates; how many sections each used note gave.
    candidates_per_section: dict[int, int]
    sections_per_note: dict[int, int]
    channel_pairs: dict[str, int]
    sync: dict[str, int]
    embed: dict[str, int]


def note_version(clone: Path, selection: Selection, note_key: str) -> NoteVersion:
    """A snapshot note as a ``NoteVersion``: its text at the snapshot, its first add time."""
    lineage = selection.lineages[note_key]
    version = _version_at(lineage, selection.snapshot_time)
    blob = selection.tree.get(version.path)
    if blob is None or selection.path_index.get(version.path) != note_key:
        raise TeacherPairsError("笔记在快照树里的路径和谱系对不上")
    return note_version_from_raw(
        note_key=note_key,
        path=version.path,
        commit=version.commit,
        first_add_time=lineage.first_add_time,
        raw_text=read_blob(clone, blob),
    )


def sample_count(n_eligible: int, k_sections: int) -> int:
    return n_eligible if k_sections == NO_LIMIT else min(k_sections, n_eligible)


def build_teacher_pairs(
    selection: Selection,
    *,
    clone: Path,
    worktree: Path,
    db: Path,
    embedder: CachedEmbedder,
    embed_cache: EmbedCache,
    embed_model: str,
    exclude_dirs: Sequence[str],
    k_sections: int,
    seed: int,
    sample_sections: SampleFn,
    make_pair_id: PairIdFn,
    write: WriteFn,
    limit_notes: int | None = None,
    k_recall: int = DEFAULT_K_RECALL,
    k_eval: int = DEFAULT_K_EVAL_V2,
) -> BuildResult:
    """Index the snapshot once, then pairs for every chosen new note, handed to ``write`` in order.

    Order: new notes by (first add time, note_key) -> new sections in document
    order -> candidates by fused rank.
    """
    if k_sections < 0 or k_eval < 1 or k_recall < k_eval or (limit_notes is not None and limit_notes < 1):
        raise TeacherPairsError("k_sections 不能为负，k_eval ≥ 1，k_recall ≥ k_eval，limit_notes ≥ 1")
    dataset_version = DATASET_VERSIONS[selection.mode]
    split = SPLITS[selection.mode]
    counts = Counter(written_files=materialize(clone, selection, worktree))

    hits0, misses0 = embedder.cache_hit_count, embedder.cache_miss_count
    stats = sync_index(db, worktree, exclude_dirs=exclude_dirs, embedder=embedder)
    sync_hits, sync_misses = embedder.cache_hit_count - hits0, embedder.cache_miss_count - misses0
    # sync_index skips exclude_dirs folders only (dot folders stay in the library, as in the v2 replay).
    indexed = sum(1 for path in selection.library_paths if _hidden_dir(path, exclude_dirs) != "excluded_dir")
    if stats.scanned_notes != indexed:
        raise TeacherPairsError("同步扫描到的笔记数和工作副本里该进索引的不一致")
    counts["empty_shell_sections"] = count_empty_shell_sections(db, min_candidate_body_chars=MIN_CANDIDATE_BODY_CHARS)
    vector_index = build_section_vector_index(db, cache=embed_cache, model=embed_model)

    chosen = selection.new_notes[:limit_notes] if limit_notes is not None else list(selection.new_notes)
    counts["new_notes"] = len(chosen)
    candidates_per_section: Counter[int] = Counter()
    sections_per_note: Counter[int] = Counter()
    channel_pairs = {channel: 0 for channel in CHANNELS}
    candidate_notes: dict[str, NoteVersion] = {}

    def candidate_note(note_key: str) -> NoteVersion:
        if note_key not in candidate_notes:
            candidate_notes[note_key] = note_version(clone, selection, note_key)
        return candidate_notes[note_key]

    for note_key in chosen:
        new_note = note_version(clone, selection, note_key)
        sections = parse_new_note_stable(new_note).sections_v2
        n_eligible = len(eligible_sections(sections))
        picked = sample_sections(sections, note_key=note_key, seed=seed, k=sample_count(n_eligible, k_sections))
        counts["eligible_sections"] += n_eligible
        counts["notes_with_eligible"] += n_eligible > 0
        sections_per_note[len(picked)] += 1
        for section in picked:
            new_section = section_ref_from_v2(section)
            hits = recall_sections(
                db,
                new_section,
                new_note,
                lineage_index=selection.path_index,
                k=k_recall,
                max_per_note=MAX_CANDIDATES_PER_OLD_NOTE,
                embed_cache=embed_cache,
                embed_model=embed_model,
                embedder=embedder,
                min_candidate_body_chars=MIN_CANDIDATE_BODY_CHARS,
                vector_index=vector_index,
            )[:k_eval]
            counts["new_sections"] += 1
            candidates_per_section[len(hits)] += 1
            for hit in hits:
                if hit.note_key == note_key:
                    raise TeacherPairsError("新笔记自己的章节成了它的候选")
                candidate = candidate_note(hit.note_key)
                candidate_section, section_path = candidate_section_ref(db, hit.section_id)
                if section_path != candidate.path:
                    raise TeacherPairsError(f"召回的章节 {hit.section_id} 不属于候选 {hit.note_key} 在快照里的版本")
                write(
                    CandidatePair(
                        pair_id=make_pair_id(
                            note_key,
                            new_section.section_id,
                            candidate.note_key,
                            candidate_section.section_id,
                            selection.snapshot_commit,
                        ),
                        dataset_version=dataset_version,
                        source=SOURCE,
                        split=split,
                        snapshot_commit=selection.snapshot_commit,
                        new_note=new_note,
                        candidate=candidate,
                        new_section=new_section,
                        candidate_section=candidate_section,
                        recall=hit.recall,
                        materials=build_materials_v2(new_note, new_section, candidate, candidate_section),
                    )
                )
                counts["pairs"] += 1
                for channel in {item.channel for item in hit.recall.channels}:
                    channel_pairs[channel] = channel_pairs.get(channel, 0) + 1

    total_hits, total_misses = embedder.cache_hit_count - hits0, embedder.cache_miss_count - misses0
    return BuildResult(
        counts=dict(counts),
        candidates_per_section=dict(candidates_per_section),
        sections_per_note=dict(sections_per_note),
        channel_pairs=channel_pairs,
        sync={name: int(getattr(stats, name)) for name in _SYNC_FIELDS},
        embed={
            "sync_cache_hits": sync_hits,
            "sync_cache_misses": sync_misses,
            "section_cache_hits": total_hits - sync_hits,
            "section_cache_misses": total_misses - sync_misses,
        },
    )


def scale(
    clone: Path, selection: Selection, *, ks: Sequence[int], limit_notes: int | None = None
) -> dict[str, int]:
    """New sections per ``k_sections`` value, parse only (no index, no vectors)."""
    chosen = selection.new_notes[:limit_notes] if limit_notes is not None else selection.new_notes
    eligible_counts = [
        len(eligible_sections(parse_new_note_stable(note_version(clone, selection, key)).sections_v2)) for key in chosen
    ]
    result = {"new_notes": len(chosen), "notes_with_eligible": sum(1 for n in eligible_counts if n > 0)}
    for k in ks:
        result[f"k={k if k != NO_LIMIT else 'all'}"] = sum(sample_count(n, k) for n in eligible_counts)
    return result


# ---------------------------------------------------------------------------
# --check
# ---------------------------------------------------------------------------

CHECK_RULES = {
    "fields": "每对都有两个章节，dataset_version / split / source / snapshot_commit 和 selection.json 一致",
    "self": "候选不是新笔记自己",
    "excluded": "排除名单里的笔记不在任何一侧",
    "id": "pair_id 不重复、能由字段重算",
    "k_eval": "每个新章节的候选数不超过 k_eval",
    "k_sections": "每篇新笔记的新章节数不超过 K",
    "new_body": f"新章节正文 ≥{MIN_NEW_SECTION_BODY_CHARS} 字",
    "cand_shell": f"候选章节不是空壳（正文 ≥{MIN_CANDIDATE_BODY_CHARS} 字）",
}


def check_pairs(
    pairs: Sequence[CandidatePair],
    *,
    selection: Mapping[str, object],
    exclusion: Exclusion,
    make_pair_id: PairIdFn,
) -> dict[str, list[str]]:
    """Broken invariant -> the pair ids that break it (empty dict: all hold)."""
    problems: dict[str, list[str]] = {}

    def flag(rule: str, pair_id: str) -> None:
        problems.setdefault(rule, []).append(pair_id or "（空 pair_id）")

    ids = Counter(pair.pair_id for pair in pairs)
    by_section: dict[tuple[str, str], int] = Counter()
    sections_by_note: dict[str, set[str]] = {}
    for pair in pairs:
        if (
            pair.new_section is None
            or pair.candidate_section is None
            or pair.dataset_version != selection["dataset_version"]
            or pair.split != selection["split"]
            or pair.source != SOURCE
            or pair.snapshot_commit != selection["snapshot_commit"]
        ):
            flag("fields", pair.pair_id)
            continue
        if pair.candidate.note_key == pair.new_note.note_key or pair.candidate.path == pair.new_note.path:
            flag("self", pair.pair_id)
        if exclusion.matches(pair.new_note.note_key, pair.new_note.path) or exclusion.matches(
            pair.candidate.note_key, pair.candidate.path
        ):
            flag("excluded", pair.pair_id)
        expected = make_pair_id(
            pair.new_note.note_key,
            pair.new_section.section_id,
            pair.candidate.note_key,
            pair.candidate_section.section_id,
            pair.snapshot_commit,
        )
        if ids[pair.pair_id] > 1 or pair.pair_id != expected:
            flag("id", pair.pair_id)
        if new_section_body_chars(pair.new_section.text) < MIN_NEW_SECTION_BODY_CHARS:
            flag("new_body", pair.pair_id)
        if section_body_char_count(pair.candidate_section.text) < MIN_CANDIDATE_BODY_CHARS:
            flag("cand_shell", pair.pair_id)
        by_section[(pair.new_note.note_key, pair.new_section.section_id)] += 1
        sections_by_note.setdefault(pair.new_note.note_key, set()).add(pair.new_section.section_id)
    k_eval = int(selection["k_eval"])  # type: ignore[arg-type]
    k_sections = int(selection["k_sections"])  # type: ignore[arg-type]
    over_eval = {key for key, n in by_section.items() if n > k_eval}
    over_k = {key for key, sections in sections_by_note.items() if k_sections != NO_LIMIT and len(sections) > k_sections}
    for pair in pairs:
        if pair.new_section is None:
            continue
        if (pair.new_note.note_key, pair.new_section.section_id) in over_eval:
            flag("k_eval", pair.pair_id)
        if pair.new_note.note_key in over_k:
            flag("k_sections", pair.pair_id)
    return problems


__all__ = [
    "CHECK_RULES",
    "DATASET_VERSIONS",
    "EARLY",
    "HOLDOUT",
    "MODES",
    "NO_LIMIT",
    "SOURCE",
    "SPLITS",
    "BuildResult",
    "Exclusion",
    "Selection",
    "TeacherPairsError",
    "build_teacher_pairs",
    "check_pairs",
    "early_snapshot_commit",
    "load_exclusion",
    "materialize",
    "nfc",
    "note_version",
    "sample_count",
    "scale",
    "select",
    "tree_markdown",
]
