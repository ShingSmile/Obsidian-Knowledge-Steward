"""T20c: the planted vault's exam cases as section pairs (``planted-v1``).

Input: the output directory of ``eval/relations/build_planted_vault.py`` --
``vault/`` (a git repository holding the history) and ``cases.json`` (the
exam cases, format in :mod:`app.relations.planted`). The command line is
``eval/relations/build_planted_pairs.py``; it passes in ``make_pair_id_v2``
from ``eval/relations/build_pairs.py`` so the pair id formula has one copy.

Per exam case, in ``cases.json`` order: the new note (path, full text and
arrival time from the case) becomes a ``NoteVersion`` through the same
``note_version_from_raw`` the replay uses; its one eligible section is
recalled against a section index of the vault at ``HEAD``
(``snapshot.sync_index`` once, then ``candidates.recall_sections`` with the
same arguments as ``build_pairs_v2``); the top ``k_eval`` hits become
``planted-v1`` pairs, and the pair whose candidate is the case's
``old.path`` gets the case's one program label. A case whose designated old
note is not in the top ``k_eval`` is dropped whole and counted.

Isolation: everything the build writes goes under the vault directory.
:func:`isolated_replay_root` points ``KS_REPLAY_DIR`` at that directory for
the duration, so ``paths.shared_dir()`` -- which
``candidates.parse_new_note_stable`` writes its scratch copy of a new note
under -- is ``<vault dir>/shared``, and Python's temp directory is
``<vault dir>/shared/tmp``; the CLI keeps the snapshot db and the vector
cache in ``shared/`` too. The real replay root (``data/private/replay``, or
whatever ``KS_REPLAY_DIR`` named before) is never opened, and a vault
directory inside it is refused.

No model calls except embeddings through the caller's ``CachedEmbedder``.
Errors in the input raise :class:`PlantedPairsError`.
"""
from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from datetime import datetime
import json
import os
from pathlib import Path
import subprocess
import tempfile
from typing import Any, Literal

from app.relations import paths as relation_paths
from app.relations.candidates import parse_new_note_stable, recall_sections, section_ref_from_v2
from app.relations.contracts import CandidatePair, LabelRecord, NoteVersion, Relation
from app.relations.live_inputs import (
    DEFAULT_K_EVAL_V2,
    DEFAULT_K_RECALL,
    MAX_CANDIDATES_PER_OLD_NOTE,
    MIN_CANDIDATE_BODY_CHARS,
    candidate_section_ref,
    eligible_sections,
    note_version_from_raw,
)
from app.relations.materials import build_materials_v2
from app.relations.planted import CATEGORIES
from app.relations.snapshot import CachedEmbedder, EmbedCache, commit_time_of, path_index_at, sync_index
from app.relations.timeline import NoteLineage, NoteVersionRef, build_lineage, read_blob

DATASET_VERSION = "planted-v1"
GUIDELINE_VERSION = "planted-v1"
SOURCE = "planted"
CASES_FILENAME = "cases.json"
VAULT_DIRNAME = "vault"
# Under the vault directory; equals ``paths.shared_dir()`` inside isolated_replay_root().
SHARED_DIRNAME = "shared"
# Under SHARED_DIRNAME: Python's tempfile directory inside isolated_replay_root().
TMP_DIRNAME = "tmp"
REPLAY_ROOT_ENV = "KS_REPLAY_DIR"
# The planted vault holds only the world's folders, so nothing is excluded.
# (The real replay's list lives in data/private/replay/replay_config.json,
# which this build must not read.)
EXCLUDE_DIRS: tuple[str, ...] = ()

Split = Literal["dev", "test"]
PairIdFn = Callable[[str, str, str, str, str], str]

# Canonical category order (the generator's table), for stats and stdout.
CATEGORY_ORDER: tuple[str, ...] = tuple(category for category, _accepted in CATEGORIES.values())

COUNT_KEYS: tuple[str, ...] = ("cases", "new_sections", "dropped_not_in_top_k", "pairs", "labeled_pairs")

_SYNC_SUM_FIELDS = (
    "scanned_notes",
    "created_notes",
    "updated_notes",
    "skipped_unchanged_notes",
    "deleted_notes",
    "clamped_chunk_count",
    "section_fts_backfilled_rows",
)


