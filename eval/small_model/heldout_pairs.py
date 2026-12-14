"""M4c: the held-out pairs -- the later notes of the 12-11 live run, rebuilt and tied to that run's calls.

    backend/.venv/bin/python eval/small_model/heldout_pairs.py [--out data/private/m4/heldout]
        [--run-dir data/private/latency/after] [--notes data/private/latency/notes-110.txt]
        [--vault data/private/latency/vault] [--clone data/private/replay/shared/vault-clone]
        [--replay-pairs data/private/replay/v2/pairs.jsonl]

Which notes: those of the run's list whose first add time is not earlier than
the test split's start (the earliest ``first_add_time`` of a ``test`` new note
in ``--replay-pairs``). First add times come from the replay timeline
(``timeline.build_lineage`` on ``--clone``, each listed path resolved at the
run's vault commit), the same rule the replay and M4a use. Each chosen note is
also checked to be newer than M4a's training snapshot
(``teacher_pairs.early_snapshot_commit``), so none can be in the training data.

How the pairs are rebuilt: the run left no pairs file (its requests number the
candidates), so its recall is replayed the way
``app.writeback.analyze._Run._recall`` did it, against the run's own index
(``live/index.sqlite3``) and vector cache (``live/embed_cache.sqlite3``), both
copied into a temporary directory under ``data/private/m4/`` first (the run
directory is only read, except for the parse file below). The new note is
parsed with ``KS_REPLAY_DIR`` pointed at the run's live directory, as the run
did, so new section ids are the run's (the parse file is written under
``live/shared/newnote-parse/`` and removed right after, as in the run). First
add times come from the run's judge cache (``first_seen``, read only). No
vector is computed (a vector missing from the cache stops the build) and no
model is called. Pair ids are the run's (``_live_pair_id`` with the job id);
the pairs are written exactly as the run built them (``live-v2``).

Matching, per rebuilt new section with at least one candidate (a section that
fails is dropped and counted under its first failed check):

- ``no_trace``: the job's traces hold a first-pass call (``system`` Bplus) for
  that ``new_section_id``;
- ``not_one_call``: those traces are the attempts 1..k of one call, every
  attempt the same request, every call id a Bplus chat row of the job's ledger
  (so the section ties to exactly one first-pass call);
- ``text``: the request names as many candidates as were rebuilt, holds the new
  section's shown text before the candidate list and each candidate's shown
  text inside its own numbered block, in order;
- ``parse``: the last attempt's reply was parsed (the first-pass conclusions).

Also counted: first-pass traces of a chosen job that no rebuilt section
matches, checking trajectories whose pair id is not a rebuilt pair, and how
many requests are byte-for-byte the rebuilt request (for information).

Writes into ``--out`` (refused if it already holds ``pairs.jsonl``):
``pairs.jsonl`` (``CandidatePair`` JSONL, real note text), ``pairs.sha256``,
``calls.json`` (no note text: per chosen note its job id, a hash of its key
and its chat ledger rows without the note path; per kept section its pair ids,
first-pass and checking call ids, and the first-pass relation of each pair)
and ``selection.json`` (parameters, counts, input hashes, code version).
``eval/small_model/report.py`` reads ``pairs.jsonl`` and ``calls.json``.

Stdout carries counts, dates and hashes only. Exit 0 on success; 1 when an
input is missing or inconsistent, or when more than half of the chosen new
sections fail to match (nothing is written then).
"""
from __future__ import annotations

import argparse
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile
import time
import traceback
from typing import Any

ROOT_DIR = Path(__file__).resolve().parents[2]
BACKEND_DIR = ROOT_DIR / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

PRIVATE_DIR = ROOT_DIR / "data" / "private"
DEFAULT_RUN_DIR = PRIVATE_DIR / "latency" / "after"
DEFAULT_NOTES = PRIVATE_DIR / "latency" / "notes-110.txt"
DEFAULT_VAULT = PRIVATE_DIR / "latency" / "vault"
DEFAULT_CLONE = PRIVATE_DIR / "replay" / "shared" / "vault-clone"
DEFAULT_REPLAY_PAIRS = PRIVATE_DIR / "replay" / "v2" / "pairs.jsonl"
DEFAULT_OUT = PRIVATE_DIR / "m4" / "heldout"
WORK_PARENT = PRIVATE_DIR / "m4"