class PlantedPairsError(ValueError):
    """The input (vault directory, ``cases.json`` or the vault itself) is not usable."""


# ---------------------------------------------------------------------------
# cases.json
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PlantedCase:
    case_id: str
    slot: str
    unit: int
    new_path: str
    new_title: str
    new_text: str
    arrived_at: datetime
    old_path: str
    old_heading: str
    accepted: tuple[Relation, ...]
    category: str


@dataclass(frozen=True)
class PlantedCases:
    vault_id: str
    head_commit: str
    head_time: datetime
    cases: tuple[PlantedCase, ...]


def _need(mapping: Any, key: str, kind: type, where: str) -> Any:
    if not isinstance(mapping, dict) or key not in mapping:
        raise PlantedPairsError(f"{CASES_FILENAME}: {where} 缺少 {key}")
    value = mapping[key]
    if not isinstance(value, kind) or isinstance(value, bool) or (isinstance(value, str) and not value):
        raise PlantedPairsError(f"{CASES_FILENAME}: {where} 的 {key} 不是非空的 {kind.__name__}")
    return value


def _datetime(value: str, where: str) -> datetime:
    try:
        moment = datetime.fromisoformat(value)
    except ValueError as error:
        raise PlantedPairsError(f"{CASES_FILENAME}: {where} 不是 ISO 时间") from error
    if moment.tzinfo is None:
        raise PlantedPairsError(f"{CASES_FILENAME}: {where} 没有时区")
    return moment


def parse_cases(data: Any) -> PlantedCases:
    """Validate the parsed ``cases.json`` and return it typed."""
    vault_id = _need(data, "vault_id", str, "顶层")
    head_commit = _need(data, "head_commit", str, "顶层")
    head_time = _datetime(_need(data, "head_time", str, "顶层"), "head_time")
    raw_cases = _need(data, "cases", list, "顶层")
    cases: list[PlantedCase] = []
    for index, raw in enumerate(raw_cases, start=1):
        where = f"第 {index} 道考题"
        case_id = _need(raw, "case_id", str, where)
        where = f"考题 {case_id}"
        new = _need(raw, "new", dict, where)
        old = _need(raw, "old", dict, where)
        accepted_raw = _need(raw, "accepted", list, where)
        try:
            accepted = tuple(Relation(item) for item in accepted_raw)
        except ValueError as error:
            raise PlantedPairsError(f"{CASES_FILENAME}: {where} 的 accepted 里有不认识的关系") from error
        if not accepted:
            raise PlantedPairsError(f"{CASES_FILENAME}: {where} 的 accepted 是空的")
        cases.append(
            PlantedCase(
                case_id=case_id,
                slot=_need(raw, "slot", str, where),
                unit=_need(raw, "unit", int, where),
                new_path=_need(new, "path", str, f"{where} 的 new"),
                new_title=_need(new, "title", str, f"{where} 的 new"),
                new_text=_need(new, "text", str, f"{where} 的 new"),
                arrived_at=_datetime(_need(new, "arrived_at", str, f"{where} 的 new"), f"{where} 的 arrived_at"),
                old_path=_need(old, "path", str, f"{where} 的 old"),
                old_heading=_need(old, "heading", str, f"{where} 的 old"),
                accepted=accepted,
                category=_need(raw, "category", str, where),
            )
        )
    duplicates = sorted(case_id for case_id, count in Counter(case.case_id for case in cases).items() if count > 1)
    if duplicates:
        raise PlantedPairsError(f"{CASES_FILENAME}: case_id 重复：{', '.join(duplicates)}")
    return PlantedCases(vault_id=vault_id, head_commit=head_commit, head_time=head_time, cases=tuple(cases))


def load_cases(path: Path | str) -> PlantedCases:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise PlantedPairsError(f"读不了 {CASES_FILENAME}（{error.__class__.__name__}）") from error
    return parse_cases(data)


def planted_note_key(vault_id: str, case_id: str) -> str:
    """The made-up new note's key: ``planted:<vault id>:<case id>`` (recomputable)."""
    return f"planted:{vault_id}:{case_id}"