CALLS_FORMAT = "m4c-heldout-calls-v1"
PAIRS_FILENAME = "pairs.jsonl"
PAIRS_HASH_FILENAME = "pairs.sha256"
CALLS_FILENAME = "calls.json"
SELECTION_FILENAME = "selection.json"
FIRST_PASS_SYSTEM = "Bplus"
CHECK_SYSTEM = "C"
CANDIDATE_LIST_HEADER = "# 候选章节（共 "
MAX_UNMATCHED_SHARE = 0.5
# Ledger fields kept in calls.json: everything report.py needs to rebuild a
# ``UsageRecord`` for ``cost_of``; never ``new_note_key`` (a note path).
LEDGER_FIELDS = (
    "call_id", "run_id", "system", "kind", "provider", "model", "prompt_version", "input_tokens",
    "cached_input_tokens", "output_tokens", "latency_ms", "status", "started_at", "flags",
)
FAIL_REASONS = ("no_trace", "not_one_call", "text", "parse")


class HeldoutError(ValueError):
    """An input problem; the message carries no note text, title or path."""


def note_hash(note_key: str) -> str:
    """Same as ``bundle.group_of``: a short hash of a note's key, never its path."""
    return hashlib.sha256(note_key.encode("utf-8")).hexdigest()[:16]


def section_hash(note_key: str, section_id: str) -> str:
    return hashlib.sha256(f"{note_key}|{section_id}".encode("utf-8")).hexdigest()[:16]


# ---------------------------------------------------------------------------
# Choosing the notes
# ---------------------------------------------------------------------------


def test_split_start(replay_pairs: Iterable[Mapping[str, Any]]) -> datetime:
    """Earliest ``first_add_time`` of a ``test`` new note (the split's start)."""
    times = [
        datetime.fromisoformat(str(pair["new_note"]["first_add_time"]))
        for pair in replay_pairs
        if pair.get("split") == "test"
    ]
    if not times:
        raise HeldoutError("--replay-pairs 里没有 test 段的章节对，定不了测试段起点")
    return min(times)


def late_notes(
    note_paths: Sequence[str], first_add: Mapping[str, datetime | None], since: datetime
) -> tuple[list[str], int]:
    """``(paths first added at or after since, in list order; paths with no first add time)``."""
    unknown = sum(1 for path in note_paths if first_add.get(path) is None)
    chosen = []
    for path in note_paths:
        when = first_add.get(path)
        if when is not None and when >= since:
            chosen.append(path)
    return chosen, unknown


# ---------------------------------------------------------------------------
# The run's records
# ---------------------------------------------------------------------------


@dataclass
class TraceCall:
    attempt: int
    call_id: str
    user_message: str | None
    parsed: dict[str, Any] | None


@dataclass
class JobRecords:
    job_id: str
    note_key: str
    first_pass: dict[str, list[TraceCall]] = field(default_factory=dict)  # new_section_id -> attempts
    ledger: list[dict[str, Any]] = field(default_factory=list)  # chat rows
    check_calls: dict[str, list[str]] = field(default_factory=dict)  # pair_id -> call ids