def program_label(accepted: Sequence[Relation]) -> Relation:
    """The label of a case: the first of ``accepted``, except ``none`` when
    ``accepted`` is ``[link, none]``."""
    if set(accepted) == {Relation.LINK, Relation.NONE}:
        return Relation.NONE
    return accepted[0]


def category_order(categories: Sequence[str]) -> list[str]:
    """The generator's categories in its own order, then any other ones sorted."""
    extra = sorted(set(categories) - set(CATEGORY_ORDER))
    return [*CATEGORY_ORDER, *extra]


# ---------------------------------------------------------------------------
# Isolation from the real replay root
# ---------------------------------------------------------------------------


def replay_roots() -> list[Path]:
    """The replay roots a planted build must stay out of: the one in effect
    now (``KS_REPLAY_DIR`` or the default) and the default one."""
    roots = [relation_paths.shared_dir().parent, relation_paths.PROJECT_ROOT / "data" / "private" / "replay"]
    resolved: list[Path] = []
    for root in roots:
        candidate = Path(root).resolve()
        if candidate not in resolved:
            resolved.append(candidate)
    return resolved


def refuse_replay_root(vault_dir: Path | str) -> Path:
    """``vault_dir`` resolved; raises when it lies inside a replay root."""
    resolved = Path(vault_dir).resolve()
    for root in replay_roots():
        if resolved == root or resolved.is_relative_to(root):
            raise PlantedPairsError(f"--vault-dir 在回放目录 {root} 里面；小库只能建在它自己的目录里")
    return resolved


@contextmanager
def isolated_replay_root(vault_dir: Path | str) -> Iterator[Path]:
    """Point ``KS_REPLAY_DIR`` at ``vault_dir`` (resolved) while the block
    runs, so ``paths.shared_dir()`` is ``<vault dir>/shared``; yields that
    directory.

    Python's ``tempfile`` directory is moved to ``<vault dir>/shared/tmp`` too,
    so the throwaway parse files of ``note_version_from_raw`` and the materials
    builder (they only read a title or headings from them) are written there
    rather than in the system temp directory. Both are restored afterwards.
    """
    root = refuse_replay_root(vault_dir)
    previous_env = os.environ.get(REPLAY_ROOT_ENV)
    previous_tempdir = tempfile.tempdir
    os.environ[REPLAY_ROOT_ENV] = str(root)
    scratch = root / SHARED_DIRNAME / TMP_DIRNAME
    try:
        shared = relation_paths.shared_dir()
        if shared != root / SHARED_DIRNAME:
            raise PlantedPairsError(f"shared_dir() 没有落在 {root / SHARED_DIRNAME}")
        scratch.mkdir(parents=True, exist_ok=True)
        tempfile.tempdir = str(scratch)
        yield shared
    finally:
        tempfile.tempdir = previous_tempdir
        if previous_env is None:
            os.environ.pop(REPLAY_ROOT_ENV, None)
        else:
            os.environ[REPLAY_ROOT_ENV] = previous_env
        with suppress(OSError):
            scratch.rmdir()  # only when empty


# ---------------------------------------------------------------------------
# The vault at HEAD
# ---------------------------------------------------------------------------


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "core.quotepath=false", *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    ).stdout


def vault_head(vault: Path) -> str:
    try:
        return _git(vault, "rev-parse", "HEAD").strip()
    except (OSError, subprocess.CalledProcessError) as error:
        raise PlantedPairsError(f"{VAULT_DIRNAME}/ 不是能读出 HEAD 的 git 仓库") from error


def head_note_paths(vault: Path, commit: str) -> set[str]:
    """Every ``.md`` path in ``commit``'s tree."""
    names = _git(vault, "ls-tree", "-r", "-z", "--name-only", commit).split("\0")
    return {name for name in names if name.endswith(".md")}


def check_vault_at_head(vault: Path, head_commit: str) -> None:
    """Raise unless ``vault``'s HEAD is ``head_commit`` and its work tree is clean
    (the index is built from the work tree, so it must equal HEAD)."""
    head = vault_head(vault)
    if head != head_commit:
        raise PlantedPairsError(
            f"{VAULT_DIRNAME}/ 的 HEAD（{head[:12]}）和 {CASES_FILENAME} 的 head_commit（{head_commit[:12]}）不一致"
        )
    if _git(vault, "status", "--porcelain", "--untracked-files=all").strip():
        raise PlantedPairsError(f"{VAULT_DIRNAME}/ 的工作区有没提交的改动或没跟踪的文件，和 HEAD 不一致")


def _version_at(lineage: NoteLineage, when: datetime) -> NoteVersionRef:
    """The lineage's last version at or before ``when`` (same rule as
    ``snapshot.path_index_at`` and ``build_pairs._version_as_of``)."""
    versions = [version for version in lineage.versions if version.time <= when]
    if not versions:
        raise PlantedPairsError("候选笔记在 HEAD 之前没有版本")
    return max(versions, key=lambda version: version.time)


# ---------------------------------------------------------------------------
# Pairs and program labels
# ---------------------------------------------------------------------------


@dataclass
class PlantedBuild:
    pairs: list[CandidatePair]
    labels: list[LabelRecord]
    counts: dict[str, int]
    # category -> {"cases", "kept", "dropped"}, in category_order().
    by_category: dict[str, dict[str, int]]
    head_paths: set[str] = field(default_factory=set)
    sync_totals: dict[str, int] = field(default_factory=dict)
    embed_counts: dict[str, int] = field(default_factory=dict)

    def dropped_by_category(self) -> dict[str, int]:
        return {category: row["dropped"] for category, row in self.by_category.items()}


def _program_label(pair: CandidatePair, case: PlantedCase, *, head_time: datetime, tool_version: str) -> LabelRecord:
    """``labeled_at`` is the vault's HEAD time, so a rebuild writes the very same record."""
    return LabelRecord(
        pair_id=pair.pair_id,
        annotator="program",
        label=program_label(case.accepted),
        sure=True,
        guideline_version=GUIDELINE_VERSION,
        tool_version=tool_version,
        labeled_at=head_time,
        accepted=list(case.accepted),
        category=case.category,
    )