def _jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    with path.open("r", encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


def _user_message(messages: Any) -> str | None:
    if not isinstance(messages, list):
        return None
    texts = [m.get("content") for m in messages if isinstance(m, dict) and m.get("role") == "user"]
    return texts[0] if len(texts) == 1 and isinstance(texts[0], str) else None


def read_job(job_dir: Path) -> JobRecords:
    """One job's traces (first-pass calls only), chat ledger rows and checking trajectories."""
    keys: set[str] = set()
    first_pass: dict[str, list[TraceCall]] = {}
    for row in _jsonl(job_dir / "traces.jsonl"):
        keys.add(row.get("new_note_key") or "")
        if row.get("system") != FIRST_PASS_SYSTEM:
            continue
        section_id = row.get("new_section_id")
        if not isinstance(section_id, str):
            continue
        parsed = row.get("parsed")
        first_pass.setdefault(section_id, []).append(
            TraceCall(
                attempt=int(row.get("attempt") or 0),
                call_id=str(row.get("call_id") or ""),
                user_message=_user_message(row.get("messages")),
                parsed=parsed if isinstance(parsed, dict) else None,
            )
        )
    ledger = []
    for row in _jsonl(job_dir / "ledger.jsonl"):
        keys.add(row.get("new_note_key") or "")
        if row.get("kind") == "chat":
            ledger.append(row)
    check_calls: dict[str, list[str]] = {}
    for row in _jsonl(job_dir / "trajectories.jsonl"):
        check_calls.setdefault(str(row.get("pair_id")), []).extend(str(c) for c in row.get("call_ids") or [])
    keys.discard("")
    if len(keys) != 1:
        raise HeldoutError(f"任务 {job_dir.name} 的记录里有 {len(keys)} 篇新笔记，应恰好 1 篇")
    return JobRecords(job_id=job_dir.name, note_key=next(iter(keys)), first_pass=first_pass, ledger=ledger,
                      check_calls=check_calls)


# ---------------------------------------------------------------------------
# Matching one rebuilt section to the run's first-pass call
# ---------------------------------------------------------------------------


@dataclass
class SectionMatch:
    ok: bool
    reason: str | None  # one of FAIL_REASONS when not ok
    call_ids: list[str] = field(default_factory=list)
    exact_request: bool = False
    initial_relations: list[str] = field(default_factory=list)
    initial_flags: list[str] = field(default_factory=list)


def candidate_blocks(user_message: str, n: int) -> tuple[str, list[str]] | None:
    """``(text before the candidate list, [block 1, ..., block n])`` of a request, or None.

    The request must announce exactly ``n`` candidates and hold the headers
    ``## 候选章节 1`` .. ``## 候选章节 n`` in order; block i runs from its header to
    the next one (the last block to the end of the message).
    """
    announce = f"{CANDIDATE_LIST_HEADER}{n} 个"
    start = user_message.find(announce)
    if start < 0 or user_message.count(CANDIDATE_LIST_HEADER) != 1:
        return None
    if user_message.find(f"## 候选章节 {n + 1}\n", start) >= 0:
        return None
    positions = []
    cursor = start
    for number in range(1, n + 1):
        found = user_message.find(f"## 候选章节 {number}\n", cursor)
        if found < 0:
            return None
        positions.append(found)
        cursor = found + 1
    blocks = [user_message[pos: (positions[i + 1] if i + 1 < n else len(user_message))] for i, pos in enumerate(positions)]
    return user_message[:start], blocks


def initial_relations(parsed: Mapping[str, Any], n: int) -> tuple[list[str], list[str]]:
    """The first-pass relation of candidates 1..n, read as the judge read them.

    Same rule as ``single_call._judgments_from_payload``: the first entry per
    candidate number counts; a missing candidate or an unknown relation reads as
    ``none`` (flagged ``missing`` / ``invalid``).
    """
    by_number: dict[int, list[Mapping[str, Any]]] = {}
    for entry in parsed.get("judgments") or []:
        if not isinstance(entry, Mapping):
            continue
        raw = entry.get("candidate")
        if isinstance(raw, bool):
            continue
        if isinstance(raw, str) and raw.strip().lstrip("-").isdigit():
            raw = int(raw.strip())
        if isinstance(raw, int):
            by_number.setdefault(raw, []).append(entry)
    relations, flags = [], []
    for number in range(1, n + 1):
        entries = by_number.get(number)
        if not entries:
            relations.append("none")
            flags.append("missing")
            continue
        value = entries[0].get("relation")
        if value in ("none", "link", "merge", "supersede"):
            relations.append(str(value))
            flags.append("")
        else:
            relations.append("none")
            flags.append("invalid")
    return relations, flags


def match_section(
    attempts: Sequence[TraceCall] | None,
    *,
    new_text: str,
    candidate_texts: Sequence[str],
    ledger_systems: Mapping[str, str],
    rebuilt_request: str | None = None,
) -> SectionMatch:
    """Tie one rebuilt section (its shown texts) to the run's first-pass call; see the module docstring."""
    if not attempts:
        return SectionMatch(False, "no_trace")
    ordered = sorted(attempts, key=lambda item: item.attempt)
    call_ids = [item.call_id for item in ordered]
    requests = {item.user_message for item in ordered}
    if (
        [item.attempt for item in ordered] != list(range(1, len(ordered) + 1))
        or len(set(call_ids)) != len(call_ids)
        or any(ledger_systems.get(call_id) != FIRST_PASS_SYSTEM for call_id in call_ids)
        or len(requests) != 1
        or None in requests
    ):
        return SectionMatch(False, "not_one_call", call_ids)
    request = ordered[0].user_message
    assert request is not None
    split = candidate_blocks(request, len(candidate_texts))
    if (
        split is None
        or not new_text
        or new_text not in split[0]
        or any(not text or text not in block for text, block in zip(candidate_texts, split[1]))
    ):
        return SectionMatch(False, "text", call_ids)
    last = ordered[-1].parsed
    if last is None:
        return SectionMatch(False, "parse", call_ids)
    relations, flags = initial_relations(last, len(candidate_texts))
    return SectionMatch(
        True, None, call_ids, exact_request=rebuilt_request == request,
        initial_relations=relations, initial_flags=flags,
    )


def ledger_row_for_calls(row: Mapping[str, Any]) -> dict[str, Any]:
    return {key: row.get(key) for key in LEDGER_FIELDS}


# ---------------------------------------------------------------------------
# Rebuilding the run's pairs (the replayed recall)
# ---------------------------------------------------------------------------


def _first_seen_times(judge_cache_path: Path) -> dict[str, str]:
    """The run's judge cache ``first_seen`` table, opened read only (empty when absent)."""
    if not judge_cache_path.exists():
        return {}
    connection = sqlite3.connect(f"file:{judge_cache_path}?mode=ro", uri=True)
    try:
        return {str(path): str(value) for path, value in connection.execute("SELECT path, first_add_time FROM first_seen;")}
    finally:
        connection.close()


class _Rebuilder:
    """Replays ``analyze._Run._recall`` for one note at a time against copies of the run's index and cache."""

    def __init__(self, *, vault: Path, live_dir: Path, index_db: Path, embed_cache: Path, embed_model: str,
                 first_seen: Mapping[str, str], max_sections: int) -> None:
        from app.relations.snapshot import EmbedCache
        from app.writeback.analyze import _indexed_note_paths

        self.vault = vault
        self.live_dir = live_dir
        self.index_db = index_db
        self.cache = EmbedCache(embed_cache)
        self.embed_model = embed_model
        self.first_seen = first_seen
        self.max_sections = max_sections
        self.lineage_index = {path: path for path in _indexed_note_paths(index_db)}
        self.counts: Counter[str] = Counter()
        self._candidates: dict[str, Any] = {}

    def close(self) -> None:
        self.cache.close()

    def _note_version(self, path: str, raw_text: str, resolved: Path) -> Any:
        from app.relations.live_inputs import note_version_from_raw
        from app.writeback.analyze import first_add_time_of

        recorded = self.first_seen.get(path)
        if recorded is not None:
            first_add_time = datetime.fromisoformat(recorded)
        else:
            self.counts["first_seen_fallback"] += 1
            first_add_time = first_add_time_of(resolved.stat())
        return note_version_from_raw(note_key=path, path=path, commit="", first_add_time=first_add_time, raw_text=raw_text)

    def _candidate_note(self, path: str) -> Any:
        from app.path_semantics import PathContractError, resolve_vault_relative
        from app.writeback.analyze import is_canonical_vault_path
        from app.writeback.fingerprint import read_note_text

        if path in self._candidates:
            return self._candidates[path]
        note = None
        if is_canonical_vault_path(path, vault_dir=self.vault):
            try:
                resolved = resolve_vault_relative(path, vault_root=self.vault)
                note = self._note_version(path, read_note_text(resolved), resolved)
            except (PathContractError, OSError, ValueError):
                note = None
        self._candidates[path] = note
        return note

    def sections(self, job_id: str, note_path: str) -> list[list[Any]]:
        """The note's rebuilt sections, each a list of ``CandidatePair`` in candidate order (empty lists kept)."""
        from app.relations.candidates import (
            build_section_recall_context,
            parse_new_note_stable,
            recall_sections,
            section_ref_from_v2,
        )
        from app.relations.contracts import CandidatePair
        from app.relations.live_inputs import (
            DEFAULT_K_EVAL_V2,
            DEFAULT_K_RECALL,
            MAX_CANDIDATES_PER_OLD_NOTE,
            MIN_CANDIDATE_BODY_CHARS,
            candidate_section_ref,
            eligible_sections,
        )
        from app.relations.materials import build_materials_v2
        from app.writeback.analyze import (
            LIVE_DATASET_VERSION,
            LIVE_SOURCE,
            LIVE_SPLIT,
            _live_pair_id,
            _parse_root,
        )
        from app.writeback.fingerprint import read_note_text

        resolved = self.vault / note_path
        new_note = self._note_version(note_path, read_note_text(resolved), resolved)
        with _parse_root(self.live_dir):
            parsed = parse_new_note_stable(new_note)
            eligible = eligible_sections(parsed.sections_v2)
            picked = eligible[: self.max_sections]
            self.counts["sections_over_limit"] += len(eligible) - len(picked)
            if not picked:
                return []
            context = build_section_recall_context(
                self.index_db, new_note, cache=self.cache, model=self.embed_model,
                min_candidate_body_chars=MIN_CANDIDATE_BODY_CHARS,
            )
            result: list[list[Any]] = []
            for section in picked:
                new_section = section_ref_from_v2(section)
                hits = recall_sections(
                    self.index_db, new_section, new_note, lineage_index=self.lineage_index, k=DEFAULT_K_RECALL,
                    max_per_note=MAX_CANDIDATES_PER_OLD_NOTE, embed_cache=self.cache, embed_model=self.embed_model,
                    embedder=None, min_candidate_body_chars=MIN_CANDIDATE_BODY_CHARS, context=context,
                )[:DEFAULT_K_EVAL_V2]
                pairs = []
                for hit in hits:
                    candidate_section, section_note_path = candidate_section_ref(self.index_db, hit.section_id)
                    if section_note_path != hit.note_key:
                        raise HeldoutError("召回的章节和它所属的候选笔记对不上（索引副本可能不完整）")
                    candidate = self._candidate_note(section_note_path)
                    if candidate is None:
                        self.counts["candidates_dropped"] += 1
                        continue
                    pairs.append(CandidatePair(
                        pair_id=_live_pair_id(job_id, new_note.note_key, new_section.section_id,
                                              candidate.note_key, candidate_section.section_id),
                        dataset_version=LIVE_DATASET_VERSION, source=LIVE_SOURCE, split=LIVE_SPLIT,
                        snapshot_commit="", new_note=new_note, candidate=candidate, new_section=new_section,
                        candidate_section=candidate_section, recall=hit.recall,
                        materials=build_materials_v2(new_note, new_section, candidate, candidate_section),
                    ))
                result.append(pairs)
        return result


def rebuilt_request(pairs: Sequence[Any]) -> str:
    from app.relations.judges.single_call import build_user_message_v2, recall_reason_format
    from app.writeback.analyze import GUIDE_PROMPT_VERSION

    return build_user_message_v2(list(pairs), recall_reason_format(GUIDE_PROMPT_VERSION))


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="heldout_pairs.py", description=__doc__.splitlines()[0])
    parser.add_argument("--run-dir", type=Path, default=DEFAULT_RUN_DIR, help="那一遍线上分析的运行目录")
    parser.add_argument("--notes", type=Path, default=DEFAULT_NOTES, help="那一遍的笔记名单")
    parser.add_argument("--vault", type=Path, default=DEFAULT_VAULT, help="那一遍的库副本")
    parser.add_argument("--clone", type=Path, default=DEFAULT_CLONE, help="回放用的库的 git 仓库（算首次加入时间）")
    parser.add_argument("--replay-pairs", type=Path, default=DEFAULT_REPLAY_PAIRS, help="标注集的章节对（定测试段起点）")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT, help="输出目录")
    return parser