def build_planted_pairs(
    cases: PlantedCases,
    *,
    vault: Path,
    db: Path,
    embedder: CachedEmbedder,
    embed_cache: EmbedCache,
    embed_model: str,
    split: Split,
    make_pair_id: PairIdFn,
    tool_version: str,
    k_recall: int = DEFAULT_K_RECALL,
    k_eval: int = DEFAULT_K_EVAL_V2,
    max_per_note: int = MAX_CANDIDATES_PER_OLD_NOTE,
    min_candidate_body_chars: int = MIN_CANDIDATE_BODY_CHARS,
) -> PlantedBuild:
    """Index the vault at HEAD once, then one new section, its top ``k_eval``
    pairs and one program label per kept case.

    Run inside :func:`isolated_replay_root` (``parse_new_note_stable`` writes
    under ``shared_dir()``). Output order: case order of ``cases.json`` ->
    fused rank; labels follow their cases.
    """
    vault = Path(vault)
    check_vault_at_head(vault, cases.head_commit)
    head = cases.head_commit
    head_paths = head_note_paths(vault, head)
    for case in cases.cases:
        if case.new_path in head_paths:
            raise PlantedPairsError(f"{case.case_id}: 新笔记的路径已经在库的 HEAD 里")

    lineages = build_lineage(vault)
    head_time_utc = commit_time_of(vault, head)
    lineage_index = path_index_at(lineages, head_time_utc)

    start_hits, start_misses = embedder.cache_hit_count, embedder.cache_miss_count
    sync = sync_index(db, vault, exclude_dirs=EXCLUDE_DIRS, embedder=embedder)
    sync_hits = embedder.cache_hit_count - start_hits
    sync_misses = embedder.cache_miss_count - start_misses

    candidate_notes: dict[str, NoteVersion] = {}

    def candidate_note(note_key: str) -> NoteVersion:
        note = candidate_notes.get(note_key)
        if note is None:
            lineage = lineages[note_key]
            version = _version_at(lineage, head_time_utc)
            note = note_version_from_raw(
                note_key=note_key,
                path=version.path,
                commit=version.commit,
                first_add_time=lineage.first_add_time,
                raw_text=read_blob(vault, version.blob),
            )
            candidate_notes[note_key] = note
        return note

    counts = {key: 0 for key in COUNT_KEYS}
    counts["cases"] = len(cases.cases)
    case_categories = Counter(case.category for case in cases.cases)
    by_category = {
        category: {"cases": case_categories.get(category, 0), "kept": 0, "dropped": 0}
        for category in category_order(list(case_categories))
    }
    pairs: list[CandidatePair] = []
    labels: list[LabelRecord] = []

    for case in cases.cases:
        new_note = note_version_from_raw(
            note_key=planted_note_key(cases.vault_id, case.case_id),
            path=case.new_path,
            commit="",  # the new note is in no commit (same as a live pair's notes)
            first_add_time=case.arrived_at,
            raw_text=case.new_text,
        )
        if new_note.title != case.new_title:
            raise PlantedPairsError(f"{case.case_id}: 新笔记解析出的标题和 {CASES_FILENAME} 的 title 不一致")
        eligible = eligible_sections(parse_new_note_stable(new_note).sections_v2)
        if len(eligible) != 1:
            raise PlantedPairsError(f"{case.case_id}: 新笔记的合格章节有 {len(eligible)} 个，要恰好 1 个")
        new_section = section_ref_from_v2(eligible[0])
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

        case_pairs: list[CandidatePair] = []
        designated: list[CandidatePair] = []
        for hit in hits:
            candidate = candidate_note(hit.note_key)
            candidate_section, section_note_path = candidate_section_ref(db, hit.section_id)
            if section_note_path != candidate.path:
                raise PlantedPairsError(f"召回的章节 {hit.section_id} 不属于候选 {hit.note_key} 在 HEAD 的版本")
            pair = CandidatePair(
                pair_id=make_pair_id(
                    new_note.note_key, new_section.section_id, candidate.note_key, candidate_section.section_id, head
                ),
                dataset_version=DATASET_VERSION,
                source=SOURCE,
                split=split,
                snapshot_commit=head,
                new_note=new_note,
                candidate=candidate,
                new_section=new_section,
                candidate_section=candidate_section,
                recall=hit.recall,
                materials=build_materials_v2(new_note, new_section, candidate, candidate_section),
            )
            case_pairs.append(pair)
            if candidate.path == case.old_path:
                designated.append(pair)

        if not designated:
            counts["dropped_not_in_top_k"] += 1
            by_category[case.category]["dropped"] += 1
            continue
        if len(designated) > 1:
            raise PlantedPairsError(f"{case.case_id}: 前 {k_eval} 里有 {len(designated)} 个章节来自指定的旧笔记，要恰好 1 个")
        chosen = designated[0]
        assert chosen.candidate_section is not None
        if chosen.candidate_section.heading_path.split(" > ")[-1] != case.old_heading:
            raise PlantedPairsError(f"{case.case_id}: 指定旧笔记的章节标题和 {CASES_FILENAME} 的 old.heading 不一致")
        pairs.extend(case_pairs)
        labels.append(_program_label(chosen, case, head_time=cases.head_time, tool_version=tool_version))
        counts["new_sections"] += 1
        by_category[case.category]["kept"] += 1

    counts["pairs"] = len(pairs)
    counts["labeled_pairs"] = len(labels)
    total_hits = embedder.cache_hit_count - start_hits
    total_misses = embedder.cache_miss_count - start_misses
    return PlantedBuild(
        pairs=pairs,
        labels=labels,
        counts=counts,
        by_category=by_category,
        head_paths=head_paths,
        sync_totals={name: int(getattr(sync, name)) for name in _SYNC_SUM_FIELDS},
        embed_counts={
            "sync_cache_hits": sync_hits,
            "sync_cache_misses": sync_misses,
            "section_cache_hits": total_hits - sync_hits,
            "section_cache_misses": total_misses - sync_misses,
        },
    )


# ---------------------------------------------------------------------------
# Self-check (task card §3)
# ---------------------------------------------------------------------------

CHECK_RULES: tuple[str, ...] = (
    f"每对都有两个章节，dataset_version 全是 {DATASET_VERSION}、source 是 {SOURCE}，pair_id 不重复、能由字段重算",
    "每个新章节恰好有一对带标签；带标签的那一对，候选笔记的路径等于考题的 old.path",
    f"标签的 accepted、category 和 {CASES_FILENAME} 一致（label 按约定取，annotator=program、sure、"
    f"guideline_version={GUIDELINE_VERSION}、labeled_at=head_time）；每种 category 的考题数加上丢掉的数等于 "
    f"{CASES_FILENAME} 里的数",
    "候选里没有新笔记自己；候选笔记都在库的 HEAD 里（snapshot_commit 是 HEAD）",
    "split 全是命令行给的那个值",
)


def check_planted_set(
    pairs: Sequence[CandidatePair],
    labels: Sequence[LabelRecord],
    cases: PlantedCases,
    *,
    split: str,
    head_paths: set[str],
    dropped_by_category: Mapping[str, int],
    make_pair_id: PairIdFn,
) -> list[int]:
    """Violation count per rule of :data:`CHECK_RULES` (same order).

    Units: rules 1, 4 and 5 count pairs; rule 2 counts new sections without
    exactly one label, plus orphan or repeated labels and labeled pairs whose
    candidate is not the case's old note; rule 3 counts labels whose content
    does not match their case, plus categories whose kept + dropped count is
    not the ``cases.json`` count.
    """
    violations = [0] * len(CHECK_RULES)
    case_by_key = {planted_note_key(cases.vault_id, case.case_id): case for case in cases.cases}
    id_counts = Counter(pair.pair_id for pair in pairs)
    pair_by_id: dict[str, CandidatePair] = {}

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
        if (
            pair.candidate.note_key == pair.new_note.note_key
            or pair.candidate.path == pair.new_note.path
            or pair.candidate.path not in head_paths
            or pair.snapshot_commit != cases.head_commit
        ):
            violations[3] += 1
        if pair.split != split:
            violations[4] += 1

    labels_by_pair: dict[str, list[LabelRecord]] = {}
    for label in labels:
        labels_by_pair.setdefault(label.pair_id, []).append(label)
    labeled: list[tuple[CandidatePair, LabelRecord]] = []
    for pair_id, group in labels_by_pair.items():
        pair = pair_by_id.get(pair_id)
        if pair is None or len(group) > 1:
            violations[1] += len(group)
            continue
        labeled.append((pair, group[0]))

    def section_key(pair: CandidatePair) -> tuple[str, str]:
        return (pair.new_note.note_key, pair.new_section.section_id if pair.new_section is not None else "")

    labeled_per_section = Counter(section_key(pair) for pair, _label in labeled)
    sections = {section_key(pair) for pair in pairs}
    violations[1] += sum(1 for key in sections if labeled_per_section.get(key, 0) != 1)

    kept_by_category: Counter[str] = Counter()
    for pair, label in labeled:
        case = case_by_key.get(pair.new_note.note_key)
        if case is None or pair.candidate.path != case.old_path:
            violations[1] += 1
        kept_by_category[label.category or ""] += 1
        if case is None:
            continue
        if not (
            label.annotator == "program"
            and label.label == program_label(case.accepted)
            and label.accepted == list(case.accepted)
            and label.category == case.category
            and label.sure
            and label.guideline_version == GUIDELINE_VERSION
            and label.labeled_at == cases.head_time
        ):
            violations[2] += 1

    case_counts = Counter(case.category for case in cases.cases)
    for category in set(case_counts) | set(kept_by_category) | {c for c, n in dropped_by_category.items() if n}:
        if kept_by_category.get(category, 0) + dropped_by_category.get(category, 0) != case_counts.get(category, 0):
            violations[2] += 1

    return violations


__all__ = [
    "CASES_FILENAME",
    "CATEGORY_ORDER",
    "CHECK_RULES",
    "COUNT_KEYS",
    "DATASET_VERSION",
    "EXCLUDE_DIRS",
    "GUIDELINE_VERSION",
    "SHARED_DIRNAME",
    "SOURCE",
    "VAULT_DIRNAME",
    "PlantedBuild",
    "PlantedCase",
    "PlantedCases",
    "PlantedPairsError",
    "build_planted_pairs",
    "category_order",
    "check_planted_set",
    "check_vault_at_head",
    "head_note_paths",
    "isolated_replay_root",
    "load_cases",
    "parse_cases",
    "planted_note_key",
    "program_label",
    "refuse_replay_root",
    "replay_roots",
    "vault_head",
]