def _sha(path: Path) -> str:
    from app.relations.manifest import sha256_file

    return sha256_file(path)


def _relative(path: Path) -> str:
    try:
        return str(path.resolve().relative_to(ROOT_DIR))
    except ValueError:
        return str(path.resolve())


def main(argv: list[str] | None = None) -> int:
    args = _build_arg_parser().parse_args(argv)
    try:
        return _run(args)
    except HeldoutError as exc:
        print(f"STOP: {exc}")
        return 1
    except Exception as exc:  # noqa: BLE001 - an unexpected error's message may quote note text: type and place only
        frame = traceback.extract_tb(exc.__traceback__)[-1] if exc.__traceback__ else None
        where = f"{Path(frame.filename).name}:{frame.lineno}" if frame else "?"
        print(f"STOP: 意外的错误 {type(exc).__name__}（{where}），没有写输出")
        return 1


def _run(args: argparse.Namespace) -> int:
    from app.relations import teacher_pairs as tp
    from app.relations.manifest import git_state
    from app.relations.snapshot import commit_time_of, path_index_at
    from app.relations.timeline import build_lineage
    from app.writeback.analyze import DEFAULT_MAX_SECTIONS_PER_NOTE, EMBED_CACHE_FILENAME, INDEX_DB_FILENAME

    started = time.monotonic()
    run_dir, out = args.run_dir.resolve(), args.out.resolve()
    live_dir = run_dir / "live"
    for label, path in (("--notes", args.notes), ("--replay-pairs", args.replay_pairs),
                        ("运行目录的 manifest.json", run_dir / "manifest.json"),
                        ("运行目录的 live/index.sqlite3", live_dir / INDEX_DB_FILENAME),
                        ("运行目录的 live/embed_cache.sqlite3", live_dir / EMBED_CACHE_FILENAME)):
        if not path.is_file():
            raise HeldoutError(f"找不到 {label}")
    if (out / PAIRS_FILENAME).exists() or (out / PAIRS_HASH_FILENAME).exists():
        raise HeldoutError("--out 里已有 pairs.jsonl / pairs.sha256（已冻结）；换一个 --out")
    try:
        out.relative_to(PRIVATE_DIR.resolve())
    except ValueError as exc:
        raise HeldoutError("--out 必须在 data/private/ 下（输出含真实笔记正文）") from exc

    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    config = manifest.get("config") or {}
    vault_commit, embed_model = config.get("vault_commit"), config.get("embed_model")
    if not vault_commit or not embed_model:
        raise HeldoutError("运行目录的 manifest.json 缺 vault_commit 或 embed_model")
    notes_sha = _sha(args.notes)
    recorded_notes_sha = {Path(k).name: v for k, v in (manifest.get("inputs") or {}).items()}.get(args.notes.name)
    if recorded_notes_sha != notes_sha:
        raise HeldoutError("--notes 和那一遍记下的名单 sha256 不同")
    note_paths = [line.rstrip("\n") for line in args.notes.read_text(encoding="utf-8").splitlines() if line.strip()]
    print(f"那一遍：{manifest.get('run_id')}，正式 {manifest.get('official')}，代码 {str(manifest.get('git_commit'))[:10]}，"
          f"库提交 {vault_commit[:10]}；名单 {len(note_paths)} 篇（sha256 {notes_sha[:12]}）")

    # -- which notes
    replay_pairs = _jsonl(args.replay_pairs)
    since = test_split_start(replay_pairs)
    test_note_keys = {pair["new_note"]["note_key"] for pair in replay_pairs if pair.get("split") == "test"}
    lineages = build_lineage(args.clone)
    path_index = path_index_at(lineages, commit_time_of(args.clone, vault_commit))
    first_add = {path: (lineages[path_index[path]].first_add_time if path in path_index else None) for path in note_paths}
    chosen, unknown = late_notes(note_paths, first_add, since)
    if unknown:
        raise HeldoutError(f"名单里有 {unknown} 篇在库提交时对不上谱系，定不了首次加入时间")
    snapshot = tp.early_snapshot_commit(args.replay_pairs)
    snapshot_time = commit_time_of(args.clone, snapshot)
    if any(first_add[path] <= snapshot_time for path in chosen):  # type: ignore[operator]
        raise HeldoutError("有留出笔记的首次加入时间不晚于 M4a 训练快照，可能进过训练")
    also_test = sum(1 for path in chosen if path_index[path] in test_note_keys)
    print(f"测试段起点 {since.date()}（UTC）；首次加入不早于它的 {len(chosen)} 篇（其中 {also_test} 篇也是标注集测试段的新笔记）；"
          f"都晚于 M4a 训练快照 {snapshot[:10]}")

    # -- the run's records
    jobs: dict[str, JobRecords] = {}
    for job_dir in sorted((live_dir / "runs").glob("job_*")):
        records = read_job(job_dir)
        if records.note_key in jobs:
            raise HeldoutError("同一篇新笔记在那一遍里有两个任务")
        jobs[records.note_key] = records
    missing_jobs = [path for path in chosen if path not in jobs]
    if missing_jobs:
        raise HeldoutError(f"有 {len(missing_jobs)} 篇留出笔记在那一遍里找不到任务")

    # -- rebuild and match
    counts: Counter[str] = Counter()
    fails: Counter[str] = Counter()
    kept_pairs: list[Any] = []
    calls_notes: list[dict[str, Any]] = []
    calls_sections: list[dict[str, Any]] = []
    candidates_per_section: Counter[int] = Counter()
    first_seen = _first_seen_times(live_dir / "judge_cache.sqlite3")
    with tempfile.TemporaryDirectory(prefix="heldout-work-", dir=WORK_PARENT) as work:
        work_dir = Path(work)
        shutil.copyfile(live_dir / INDEX_DB_FILENAME, work_dir / INDEX_DB_FILENAME)
        shutil.copyfile(live_dir / EMBED_CACHE_FILENAME, work_dir / EMBED_CACHE_FILENAME)
        rebuilder = _Rebuilder(
            vault=args.vault.resolve(), live_dir=live_dir, index_db=work_dir / INDEX_DB_FILENAME,
            embed_cache=work_dir / EMBED_CACHE_FILENAME, embed_model=embed_model, first_seen=first_seen,
            max_sections=DEFAULT_MAX_SECTIONS_PER_NOTE,
        )
        try:
            for number, path in enumerate(chosen, start=1):
                job = jobs[path]
                ledger_systems = {str(row.get("call_id")): str(row.get("system")) for row in job.ledger}
                sections = rebuilder.sections(job.job_id, path)
                counts["sections_rebuilt"] += len(sections)
                seen_trace_sections: set[str] = set()
                rebuilt_pair_ids: set[str] = set()
                kept_here = 0
                for pairs in sections:
                    candidates_per_section[len(pairs)] += 1
                    if not pairs:
                        counts["sections_without_candidates"] += 1
                        continue
                    counts["sections_with_candidates"] += 1
                    section_id = pairs[0].new_section.section_id
                    seen_trace_sections.add(section_id)
                    rebuilt_pair_ids.update(pair.pair_id for pair in pairs)
                    match = match_section(
                        job.first_pass.get(section_id),
                        new_text=pairs[0].materials.new_note_text,
                        candidate_texts=[pair.materials.candidate_segments[0].text for pair in pairs],
                        ledger_systems=ledger_systems,
                        rebuilt_request=rebuilt_request(pairs),
                    )
                    if not match.ok:
                        fails[str(match.reason)] += 1
                        continue
                    verify_ids = [call for pair in pairs for call in job.check_calls.get(pair.pair_id, [])]
                    if any(ledger_systems.get(call) != CHECK_SYSTEM for call in verify_ids):
                        fails["check_calls"] += 1
                        continue
                    counts["exact_request"] += match.exact_request
                    counts["initial_missing_or_invalid"] += sum(1 for flag in match.initial_flags if flag)
                    kept_here += 1
                    kept_pairs.extend(pairs)
                    calls_sections.append({
                        "job_id": job.job_id,
                        "section": section_hash(path, section_id),
                        "pair_ids": [pair.pair_id for pair in pairs],
                        "initial_call_ids": match.call_ids,
                        "verify_call_ids": verify_ids,
                        "initial_relations": match.initial_relations,
                    })
                counts["unmatched_traces"] += len(set(job.first_pass) - seen_trace_sections)
                counts["trajectories_unmatched"] += len(set(job.check_calls) - rebuilt_pair_ids)
                calls_notes.append({
                    "job_id": job.job_id,
                    "note": note_hash(path_index[path]),
                    "sections_kept": kept_here,
                    "chat_calls": [ledger_row_for_calls(row) for row in job.ledger],
                })
                print(f"  {number}/{len(chosen)} 篇：重建 {len(sections)} 个新章节，对上 {kept_here} 个", flush=True)
        finally:
            rebuilder.close()
        counts.update(rebuilder.counts)

    with_candidates = counts["sections_with_candidates"]
    failed = sum(fails.values())
    print(f"笔记 {len(chosen)} 篇；新章节（有候选的）{with_candidates} 个，对上 {with_candidates - failed} 个，"
          f"对不上 {failed} 个 {dict(fails)}；对数 {len(kept_pairs)}")
    print(f"没有候选的新章节 {counts['sections_without_candidates']}；超过每篇上限没判的章节 {counts['sections_over_limit']}；"
          f"丢掉的候选 {counts['candidates_dropped']}；每个新章节的候选数分布 {dict(sorted(candidates_per_section.items()))}")
    print(f"那一遍的初判调用里没有对上重建章节的 {counts['unmatched_traces']} 个；查证的对没对上重建的对 "
          f"{counts['trajectories_unmatched']} 个；请求逐字相同 {counts['exact_request']} / {with_candidates - failed}；"
          f"入库时间不在判断缓存里、退回文件时间的笔记 {counts['first_seen_fallback']} 次；"
          f"初判里缺候选或关系不认识的 {counts['initial_missing_or_invalid']} 对")
    if with_candidates == 0 or failed > MAX_UNMATCHED_SHARE * with_candidates:
        raise HeldoutError(f"对不上的新章节 {failed} / {with_candidates}，超过一半；不写输出，先查原因")

    # -- write
    out.mkdir(parents=True, exist_ok=True)
    pairs_text = "".join(pair.model_dump_json() + "\n" for pair in kept_pairs)
    pairs_sha = hashlib.sha256(pairs_text.encode("utf-8")).hexdigest()
    calls = {"format": CALLS_FORMAT, "pairs_sha256": pairs_sha, "notes": calls_notes, "sections": calls_sections}
    commit, dirty, diff_sha = git_state(ROOT_DIR)
    selection = {
        "kind": "m4c-heldout-pairs",
        "run_id": manifest.get("run_id"),
        "run_official": manifest.get("official"),
        "vault_commit": vault_commit,
        "embed_model": embed_model,
        "test_split_start_utc": since.isoformat(),
        "m4a_snapshot_commit": snapshot,
        "max_sections_per_note": DEFAULT_MAX_SECTIONS_PER_NOTE,
        "counts": {
            "notes_in_list": len(note_paths),
            "notes": len(chosen),
            "notes_also_test_split": also_test,
            "new_sections_with_candidates": with_candidates,
            "new_sections_kept": with_candidates - failed,
            "new_sections_unmatched": failed,
            "unmatched_by_reason": {reason: fails.get(reason, 0) for reason in (*FAIL_REASONS, "check_calls")},
            "pairs": len(kept_pairs),
            "candidates_per_section": {str(k): v for k, v in sorted(candidates_per_section.items())},
            **{key: counts[key] for key in (
                "sections_without_candidates", "sections_over_limit", "candidates_dropped", "unmatched_traces",
                "trajectories_unmatched", "exact_request", "first_seen_fallback", "initial_missing_or_invalid")},
        },
        "inputs": {
            "notes": {"path": _relative(args.notes), "sha256": notes_sha},
            "replay_pairs": {"path": _relative(args.replay_pairs), "sha256": _sha(args.replay_pairs)},
            "run_manifest": {"path": _relative(run_dir / "manifest.json"), "sha256": _sha(run_dir / "manifest.json")},
            "index": {"path": _relative(live_dir / INDEX_DB_FILENAME), "sha256": _sha(live_dir / INDEX_DB_FILENAME)},
            "embed_cache": {"path": _relative(live_dir / EMBED_CACHE_FILENAME),
                            "sha256": _sha(live_dir / EMBED_CACHE_FILENAME)},
        },
        "outputs": {PAIRS_FILENAME: pairs_sha},
        "code": {"git_commit": commit, "git_dirty": dirty, "git_diff_sha256": diff_sha},
        "seconds": round(time.monotonic() - started, 1),
        "written_at": datetime.now(timezone.utc).isoformat(),
    }
    calls_text = json.dumps(calls, ensure_ascii=False, indent=1, sort_keys=True) + "\n"
    selection["outputs"][CALLS_FILENAME] = hashlib.sha256(calls_text.encode("utf-8")).hexdigest()
    for name, text in ((CALLS_FILENAME, calls_text),
                       (SELECTION_FILENAME, json.dumps(selection, ensure_ascii=False, indent=2, sort_keys=True) + "\n"),
                       (PAIRS_HASH_FILENAME, f"{pairs_sha}  {PAIRS_FILENAME}\n"),
                       (PAIRS_FILENAME, pairs_text)):  # pairs.jsonl last: it exists only once the rest does
        temp = out / f".{name}.partial"
        temp.write_text(text, encoding="utf-8")
        os.replace(temp, out / name)
    print(f"写好：{_relative(out)}/{{{PAIRS_FILENAME},{PAIRS_HASH_FILENAME},{CALLS_FILENAME},{SELECTION_FILENAME}}}；"
          f"{PAIRS_FILENAME} sha256 {pairs_sha[:12]}；耗时 {time.monotonic() - started:.0f} 秒")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
