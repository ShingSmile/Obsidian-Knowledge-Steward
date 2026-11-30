"""T06 CLI: walk the replay pool, recall + freeze candidate pairs.

    build_pairs.py [--version v1] [--out DIR] [--new-version LABEL]
                   [--k-recall 10] [--k-eval 5]
    build_pairs.py --check [--out DIR] [--version v1]
    build_pairs.py --version v2 [--out DIR] [--seed 20261129] [--k-eval 3]
    build_pairs.py --check --version v2 [--out DIR]

For every pool note, in ascending ``first_add_time`` order: checkout the
replay clone to that note's ``snapshot_commit``, bring the shared snapshot
index + vector cache up to date (``snapshot.sync_index`` / ``CachedEmbedder``,
warming the new note's own vectors), run ``candidates.recall()`` for the top
``--k-recall`` (default 10), keep the top ``--k-eval`` (default 5), and build
each kept candidate's judge-facing materials (``materials.build_materials``).
Writes ``pairs.jsonl`` + ``pairs.sha256`` + ``pairs_report.md`` + a run
manifest. Once ``pairs.jsonl``/``pairs.sha256`` exist at the resolved output
directory, a later run there is refused (non-zero exit) unless
``--new-version LABEL`` points it at a fresh ``<replay_dir>/<LABEL>/``
directory instead (task card: "冻结：写完 pairs.jsonl 立即写 pairs.sha256；
之后只能用 --new-version v2 生成新目录").

``--out`` only ever redirects where ``pairs.jsonl`` / ``pairs.sha256`` /
``pairs_report.md`` (and this run's manifest) get written -- the replay
clone, snapshot db and vector cache always come from ``shared_dir()`` (T11
rework: one shared copy reused by every dataset version, not forked per
version), never from ``--out``. This is deliberate: a trial run can be
pointed at a scratch directory without ever being able to accidentally
touch the frozen dataset location.

Privacy: stdout, ``pairs_report.md`` and ``--check``'s output only ever
contain note_keys, pair_ids, commit hashes, counts, ranks and scores --
never a note's title, path or body text.

T13 (``--version v2``, section pairs): same walk, but per pool note the new
note is parsed with ``candidates.parse_new_note_stable()``, up to
:data:`MAX_NEW_SECTIONS_PER_NOTE` of its v2 sections whose body (leading
frontmatter removed, then ``candidates.section_body_char_count``) has at
least :data:`MIN_NEW_SECTION_BODY_CHARS` characters are drawn with
``random.Random(f"{seed}:{note_key}")`` (``--seed``, default
:data:`DEFAULT_SECTION_SEED`), and each drawn section gets the top
``--k-eval`` (default 3 for v2) of ``candidates.recall_sections(k=10,
max_per_note=2)``. Pool comes from ``replay_dir("v2")/pool.jsonl``; output
defaults to ``replay_dir("v2")`` (``--out`` redirects it). Besides the v1
files it also writes ``pairs_stats.json``. ``--check --version v2`` runs
:func:`check_pairs_v2`. Every v1 default and behaviour is unchanged.

The replay clone (``shared_dir()/vault-clone``) is a shared resource: this
script records whatever commit it had checked out *before* it touched
anything, and always restores that in a ``finally`` block, even on error.
"""
from __future__ import annotations

import argparse
from collections import Counter
import hashlib
import json
from math import ceil
from pathlib import Path
import random
import re
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import time
from typing import Any, NamedTuple, Sequence

ROOT_DIR = Path(__file__).resolve().parents[2]
BACKEND_DIR = ROOT_DIR / "backend"
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.indexing.models import SectionV2  # noqa: E402
from app.indexing.parser import FRONTMATTER_RE, parse_markdown_note  # noqa: E402
from app.relations.candidates import (  # noqa: E402
    count_empty_shell_sections,
    parse_new_note_stable,
    recall,
    recall_sections,
    section_body_char_count,
    section_ref_from_v2,
)
from app.relations.contracts import CandidatePair, NoteVersion, SectionRef  # noqa: E402
from app.relations.jsonl import append_jsonl, read_jsonl  # noqa: E402
from app.relations.ledger import Ledger  # noqa: E402
from app.relations.manifest import finish_manifest, new_run_id, sha256_file, start_manifest  # noqa: E402
from app.relations.materials import build_materials, build_materials_v2  # noqa: E402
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
    NoteLineage,
    NoteVersionRef,
    PoolEntry,
    build_lineage,
    read_blob,
)

DEFAULT_SNAPSHOT_DB_FILENAME = "snapshot.sqlite3"
DEFAULT_K_RECALL = 10
DEFAULT_K_EVAL = 5
PAIRS_FILENAME = "pairs.jsonl"
PAIRS_HASH_FILENAME = "pairs.sha256"
PAIRS_REPORT_FILENAME = "pairs_report.md"
_RECALL_CHANNELS = ("title", "bm25", "vector", "link")


def _run_git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return result.stdout


def _load_exclude_dirs(config_path: Path) -> list[str]:
    import json

    data = json.loads(config_path.read_text(encoding="utf-8"))
    exclude_dirs = data.get("exclude_dirs", [])
    if not isinstance(exclude_dirs, list):
        raise ValueError(f"{config_path}: 'exclude_dirs' must be a list")
    return [str(item) for item in exclude_dirs]


# ---------------------------------------------------------------------------
# Hand-rolled frontmatter `tags` / `properties` extraction.
#
# app.indexing.parser only extracts the `aliases` frontmatter key (see its
# own ALIASES_KEY_RE / _parse_frontmatter_aliases, "a small hand-rolled
# parser... rather than a full YAML parser" -- this project has no YAML
# dependency, task card: "不加依赖"). NoteVersion also needs `tags` and
# `properties` (T02: "元数据（入库时间、目录、标签、属性）放进 NoteVersion"),
# which nothing existing fills in. This mirrors that same hand-rolled,
# regex-only, line-oriented style rather than adding a YAML library:
# `tags` is parsed exactly like `aliases` (inline scalar/list, or a block
# list of indented `- item` lines); every *other* top-level frontmatter key
# becomes a `properties` entry (inline scalar/list only -- a key whose value
# is itself a nested mapping, rather than a scalar or a `- item` list, is
# left out of `properties`; Obsidian's own frontmatter editor never writes
# that shape, and catching it would mean writing a real YAML parser).
# ---------------------------------------------------------------------------

_TOP_LEVEL_KEY_RE = re.compile(r"^([A-Za-z0-9_\-]+)\s*:\s*(.*)$")
_BLOCK_LIST_ITEM_RE = re.compile(r"^\s+-(?:\s+(.*))?\s*$")


def _strip_value_quotes(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
        return value[1:-1].strip()
    return value


def _parse_inline_list_or_scalar(value: str) -> list[str] | str:
    value = value.strip()
    if value.startswith("[") and value.endswith("]"):
        inner = value[1:-1]
        if not inner.strip():
            return []
        return [_strip_value_quotes(item) for item in inner.split(",") if _strip_value_quotes(item)]
    return _strip_value_quotes(value)


def _consume_block_list(remaining_lines: list[str]) -> tuple[list[str], int]:
    """Items from consecutive indented ``- item`` lines, plus how many of
    ``remaining_lines`` were consumed (so the caller's line index always
    advances correctly, regardless of a blank/malformed bullet line)."""
    items: list[str] = []
    consumed = 0
    for line in remaining_lines:
        match = _BLOCK_LIST_ITEM_RE.match(line)
        if not match:
            break
        consumed += 1
        raw_value = match.group(1)
        if raw_value is None:
            continue
        value = _strip_value_quotes(raw_value)
        if value:
            items.append(value)
    return items, consumed


def parse_frontmatter_tags_and_properties(raw_text: str) -> tuple[list[str], dict[str, Any]]:
    """``(tags, properties)`` from ``raw_text``'s frontmatter block.

    ``aliases`` is deliberately skipped here (``NoteVersion.aliases`` comes
    from ``parse_markdown_note``'s own, already-reviewed parsing instead;
    duplicating it here could only disagree with that, never improve on it).
    """
    match = FRONTMATTER_RE.match(raw_text)
    if not match:
        return [], {}
    lines = match.group(0).splitlines()[1:-1]  # drop the opening/closing "---" lines

    tags: list[str] = []
    properties: dict[str, Any] = {}

    index = 0
    while index < len(lines):
        key_match = _TOP_LEVEL_KEY_RE.match(lines[index])
        if key_match is None:
            index += 1
            continue
        key, inline_value = key_match.group(1), key_match.group(2).strip()
        if inline_value:
            value: list[str] | str = _parse_inline_list_or_scalar(inline_value)
            index += 1
        else:
            value, consumed = _consume_block_list(lines[index + 1 :])
            index += 1 + consumed

        if key == "aliases":
            continue
        if key == "tags":
            tags = value if isinstance(value, list) else ([value] if value else [])
        else:
            properties[key] = value

    return tags, properties


def _folder_of(path: str) -> str:
    """Parent directory of a vault-relative path; "" at the vault root, no
    trailing slash (task card step 1, verbatim)."""
    folder = Path(path).parent.as_posix()
    return "" if folder == "." else folder


def _note_version_from_raw(
    *, note_key: str, path: str, commit: str, first_add_time, raw_text: str
) -> NoteVersion:
    """Build one :class:`NoteVersion`, parsing ``raw_text`` (frontmatter
    included) exactly as ``snapshot.sync_index`` parses the same file off
    disk -- title/aliases/headings/chunks must agree with what the snapshot
    db already has for this note. ``.content`` is set to the
    frontmatter-stripped body (T02: "content（去 frontmatter 正文）"); tags
    and the rest of the frontmatter go to their own fields (see
    ``parse_frontmatter_tags_and_properties`` above).
    """
    with tempfile.TemporaryDirectory() as temp_dir:
        filename = Path(path).name or f"{note_key}.md"
        temp_path = Path(temp_dir) / filename
        temp_path.write_text(raw_text, encoding="utf-8")
        parsed = parse_markdown_note(temp_path)

    tags, properties = parse_frontmatter_tags_and_properties(raw_text)
    body = FRONTMATTER_RE.sub("", raw_text, count=1).strip()
    return NoteVersion(
        note_key=note_key,
        path=path,
        title=parsed.title,
        commit=commit,
        first_add_time=first_add_time,
        folder=_folder_of(path),
        tags=tags,
        aliases=list(parsed.aliases),
        properties=properties,
        content=body,
        char_count=len(body),
    )


def _new_note_chunk_texts(new_note: NoteVersion) -> list[str]:
    with tempfile.TemporaryDirectory() as temp_dir:
        temp_path = Path(temp_dir) / (Path(new_note.path).name or "note.md")
        temp_path.write_text(new_note.content, encoding="utf-8")
        parsed = parse_markdown_note(temp_path)
    return [chunk.text for chunk in parsed.chunks_v2]


def _version_as_of(lineage: NoteLineage, commit_time) -> NoteVersionRef:
    """The lineage's current version at ``commit_time`` -- same rule as
    ``snapshot.path_index_at``'s own per-lineage resolution, duplicated here
    (that logic is inlined in a loop there, not its own callable) because a
    candidate's full :class:`NoteVersion` needs the version's blob/commit/
    path, not just its note_key."""
    versions_at_time = [version for version in lineage.versions if version.time <= commit_time]
    if not versions_at_time:
        # recall()'s lineage_index (snapshot.path_index_at) only ever yields
        # a note_key that already has >=1 version at-or-before commit_time,
        # so this is a defensive invariant guard, not expected to trigger.
        raise ValueError("build_pairs: candidate lineage has no version at or before its snapshot commit")
    return max(versions_at_time, key=lambda version: version.time)


def make_pair_id(new_key: str, candidate_key: str, snapshot_commit: str) -> str:
    """``"p_" + sha1(new_key + "|" + cand_key + "|" + snapshot_commit)[:12]``
    (T02 ID convention, verbatim)."""
    digest = hashlib.sha1(f"{new_key}|{candidate_key}|{snapshot_commit}".encode("utf-8")).hexdigest()
    return f"p_{digest[:12]}"


def build_pairs(
    pool: Sequence[PoolEntry],
    *,
    clone: Path,
    db: Path,
    embedder: CachedEmbedder,
    embed_cache: EmbedCache,
    embed_model: str,
    exclude_dirs: Sequence[str],
    dataset_version: str,
    k_recall: int = DEFAULT_K_RECALL,
    k_eval: int = DEFAULT_K_EVAL,
) -> list[CandidatePair]:
    """Checkout -> sync -> recall top ``k_recall`` -> keep top ``k_eval`` ->
    build materials, once per pool note, in ascending ``first_add_time``
    order (task card: "按 pool 的时间顺序逐篇").

    ``embed_cache``/``embed_model``/``exclude_dirs``/``dataset_version`` are
    not in the task card's literal signature for this function; they were
    added because ``recall()`` needs the first two explicitly (so this
    reuses the caller's one ``EmbedCache`` rather than opening a second
    connection onto the same file for every note), ``sync_index()`` has no
    default for ``exclude_dirs``, and ``CandidatePair.dataset_version`` is a
    required field nothing else here could derive -- same class of
    necessary gap already reported for ``select_pool``/``recall`` in T04/T05.

    Builds the full git lineage map once, up front, *before* the first
    ``checkout()`` -- walking it from a commit already moved to one pool
    note's snapshot would never see any later note's own lineage (task
    card's ordering note, mirrored from ``eval/relations/recall_debug.py``).
    """
    lineages = build_lineage(clone)

    ordered = sorted(pool, key=lambda entry: (entry.first_add_time, entry.note_key))
    pairs: list[CandidatePair] = []

    for entry in ordered:
        checkout(clone, entry.snapshot_commit)
        sync_index(db, clone, exclude_dirs=exclude_dirs, embedder=embedder)

        new_lineage = lineages[entry.note_key]
        new_version_ref = next(
            version for version in new_lineage.versions if version.commit == entry.content_commit
        )
        new_note = _note_version_from_raw(
            note_key=entry.note_key,
            path=entry.path,
            commit=entry.content_commit,
            first_add_time=entry.first_add_time,
            raw_text=read_blob(clone, new_version_ref.blob),
        )

        # Warm the new note's own v2-segment vectors, attributed to its own
        # cost (task card §6 reminder) -- recall()'s vector channel and
        # build_materials() both need these already cached.
        embedder.embed(_new_note_chunk_texts(new_note), new_note_key=entry.note_key)

        commit_time = commit_time_of(clone, entry.snapshot_commit)
        lineage_index = path_index_at(lineages, commit_time)

        hits = recall(
            db,
            new_note,
            lineage_index=lineage_index,
            k=k_recall,
            embed_cache=embed_cache,
            embed_model=embed_model,
        )

        for hit in hits[:k_eval]:
            candidate_lineage = lineages[hit.note_key]
            candidate_version_ref = _version_as_of(candidate_lineage, commit_time)
            candidate = _note_version_from_raw(
                note_key=hit.note_key,
                path=candidate_version_ref.path,
                commit=candidate_version_ref.commit,
                first_add_time=candidate_lineage.first_add_time,
                raw_text=read_blob(clone, candidate_version_ref.blob),
            )
            materials = build_materials(new_note, candidate, db=db, embedder=embedder)
            pairs.append(
                CandidatePair(
                    pair_id=make_pair_id(new_note.note_key, candidate.note_key, entry.snapshot_commit),
                    dataset_version=dataset_version,
                    split=entry.split,
                    snapshot_commit=entry.snapshot_commit,
                    new_note=new_note,
                    candidate=candidate,
                    recall=hit.recall,
                    materials=materials,
                )
            )

    return pairs


def check_pairs(
    dir: Path,  # noqa: A002 - matches the task card's literal parameter name
    *,
    pool_path: Path | None = None,
    k_eval: int = DEFAULT_K_EVAL,
) -> list[str]:
    """Verify a frozen ``pairs.jsonl`` at ``dir``; ``[]`` means OK.

    Checks (task card acceptance bullet, verbatim): the recorded
    ``pairs.sha256`` still matches ``pairs.jsonl``'s current hash; every
    candidate's own first-add time is strictly earlier than its new note's;
    every new note has at most ``k_eval`` candidates, all sharing that one
    new note's ``snapshot_commit``; every pair's required text fields are
    non-empty; and each new note's ``split`` agrees with ``pool.jsonl``'s.

    ``pool_path`` is additive (not in the task card's literal one-argument
    signature): ``dir`` is only ever where *pairs* live (it may be a
    ``--out`` scratch directory, never the dataset's pool), so this always
    needs a separate way to find ``pool.jsonl`` -- defaulting to the real
    ``replay_dir()/pool.jsonl`` the same way ``candidates.recall()`` already
    defaults its own ``embed_cache`` path.
    """
    dir = Path(dir)
    problems: list[str] = []

    pairs_path = dir / PAIRS_FILENAME
    hash_path = dir / PAIRS_HASH_FILENAME
    if not pairs_path.exists():
        return [f"缺少 {PAIRS_FILENAME}（{dir}）"]

    if not hash_path.exists():
        problems.append(f"缺少 {PAIRS_HASH_FILENAME}（{dir}）")
    else:
        hash_file_text = hash_path.read_text(encoding="utf-8").strip()
        recorded = hash_file_text.split()[0] if hash_file_text else ""
        actual = sha256_file(pairs_path)
        if recorded != actual:
            problems.append(f"{PAIRS_HASH_FILENAME} 与 {PAIRS_FILENAME} 当前哈希不一致（文件已被改动）")

    try:
        pairs = [pair for pair in read_jsonl(pairs_path, CandidatePair) if isinstance(pair, CandidatePair)]
    except Exception as exc:  # noqa: BLE001 - reported as a check failure, never raised to the CLI
        problems.append(f"{PAIRS_FILENAME} 解析失败：{exc.__class__.__name__}")
        return problems

    by_note: dict[str, list[CandidatePair]] = {}
    for pair in pairs:
        by_note.setdefault(pair.new_note.note_key, []).append(pair)
        if not pair.pair_id:
            problems.append("有候选对缺少 pair_id")
        if not pair.dataset_version:
            problems.append(f"{pair.pair_id}: 缺少 dataset_version")
        if not pair.snapshot_commit:
            problems.append(f"{pair.pair_id}: 缺少 snapshot_commit")
        if not pair.materials.new_note_text:
            problems.append(f"{pair.pair_id}: materials.new_note_text 为空")
        if not pair.materials.candidate_summary:
            problems.append(f"{pair.pair_id}: materials.candidate_summary 为空")
        if not pair.new_note.note_key or not pair.new_note.title:
            problems.append(f"{pair.pair_id}: new_note 缺少 note_key 或 title")
        if not pair.candidate.note_key or not pair.candidate.title:
            problems.append(f"{pair.pair_id}: candidate 缺少 note_key 或 title")
        if not pair.recall.channels:
            problems.append(f"{pair.pair_id}: recall.channels 为空（候选理应至少命中一条通路）")
        if pair.candidate.first_add_time >= pair.new_note.first_add_time:
            problems.append(f"{pair.pair_id}: 候选首次入库时间未早于新笔记")

    for note_key, group in by_note.items():
        if len(group) > k_eval:
            problems.append(f"{note_key}: 候选数 {len(group)} 超过上限 {k_eval}")
        snapshot_commits = {pair.snapshot_commit for pair in group}
        if len(snapshot_commits) > 1:
            problems.append(f"{note_key}: 候选来自 {len(snapshot_commits)} 个不同的快照提交，应只来自一个")

    resolved_pool_path = pool_path if pool_path is not None else (replay_dir() / "pool.jsonl")
    if not resolved_pool_path.exists():
        problems.append(f"找不到 pool.jsonl，无法核对 split（{resolved_pool_path}）")
    else:
        pool_entries = [entry for entry in read_jsonl(resolved_pool_path, PoolEntry) if isinstance(entry, PoolEntry)]
        pool_split_by_key = {entry.note_key: entry.split for entry in pool_entries}
        for note_key, group in by_note.items():
            expected_split = pool_split_by_key.get(note_key)
            if expected_split is None:
                problems.append(f"{note_key}: 不在 pool.jsonl 里")
                continue
            for pair in group:
                if pair.split != expected_split:
                    problems.append(
                        f"{pair.pair_id}: split={pair.split} 与 pool.jsonl 记录的 {expected_split} 不一致"
                    )

    return problems


def _candidate_count_distribution(counts_by_note: dict[str, int]) -> dict[str, int]:
    """Histogram of ``{candidate_count: how many pool notes have exactly
    that many}`` -- built from ``counts_by_note`` (one entry per *pool*
    note, including a 0 for a note that recalled nothing), not from
    ``pairs`` alone: a note with zero frozen candidates produces no
    ``CandidatePair`` at all, so counting only over ``pairs`` would silently
    drop it from "0 候选" instead of counting it there.
    """
    distribution: dict[str, int] = {}
    for count in counts_by_note.values():
        key = str(count)
        distribution[key] = distribution.get(key, 0) + 1
    return distribution


def _channel_contribution_counts(pairs: list[CandidatePair]) -> dict[str, int]:
    counts = {channel: 0 for channel in _RECALL_CHANNELS}
    for pair in pairs:
        hit_channels = {hit.channel for hit in pair.recall.channels}
        for channel in _RECALL_CHANNELS:
            if channel in hit_channels:
                counts[channel] += 1
    return counts


def _render_report(
    *, run_id: str, pairs: list[CandidatePair], pool: Sequence[PoolEntry], k_eval: int
) -> str:
    dev_count = sum(1 for pair in pairs if pair.split == "dev")
    test_count = sum(1 for pair in pairs if pair.split == "test")

    by_note: dict[str, list[CandidatePair]] = {}
    for pair in pairs:
        by_note.setdefault(pair.new_note.note_key, []).append(pair)

    # One entry per *pool* note (task card: "某篇新笔记召回不足 5 个时如实
    # 写少于 5 个，不补位" -- a note that recalled nothing must still show
    # up as "0 候选", not be silently absent from every table below).
    counts_by_note = {entry.note_key: len(by_note.get(entry.note_key, [])) for entry in pool}
    split_by_note = {entry.note_key: entry.split for entry in pool}

    distribution = _candidate_count_distribution(counts_by_note)
    channel_counts = _channel_contribution_counts(pairs)

    lines = [
        "# T06 候选对报告",
        "",
        f"- 运行: {run_id}",
        f"- 总对数: {len(pairs)}",
        f"- dev 对数: {dev_count}",
        f"- test 对数: {test_count}",
        f"- pool 笔记数: {len(pool)}",
        f"- 有候选的笔记数: {len(by_note)}",
        "",
        "## 每篇候选数分布",
        "",
        "（基于全部 pool 笔记，含召回 0 个候选的笔记）",
        "",
        "| 候选数 | 笔记篇数 |",
        "|---|---|",
    ]
    for count in range(0, k_eval + 1):
        lines.append(f"| {count} | {distribution.get(str(count), 0)} |")
    for count_key in sorted((k for k in distribution if int(k) > k_eval), key=int):
        lines.append(f"| {count_key}（超出预期上限 {k_eval}） | {distribution[count_key]} |")
    lines += [
        "",
        "## 各召回通路贡献数",
        "",
        "（贡献数 = 冻结后的候选对中，至少命中该通路一次的候选对数；同一候选对可计入多个通路）",
        "",
        "| 通路 | 贡献数 |",
        "|---|---|",
    ]
    for channel in _RECALL_CHANNELS:
        lines.append(f"| {channel} | {channel_counts[channel]} |")
    lines += [
        "",
        "## 每篇新笔记候选数（可追溯，不含标题/路径/正文）",
        "",
        "| note_key | split | 候选数 |",
        "|---|---|---|",
    ]
    for note_key in sorted(counts_by_note):
        lines.append(f"| {note_key} | {split_by_note[note_key]} | {counts_by_note[note_key]} |")
    lines.append("")
    return "\n".join(lines)


# ===========================================================================
# T13: v2 section pairs (``--version v2``)
# ===========================================================================

DEFAULT_K_EVAL_V2 = 3
DEFAULT_SECTION_SEED = 20261129
MAX_NEW_SECTIONS_PER_NOTE = 2
MAX_CANDIDATES_PER_OLD_NOTE = 2
MIN_NEW_SECTION_BODY_CHARS = 150
MIN_CANDIDATE_BODY_CHARS = 10
# Same limit as materials._V2_SECTION_MAX_CHARS; used here only to count
# truncated sections for the report.
V2_SECTION_MAX_CHARS = 1500
PAIRS_STATS_FILENAME = "pairs_stats.json"
V2_DATASET_VERSION = "replay-v2"

# A date inside a file NAME: 2026-07-16 or 20260716 (not part of a longer
# digit run). Only used to count pool notes for the report.
_DATE_IN_FILENAME_RE = re.compile(
    r"(?<!\d)(?:"
    r"(?:19|20)\d{2}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12]\d|3[01])"
    r"|(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])"
    r")(?!\d)"
)

# SyncStats fields that are per-call counts (summed over every snapshot).
# embedded_/cached_segment_count are cumulative embedder counters instead,
# so the vector side is tracked as per-sync deltas (see build_pairs_v2).
_SYNC_SUM_FIELDS = (
    "scanned_notes",
    "created_notes",
    "updated_notes",
    "skipped_unchanged_notes",
    "deleted_notes",
    "clamped_chunk_count",
    "section_fts_backfilled_rows",
)


def _strip_leading_frontmatter(text: str) -> str:
    """``text`` minus a leading frontmatter block (``FRONTMATTER_RE``).

    A section's text has had trailing whitespace stripped by the parser, so a
    section that is *only* a frontmatter block ends in "---" with no newline,
    which ``FRONTMATTER_RE`` (needs "\\n" after the closing "---") would miss;
    one "\\n" is appended first so that case is stripped too.
    """
    return FRONTMATTER_RE.sub("", text if text.endswith("\n") else text + "\n", count=1)


def new_section_body_chars(text: str) -> int:
    """Body length of a section for the >=150 rule (T13, 主控 2026-11-30):
    drop a leading frontmatter block (``FRONTMATTER_RE``) first, then
    ``candidates.section_body_char_count`` (heading lines and all
    whitespace removed)."""
    return section_body_char_count(_strip_leading_frontmatter(text))


def eligible_sections(
    sections: Sequence[SectionV2], *, min_body_chars: int = MIN_NEW_SECTION_BODY_CHARS
) -> list[SectionV2]:
    """The sections whose body reaches ``min_body_chars``, in document order."""
    return [section for section in sections if new_section_body_chars(section.text) >= min_body_chars]


def sample_sections(
    sections: Sequence[SectionV2],
    *,
    note_key: str,
    seed: int = DEFAULT_SECTION_SEED,
    k: int = MAX_NEW_SECTIONS_PER_NOTE,
    min_body_chars: int = MIN_NEW_SECTION_BODY_CHARS,
) -> list[SectionV2]:
    """Draw ``min(k, #eligible)`` eligible sections, returned in document order.

    ``random.Random(f"{seed}:{note_key}").sample(...)`` over the eligible
    sections' positions (document order); no eligible section -> ``[]``
    (never topped up from another note).
    """
    eligible = eligible_sections(sections, min_body_chars=min_body_chars)
    count = min(k, len(eligible))
    if count == 0:
        return []
    rng = random.Random(f"{seed}:{note_key}")
    picked = sorted(rng.sample(range(len(eligible)), count))
    return [eligible[index] for index in picked]


def make_pair_id_v2(
    new_key: str,
    new_section_id: str,
    candidate_key: str,
    candidate_section_id: str,
    snapshot_commit: str,
) -> str:
    """``"p_" + sha1(new_key|new_section_id|cand_key|cand_section_id|snapshot_commit)[:12]``."""
    raw = f"{new_key}|{new_section_id}|{candidate_key}|{candidate_section_id}|{snapshot_commit}"
    return f"p_{hashlib.sha1(raw.encode('utf-8')).hexdigest()[:12]}"


def is_dated_filename(path: str) -> bool:
    """True when the file name (not the folder) contains a 2026-07-16 / 20260716 style date."""
    return bool(_DATE_IN_FILENAME_RE.search(Path(path).name))


def _candidate_section_ref(db: Path, section_id: str) -> tuple[SectionRef, str]:
    """``(SectionRef, note path)`` for one library ``section_v2`` row."""
    connection = sqlite3.connect(db)
    try:
        row = connection.execute(
            "SELECT s.section_id, s.heading_path, s.start_line, s.end_line, s.text, s.char_count, n.path "
            "FROM section_v2 AS s JOIN note AS n ON n.note_id = s.note_id WHERE s.section_id = ?;",
            (section_id,),
        ).fetchone()
    finally:
        connection.close()
    if row is None:
        raise ValueError("build_pairs_v2: a recalled section_id has no section_v2 row in the snapshot db")
    section = SectionRef(
        section_id=row[0],
        heading_path=row[1] or "",
        start_line=row[2],
        end_line=row[3],
        text=row[4],
        char_count=row[5],
    )
    return section, row[6]


# NamedTuple rather than @dataclass: this script is also loaded by tests via
# importlib without a sys.modules entry, which @dataclass (with postponed
# annotations) cannot handle.
class NoteSampleStats(NamedTuple):
    """Per pool note (all 64, including ones that contribute nothing)."""

    note_key: str
    split: str
    dated_filename: bool
    n_sections: int
    n_eligible: int
    n_sampled: int
    empty_shell_sections: int


class NewSectionStats(NamedTuple):
    """Per drawn new section (including ones that recalled 0 candidates)."""

    note_key: str
    split: str
    section_id: str
    body_chars: int
    text_chars: int
    n_candidates: int


class BuildPairsV2Result(NamedTuple):
    pairs: list[CandidatePair]
    notes: list[NoteSampleStats]
    sections: list[NewSectionStats]
    sync_totals: dict[str, int]
    # sync_cache_hits / sync_cache_misses: library indexing during sync;
    # section_cache_hits / section_cache_misses: the new sections' own segments.
    embed_counts: dict[str, int]


def build_pairs_v2(
    pool: Sequence[PoolEntry],
    *,
    clone: Path,
    db: Path,
    embedder: CachedEmbedder,
    embed_cache: EmbedCache,
    embed_model: str,
    exclude_dirs: Sequence[str],
    dataset_version: str = V2_DATASET_VERSION,
    k_recall: int = DEFAULT_K_RECALL,
    k_eval: int = DEFAULT_K_EVAL_V2,
    seed: int = DEFAULT_SECTION_SEED,
) -> BuildPairsV2Result:
    """v2 walk: per pool note (ascending first_add_time): checkout -> sync ->
    parse new note (stable path) -> draw <=2 eligible sections -> per section
    ``recall_sections`` top ``k_eval`` -> one ``CandidatePair`` per hit.

    Pair order = new note first_add_time -> new section document order ->
    candidate fused rank.
    """
    lineages = build_lineage(clone)
    ordered = sorted(pool, key=lambda entry: (entry.first_add_time, entry.note_key))

    pairs: list[CandidatePair] = []
    note_stats: list[NoteSampleStats] = []
    section_stats: list[NewSectionStats] = []
    sync_totals = {name: 0 for name in _SYNC_SUM_FIELDS}
    start_hits, start_misses = embedder.cache_hit_count, embedder.cache_miss_count
    sync_hits = sync_misses = 0

    for entry in ordered:
        checkout(clone, entry.snapshot_commit)
        hits_before, misses_before = embedder.cache_hit_count, embedder.cache_miss_count
        stats = sync_index(db, clone, exclude_dirs=exclude_dirs, embedder=embedder)
        sync_hits += embedder.cache_hit_count - hits_before
        sync_misses += embedder.cache_miss_count - misses_before
        for name in _SYNC_SUM_FIELDS:
            sync_totals[name] += int(getattr(stats, name))

        new_lineage = lineages[entry.note_key]
        new_version_ref = next(
            version for version in new_lineage.versions if version.commit == entry.content_commit
        )
        new_note = _note_version_from_raw(
            note_key=entry.note_key,
            path=entry.path,
            commit=entry.content_commit,
            first_add_time=entry.first_add_time,
            raw_text=read_blob(clone, new_version_ref.blob),
        )
        parsed = parse_new_note_stable(new_note)
        n_eligible = len(eligible_sections(parsed.sections_v2))
        picked = sample_sections(parsed.sections_v2, note_key=entry.note_key, seed=seed)

        commit_time = commit_time_of(clone, entry.snapshot_commit)
        lineage_index = path_index_at(lineages, commit_time)
        note_stats.append(
            NoteSampleStats(
                note_key=entry.note_key,
                split=entry.split,
                dated_filename=is_dated_filename(entry.path),
                n_sections=len(parsed.sections_v2),
                n_eligible=n_eligible,
                n_sampled=len(picked),
                empty_shell_sections=count_empty_shell_sections(
                    db,
                    min_candidate_body_chars=MIN_CANDIDATE_BODY_CHARS,
                    excluded_note_paths=[new_note.path],
                ),
            )
        )

        candidate_notes: dict[str, NoteVersion] = {}
        for section in picked:
            new_section = section_ref_from_v2(section)
            hits = recall_sections(
                db,
                new_section,
                new_note,
                lineage_index=lineage_index,
                k=k_recall,
                max_per_note=MAX_CANDIDATES_PER_OLD_NOTE,
                embed_cache=embed_cache,
                embed_model=embed_model,
                embedder=embedder,
                min_candidate_body_chars=MIN_CANDIDATE_BODY_CHARS,
            )[:k_eval]
            section_stats.append(
                NewSectionStats(
                    note_key=entry.note_key,
                    split=entry.split,
                    section_id=new_section.section_id,
                    body_chars=new_section_body_chars(new_section.text),
                    text_chars=len(new_section.text),
                    n_candidates=len(hits),
                )
            )
            for hit in hits:
                candidate = candidate_notes.get(hit.note_key)
                if candidate is None:
                    candidate_lineage = lineages[hit.note_key]
                    candidate_version_ref = _version_as_of(candidate_lineage, commit_time)
                    candidate = _note_version_from_raw(
                        note_key=hit.note_key,
                        path=candidate_version_ref.path,
                        commit=candidate_version_ref.commit,
                        first_add_time=candidate_lineage.first_add_time,
                        raw_text=read_blob(clone, candidate_version_ref.blob),
                    )
                    candidate_notes[hit.note_key] = candidate
                candidate_section, section_note_path = _candidate_section_ref(db, hit.section_id)
                if section_note_path != candidate.path:
                    # Defensive: the db row and the lineage version must be the
                    # same file (no path in the message -- privacy).
                    raise ValueError(
                        f"build_pairs_v2: section {hit.section_id} does not belong to candidate {hit.note_key}'s "
                        "snapshot version"
                    )
                pairs.append(
                    CandidatePair(
                        pair_id=make_pair_id_v2(
                            new_note.note_key,
                            new_section.section_id,
                            candidate.note_key,
                            candidate_section.section_id,
                            entry.snapshot_commit,
                        ),
                        dataset_version=dataset_version,
                        split=entry.split,
                        snapshot_commit=entry.snapshot_commit,
                        new_note=new_note,
                        candidate=candidate,
                        new_section=new_section,
                        candidate_section=candidate_section,
                        recall=hit.recall,
                        materials=build_materials_v2(new_note, new_section, candidate, candidate_section),
                    )
                )

    total_hits = embedder.cache_hit_count - start_hits
    total_misses = embedder.cache_miss_count - start_misses
    return BuildPairsV2Result(
        pairs=pairs,
        notes=note_stats,
        sections=section_stats,
        sync_totals=sync_totals,
        embed_counts={
            "sync_cache_hits": sync_hits,
            "sync_cache_misses": sync_misses,
            "section_cache_hits": total_hits - sync_hits,
            "section_cache_misses": total_misses - sync_misses,
        },
    )


# -- --check (v2) -------------------------------------------------------------

_R_SECTIONS = "每对都有两个章节"
_R_VERSION = f"dataset_version 全是 {V2_DATASET_VERSION}"
_R_SELF = "候选笔记不是新笔记本身"
_R_TIME = "候选笔记首次入库早于新笔记"
_R_RECALL = "召回原因非空"
_R_MATERIALS = "材料包 v2 字段齐全（new_note_text / new_outline / candidate_summary 非空，candidate_segments 恰 1 段）"
_R_IN_POOL = "新笔记在 pool.jsonl 里"
_R_SPLIT = "split 与 pool 一致"
_R_SNAPSHOT = "snapshot_commit 与 pool 一致"
_R_ID_DUP = "pair_id 不重复"
_R_ID_RECOMPUTE = "pair_id 能由字段重算"
_R_K_EVAL = "每个新章节的候选数不超过上限"
_R_PER_OLD_NOTE = f"每个新章节里同一篇旧笔记 ≤{MAX_CANDIDATES_PER_OLD_NOTE} 个"
_R_SECTIONS_PER_NOTE = f"每篇新笔记 ≤{MAX_NEW_SECTIONS_PER_NOTE} 个新章节"
_R_LOCATE_NEW = "新章节第一个非空行能在新笔记全文的某一行找到"
_R_LOCATE_CAND = "候选章节第一个非空行能在候选笔记全文的某一行找到"
_R_NEW_BODY = f"新章节正文 ≥{MIN_NEW_SECTION_BODY_CHARS} 字（去 frontmatter、去标题行和空白）"
_R_CAND_SHELL = f"候选章节不是空壳（正文 ≥{MIN_CANDIDATE_BODY_CHARS} 字）"

# Output order of --check messages (fixed, so the output is deterministic).
_V2_RULE_ORDER = (
    _R_SECTIONS,
    _R_VERSION,
    _R_SELF,
    _R_TIME,
    _R_RECALL,
    _R_MATERIALS,
    _R_IN_POOL,
    _R_SPLIT,
    _R_SNAPSHOT,
    _R_ID_DUP,
    _R_ID_RECOMPUTE,
    _R_K_EVAL,
    _R_PER_OLD_NOTE,
    _R_SECTIONS_PER_NOTE,
    _R_LOCATE_NEW,
    _R_LOCATE_CAND,
    _R_NEW_BODY,
    _R_CAND_SHELL,
)
_V2_GROUP_RULES = {_R_K_EVAL: "个新章节", _R_PER_OLD_NOTE: "个新章节", _R_SECTIONS_PER_NOTE: "篇新笔记"}
_CHECK_EXAMPLE_IDS = 5


def _first_nonblank_line(text: str) -> str | None:
    """First non-blank line, trimmed -- same rule as the annotation page's
    ``firstNonBlankLine`` (split on "\\n", trim)."""
    for line in text.split("\n"):
        trimmed = line.strip()
        if trimmed:
            return trimmed
    return None


def _trimmed_line_set(text: str) -> set[str]:
    return {line.strip() for line in text.split("\n")}


def check_pairs_v2(
    dir: Path,  # noqa: A002 - mirrors check_pairs()
    *,
    pool_path: Path | None = None,
    k_eval: int = DEFAULT_K_EVAL_V2,
    dataset_version: str = V2_DATASET_VERSION,
) -> list[str]:
    """Verify a frozen v2 ``pairs.jsonl`` at ``dir``; ``[]`` means OK.

    One message per violated invariant, saying which rule and how many pairs
    (plus a few example pair_ids) -- never any note text.
    """
    dir = Path(dir)
    problems: list[str] = []

    pairs_path = dir / PAIRS_FILENAME
    hash_path = dir / PAIRS_HASH_FILENAME
    if not pairs_path.exists():
        return [f"缺少 {PAIRS_FILENAME}（{dir}）"]

    if not hash_path.exists():
        problems.append(f"缺少 {PAIRS_HASH_FILENAME}（{dir}）")
    else:
        hash_file_text = hash_path.read_text(encoding="utf-8").strip()
        recorded = hash_file_text.split()[0] if hash_file_text else ""
        if recorded != sha256_file(pairs_path):
            problems.append(f"{PAIRS_HASH_FILENAME} 与 {PAIRS_FILENAME} 当前哈希不一致（文件已被改动）")

    try:
        pairs = [pair for pair in read_jsonl(pairs_path, CandidatePair) if isinstance(pair, CandidatePair)]
    except Exception as exc:  # noqa: BLE001 - reported as a check failure, never raised to the CLI
        problems.append(f"{PAIRS_FILENAME} 解析失败：{exc.__class__.__name__}")
        return problems

    resolved_pool_path = pool_path if pool_path is not None else (replay_dir("v2") / "pool.jsonl")
    pool_by_key: dict[str, PoolEntry] | None = None
    if not resolved_pool_path.exists():
        problems.append(f"找不到 pool.jsonl，无法核对 split / snapshot_commit（{resolved_pool_path}）")
    else:
        pool_by_key = {
            entry.note_key: entry
            for entry in read_jsonl(resolved_pool_path, PoolEntry)
            if isinstance(entry, PoolEntry)
        }

    violations: dict[str, list[str]] = {}
    group_counts: dict[str, int] = {}

    def flag(rule: str, pair: CandidatePair) -> None:
        violations.setdefault(rule, []).append(pair.pair_id or "（空 pair_id）")

    id_counts = Counter(pair.pair_id for pair in pairs)
    line_sets: dict[tuple[str, str], set[str]] = {}

    def locatable(section_text: str, note: NoteVersion) -> bool:
        first = _first_nonblank_line(section_text)
        if first is None:
            return False
        version_key = (note.note_key, note.commit)
        lines = line_sets.get(version_key)
        if lines is None:
            lines = _trimmed_line_set(note.content)
            line_sets[version_key] = lines
        return first in lines

    by_new_section: dict[tuple[str, str], list[CandidatePair]] = {}
    new_sections_by_note: dict[str, dict[str, list[CandidatePair]]] = {}

    for pair in pairs:
        new_key = pair.new_note.note_key
        if not pair.pair_id or id_counts[pair.pair_id] > 1:
            flag(_R_ID_DUP, pair)
        if pair.dataset_version != dataset_version:
            flag(_R_VERSION, pair)
        if pair.candidate.note_key == new_key:
            flag(_R_SELF, pair)
        if not pair.candidate.first_add_time < pair.new_note.first_add_time:
            flag(_R_TIME, pair)
        if not pair.recall.channels:
            flag(_R_RECALL, pair)
        materials = pair.materials
        if not (
            materials.new_note_text
            and materials.new_outline
            and materials.candidate_summary
            and len(materials.candidate_segments) == 1
        ):
            flag(_R_MATERIALS, pair)
        if pool_by_key is not None:
            entry = pool_by_key.get(new_key)
            if entry is None:
                flag(_R_IN_POOL, pair)
            else:
                if pair.split != entry.split:
                    flag(_R_SPLIT, pair)
                if pair.snapshot_commit != entry.snapshot_commit:
                    flag(_R_SNAPSHOT, pair)

        if pair.new_section is None or pair.candidate_section is None:
            flag(_R_SECTIONS, pair)
            continue

        expected_id = make_pair_id_v2(
            new_key,
            pair.new_section.section_id,
            pair.candidate.note_key,
            pair.candidate_section.section_id,
            pair.snapshot_commit,
        )
        if pair.pair_id != expected_id:
            flag(_R_ID_RECOMPUTE, pair)
        if not locatable(pair.new_section.text, pair.new_note):
            flag(_R_LOCATE_NEW, pair)
        if not locatable(pair.candidate_section.text, pair.candidate):
            flag(_R_LOCATE_CAND, pair)
        if new_section_body_chars(pair.new_section.text) < MIN_NEW_SECTION_BODY_CHARS:
            flag(_R_NEW_BODY, pair)
        if section_body_char_count(pair.candidate_section.text) < MIN_CANDIDATE_BODY_CHARS:
            flag(_R_CAND_SHELL, pair)

        section_key = (new_key, pair.new_section.section_id)
        by_new_section.setdefault(section_key, []).append(pair)
        new_sections_by_note.setdefault(new_key, {}).setdefault(pair.new_section.section_id, []).append(pair)

    for group in by_new_section.values():
        if len(group) > k_eval:
            group_counts[_R_K_EVAL] = group_counts.get(_R_K_EVAL, 0) + 1
            for pair in group:
                flag(_R_K_EVAL, pair)
        per_old_note = Counter(pair.candidate.note_key for pair in group)
        if any(count > MAX_CANDIDATES_PER_OLD_NOTE for count in per_old_note.values()):
            group_counts[_R_PER_OLD_NOTE] = group_counts.get(_R_PER_OLD_NOTE, 0) + 1
            for pair in group:
                flag(_R_PER_OLD_NOTE, pair)
    for sections in new_sections_by_note.values():
        if len(sections) > MAX_NEW_SECTIONS_PER_NOTE:
            group_counts[_R_SECTIONS_PER_NOTE] = group_counts.get(_R_SECTIONS_PER_NOTE, 0) + 1
            for group in sections.values():
                for pair in group:
                    flag(_R_SECTIONS_PER_NOTE, pair)

    for rule in _V2_RULE_ORDER:
        ids = violations.get(rule)
        if not ids:
            continue
        examples = "，".join(ids[:_CHECK_EXAMPLE_IDS])
        rule_text = rule if rule != _R_K_EVAL else f"{rule}（{k_eval}）"
        if rule in _V2_GROUP_RULES:
            problems.append(
                f"不变量「{rule_text}」不满足：{group_counts[rule]} {_V2_GROUP_RULES[rule]}，共 {len(ids)} 对"
                f"（例：{examples}）"
            )
        else:
            problems.append(f"不变量「{rule_text}」不满足：{len(ids)} 对（例：{examples}）")
    return problems


# -- report / stats (v2) --------------------------------------------------------


def _nearest_rank(values: Sequence[float], fraction: float) -> float | None:
    """Nearest-rank percentile (same formula as ``ledger._nearest_rank_percentile``)."""
    if not values:
        return None
    ordered = sorted(values)
    index = max(0, min(ceil(fraction * len(ordered)) - 1, len(ordered) - 1))
    return ordered[index]


def _fmt_int_stat(value: float | None) -> str:
    return "—" if value is None else f"{value:g}"


def _fmt_float_stat(value: float | None) -> str:
    return "—" if value is None else f"{value:.4f}"


def _pair_max_cosine(pair: CandidatePair) -> float | None:
    values = [
        float(hit.detail["max_cosine"])
        for hit in pair.recall.channels
        if isinstance(hit.detail.get("max_cosine"), (int, float))
    ]
    return max(values) if values else None


def _starts_with_frontmatter(text: str) -> bool:
    """True when a section's text opens with a YAML frontmatter block."""
    return _strip_leading_frontmatter(text) != (text if text.endswith("\n") else text + "\n")


def pairs_stats_v2(result: BuildPairsV2Result) -> dict[str, float | int]:
    """The machine-readable ``pairs_stats.json`` payload (numbers only)."""
    n_notes = len(result.notes)
    return {
        "sections_per_note": (sum(note.n_sections for note in result.notes) / n_notes) if n_notes else 0.0,
        "eligible_sections_per_note": (sum(note.n_eligible for note in result.notes) / n_notes) if n_notes else 0.0,
        "n_pool_notes": n_notes,
        "n_new_sections": len(result.sections),
        "n_pairs": len(result.pairs),
    }


def _render_report_v2(
    *,
    run_id: str,
    result: BuildPairsV2Result,
    k_eval: int,
    seed: int,
    elapsed_s: float,
    ledger_rows: int,
    ledger_new_note_rows: int,
) -> str:
    pairs = result.pairs
    notes = result.notes
    sections = result.sections
    stats = pairs_stats_v2(result)

    by_section: dict[tuple[str, str], list[CandidatePair]] = {}
    for pair in pairs:
        assert pair.new_section is not None
        by_section.setdefault((pair.new_note.note_key, pair.new_section.section_id), []).append(pair)

    sampled_distribution = Counter(note.n_sampled for note in notes)
    candidate_distribution = Counter(section.n_candidates for section in sections)
    same_old_note_sections = sum(
        1
        for group in by_section.values()
        if any(count >= 2 for count in Counter(pair.candidate.note_key for pair in group).values())
    )

    channel_any = {channel: 0 for channel in _RECALL_CHANNELS}
    channel_only = {channel: 0 for channel in _RECALL_CHANNELS}
    title_only_equal = title_only_contains = 0
    multi_channel = 0
    bm25_and_vector_first = 0
    for pair in pairs:
        hits_by_channel = {hit.channel: hit for hit in pair.recall.channels}
        for channel in _RECALL_CHANNELS:
            if channel in hits_by_channel:
                channel_any[channel] += 1
        if len(hits_by_channel) == 1:
            only_channel, only_hit = next(iter(hits_by_channel.items()))
            channel_only[only_channel] += 1
            if only_channel == "title":
                match_type = only_hit.detail.get("match_type")
                if match_type == "equal" or (match_type is None and only_hit.score >= 1.0):
                    title_only_equal += 1
                else:
                    title_only_contains += 1
        elif len(hits_by_channel) >= 2:
            multi_channel += 1
        bm25_hit, vector_hit = hits_by_channel.get("bm25"), hits_by_channel.get("vector")
        if bm25_hit is not None and vector_hit is not None and bm25_hit.rank == 1 and vector_hit.rank == 1:
            bm25_and_vector_first += 1

    candidate_texts = [pair.candidate_section.text for pair in pairs if pair.candidate_section is not None]
    new_body = [section.body_chars for section in sections]
    candidate_body = [new_section_body_chars(text) for text in candidate_texts]
    new_truncated_keys = {
        (section.note_key, section.section_id) for section in sections if section.text_chars > V2_SECTION_MAX_CHARS
    }
    new_truncated_pairs = sum(len(group) for key, group in by_section.items() if key in new_truncated_keys)
    candidate_truncated_pairs = sum(1 for text in candidate_texts if len(text) > V2_SECTION_MAX_CHARS)
    candidate_yaml_texts = [text for text in candidate_texts if _starts_with_frontmatter(text)]
    candidate_yaml_only = sum(1 for text in candidate_yaml_texts if not _strip_leading_frontmatter(text).strip())

    cosines = [value for value in (_pair_max_cosine(pair) for pair in pairs) if value is not None]
    no_cosine = len(pairs) - len(cosines)

    dated_keys = {note.note_key for note in notes if note.dated_filename}
    dated_pairs = sum(1 for pair in pairs if pair.new_note.note_key in dated_keys)
    dated_sections = sum(1 for section in sections if section.note_key in dated_keys)

    shells = [note.empty_shell_sections for note in notes]
    sync = result.sync_totals
    embed = result.embed_counts

    def split_counts(split: str) -> tuple[int, int]:
        return (
            sum(1 for pair in pairs if pair.split == split),
            sum(1 for section in sections if section.split == split),
        )

    dev_pairs, dev_sections = split_counts("dev")
    test_pairs, test_sections = split_counts("test")

    lines = [
        "# T13 章节对报告（v2）",
        "",
        f"- 运行: {run_id}",
        f"- 数据版本: {V2_DATASET_VERSION}；seed: {seed}；每篇新笔记 ≤{MAX_NEW_SECTIONS_PER_NOTE} 个新章节"
        f"（正文 ≥{MIN_NEW_SECTION_BODY_CHARS} 字才可抽）；每个新章节取召回前 {k_eval} 个候选"
        f"（recall_sections k={DEFAULT_K_RECALL}，同一篇旧笔记 ≤{MAX_CANDIDATES_PER_OLD_NOTE}）",
        "- 分位数口径：最近秩（nearest-rank）；“正文字数” = 去开头 frontmatter 后再去标题行和全部空白",
        "",
        "## 规模",
        "",
        f"- 总对数: {len(pairs)}",
        f"- 新章节数: {len(sections)}",
        f"- 贡献了章节的新笔记数: {sum(1 for note in notes if note.n_sampled > 0)} / {len(notes)}",
        f"- 贡献 0 / 1 / 2 个章节的新笔记: {sampled_distribution.get(0, 0)} / {sampled_distribution.get(1, 0)}"
        f" / {sampled_distribution.get(2, 0)} 篇",
        f"- dev: {dev_pairs} 对、{dev_sections} 个新章节；test: {test_pairs} 对、{test_sections} 个新章节",
        f"- sections_per_note（池子笔记全部 v2 章节的均值）: {stats['sections_per_note']:.4f}",
        f"- eligible_sections_per_note（正文 ≥{MIN_NEW_SECTION_BODY_CHARS} 字的章节均值）: "
        f"{stats['eligible_sections_per_note']:.4f}",
        "",
        "## 每个新章节的候选数分布",
        "",
        "| 候选数 | 新章节数 |",
        "|---|---|",
    ]
    for count in range(k_eval, -1, -1):
        lines.append(f"| {count} | {candidate_distribution.get(count, 0)} |")
    for count in sorted(key for key in candidate_distribution if key > k_eval):
        lines.append(f"| {count}（超出上限 {k_eval}） | {candidate_distribution[count]} |")
    lines += [
        "",
        f"- 有两个候选来自同一篇旧笔记的新章节数: {same_old_note_sections}",
        "",
        "## 召回通路（每对计一次）",
        "",
        "| 通路 | 命中该通路的候选数 | 只命中这一路的候选数 |",
        "|---|---|---|",
    ]
    for channel in _RECALL_CHANNELS:
        lines.append(f"| {channel} | {channel_any[channel]} | {channel_only[channel]} |")
    lines += [
        "",
        f"- 只靠标题通路的候选: 相等（1.0）{title_only_equal}、包含（0.5）{title_only_contains}",
        f"- 命中两路及以上的候选: {multi_channel}",
        f"- BM25 和向量都排第 1 的候选: {bm25_and_vector_first}",
        "",
        "## 正文字数",
        "",
        "| | 个数 | p10 | p50 | p90 |",
        "|---|---|---|---|---|",
        f"| 新章节（每个新章节一次） | {len(new_body)} | {_fmt_int_stat(_nearest_rank(new_body, 0.1))} | "
        f"{_fmt_int_stat(_nearest_rank(new_body, 0.5))} | {_fmt_int_stat(_nearest_rank(new_body, 0.9))} |",
        f"| 候选章节（每对一次） | {len(candidate_body)} | {_fmt_int_stat(_nearest_rank(candidate_body, 0.1))} | "
        f"{_fmt_int_stat(_nearest_rank(candidate_body, 0.5))} | {_fmt_int_stat(_nearest_rank(candidate_body, 0.9))} |",
        "",
        f"- 被截断（章节全文 >{V2_SECTION_MAX_CHARS} 字）: 新章节 {len(new_truncated_keys)} 个（涉及 {new_truncated_pairs} 对）；"
        f"候选章节 {candidate_truncated_pairs} 对",
        f"- 候选章节以 YAML 头（frontmatter）开头的对数: {len(candidate_yaml_texts)}（其中只有 YAML 头、没有别的正文的 "
        f"{candidate_yaml_only}）",
        "",
        "## 候选的最大余弦（每对一次，取自各路 detail.max_cosine）",
        "",
        f"- p10 / p50 / p90 / 最大: {_fmt_float_stat(_nearest_rank(cosines, 0.1))} / "
        f"{_fmt_float_stat(_nearest_rank(cosines, 0.5))} / {_fmt_float_stat(_nearest_rank(cosines, 0.9))} / "
        f"{_fmt_float_stat(max(cosines) if cosines else None)}",
        f"- 没有余弦记录的候选数: {no_cosine}",
        "",
        "## 日期型文件名的新笔记（文件名含 2026-07-16 / 20260716 这类日期）",
        "",
        f"- 篇数: {len(dated_keys)} / {len(notes)}；贡献 {dated_sections} 个新章节、{dated_pairs} 对",
        "",
        "## 空壳、同步、向量、耗时",
        "",
        f"- 被排除的空壳章节数（各快照，共 {len(shells)} 个）: 最小 / 中位 / 最大 = "
        + (f"{min(shells)} / {statistics.median(shells):g} / {max(shells)}" if shells else "— / — / —"),
        f"- 同步汇总（{len(notes)} 次 sync_index 之和）: 扫描 {sync.get('scanned_notes', 0)}、新建 "
        f"{sync.get('created_notes', 0)}、更新 {sync.get('updated_notes', 0)}、跳过未变 "
        f"{sync.get('skipped_unchanged_notes', 0)}、删除 {sync.get('deleted_notes', 0)}、修正段数 "
        f"{sync.get('clamped_chunk_count', 0)}、章节表补建行数 {sync.get('section_fts_backfilled_rows', 0)}",
        f"- 向量缓存: 同步建库 命中 {embed.get('sync_cache_hits', 0)} / 新算 {embed.get('sync_cache_misses', 0)}；"
        f"新章节自己的段落 命中 {embed.get('section_cache_hits', 0)} / 新算 {embed.get('section_cache_misses', 0)}",
        f"- 本次运行账本行数: {ledger_rows}（其中带 new_note_key 的 {ledger_new_note_rows}）",
        f"- 总耗时: {elapsed_s / 60:.1f} 分钟（{elapsed_s:.0f} 秒）",
        "",
        "## 每篇池子笔记（可追溯，不含标题/路径/正文）",
        "",
        "| note_key | split | 日期型文件名 | 全部章节 | 合格章节 | 抽中 | 快照空壳数 |",
        "|---|---|---|---|---|---|---|",
    ]
    for note in notes:
        lines.append(
            f"| {note.note_key} | {note.split} | {'是' if note.dated_filename else '否'} | {note.n_sections} | "
            f"{note.n_eligible} | {note.n_sampled} | {note.empty_shell_sections} |"
        )
    lines += [
        "",
        "## 每个新章节（可追溯）",
        "",
        "| note_key | section_id | split | 正文字数 | 候选数 |",
        "|---|---|---|---|---|",
    ]
    for section in sections:
        lines.append(
            f"| {section.note_key} | {section.section_id} | {section.split} | {section.body_chars} | "
            f"{section.n_candidates} |"
        )
    lines.append("")
    return "\n".join(lines)


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="build_pairs.py",
        description="Walk the T04 replay pool, recall + freeze T06 candidate pairs.",
    )
    parser.add_argument("--version", default="v1", help="Replay dataset version sub-directory (default: v1).")
    parser.add_argument(
        "--out",
        type=Path,
        default=None,
        help="Directory to write pairs.jsonl / pairs.sha256 / pairs_report.md to "
        "(default: replay_dir(version)). The clone, snapshot db and vector cache "
        "always come from shared_dir(), never from --out.",
    )
    parser.add_argument(
        "--new-version",
        default=None,
        help="After pairs.jsonl/pairs.sha256 already exist at the resolved output "
        "directory, a plain rerun is refused; pass a label (e.g. v2) to write into "
        "<replay_dir(version)>/<label>/ instead. Ignored when --out is also given.",
    )
    parser.add_argument("--k-recall", type=int, default=DEFAULT_K_RECALL, help="Recall top-N (default: 10).")
    parser.add_argument(
        "--k-eval",
        type=int,
        default=None,
        help="Keep top-N as pairs (default: 5 for v1 -- per new note; 3 for v2 -- per new section).",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=DEFAULT_SECTION_SEED,
        help=f"v2 only: section-sampling seed, random.Random(f'{{seed}}:{{note_key}}') (default: {DEFAULT_SECTION_SEED}).",
    )
    parser.add_argument(
        "--check", action="store_true", help="Only verify the resolved output directory's frozen pairs; prints OK."
    )
    parser.add_argument("--clone-dir", type=Path, default=None, help="Override the vault clone directory.")
    parser.add_argument("--config", type=Path, default=None, help="Override replay_config.json path.")
    parser.add_argument("--db-path", type=Path, default=None, help="Override the snapshot sqlite db path.")
    parser.add_argument("--embed-cache-path", type=Path, default=None, help="Override the embed cache path.")
    parser.add_argument("--pool-path", type=Path, default=None, help="Override pool.jsonl path.")
    return parser


def _resolve_out_dir(args: argparse.Namespace, base_dir: Path) -> Path:
    if args.out is not None:
        return args.out
    if args.new_version:
        return base_dir / args.new_version
    return base_dir


def main(argv: list[str] | None = None) -> int:
    args = _build_arg_parser().parse_args(argv)
    if args.version == "v2":
        return _main_v2(args, argv)
    if args.k_eval is None:
        args.k_eval = DEFAULT_K_EVAL

    base_dir = replay_dir(args.version)
    clone_dir: Path = args.clone_dir or (shared_dir() / "vault-clone")
    config_path: Path = args.config or (base_dir.parent / "replay_config.json")
    db_path: Path = args.db_path or (shared_dir() / DEFAULT_SNAPSHOT_DB_FILENAME)
    cache_path: Path = args.embed_cache_path or (shared_dir() / DEFAULT_EMBED_CACHE_FILENAME)
    pool_path: Path = args.pool_path or (base_dir / "pool.jsonl")
    out_dir = _resolve_out_dir(args, base_dir)

    if args.check:
        problems = check_pairs(out_dir, pool_path=pool_path, k_eval=args.k_eval)
        if problems:
            for problem in problems:
                print(f"STOP: {problem}")
            return 1
        print("OK")
        return 0

    pairs_path = out_dir / PAIRS_FILENAME
    hash_path = out_dir / PAIRS_HASH_FILENAME
    if pairs_path.exists() or hash_path.exists():
        print(
            f"STOP: {out_dir} 下已存在 {PAIRS_FILENAME} / {PAIRS_HASH_FILENAME}（已冻结）。"
            "要重新生成，必须加 --new-version <label> 写到一个新目录（或改 --out）。"
        )
        return 1

    embed_settings = load_embedding_config()
    if not (embed_settings.base_url and embed_settings.model):
        print(
            "STOP: KS_RELATION_EMBED_BASE_URL / KS_RELATION_EMBED_MODEL 未配置。"
            "先 `set -a; source backend/.env; set +a` 再运行。"
        )
        return 1

    pool = [entry for entry in read_jsonl(pool_path, PoolEntry) if isinstance(entry, PoolEntry)]
    exclude_dirs = _load_exclude_dirs(config_path)
    dataset_version = f"replay-{args.version}"

    run_id = new_run_id("pairs")
    run_dir = base_dir / "runs" / run_id
    ledger = Ledger(run_dir / "ledger.jsonl")

    manifest = start_manifest(
        run_id,
        argv=sys.argv[1:] if argv is None else list(argv),
        inputs=[pool_path, config_path],
        config={
            "version": args.version,
            "out_dir": str(out_dir),
            "k_recall": args.k_recall,
            "k_eval": args.k_eval,
            "embed_provider": embed_settings.provider,
            "embed_model": embed_settings.model,
            "dataset_version": dataset_version,
        },
    )

    original_head = _run_git(clone_dir, "rev-parse", "HEAD").strip()
    cache = EmbedCache(cache_path)
    try:
        embedder = CachedEmbedder(embed_settings, cache, ledger, run_id)
        pairs = build_pairs(
            pool,
            clone=clone_dir,
            db=db_path,
            embedder=embedder,
            embed_cache=cache,
            embed_model=embed_settings.model,
            exclude_dirs=exclude_dirs,
            dataset_version=dataset_version,
            k_recall=args.k_recall,
            k_eval=args.k_eval,
        )
    finally:
        cache.close()
        checkout(clone_dir, original_head)

    out_dir.mkdir(parents=True, exist_ok=True)
    append_jsonl(pairs_path, pairs)

    pairs_hash = sha256_file(pairs_path)
    hash_path.write_text(f"{pairs_hash}  {PAIRS_FILENAME}\n", encoding="utf-8")

    report_path = out_dir / PAIRS_REPORT_FILENAME
    report_path.write_text(
        _render_report(run_id=run_id, pairs=pairs, pool=pool, k_eval=args.k_eval), encoding="utf-8"
    )

    manifest_path = run_dir / "manifest.json"
    finish_manifest(manifest, outputs=[pairs_path, hash_path, report_path], write_to=manifest_path)

    dev_count = sum(1 for pair in pairs if pair.split == "dev")
    test_count = sum(1 for pair in pairs if pair.split == "test")
    print(f"总对数: {len(pairs)} (dev={dev_count}, test={test_count})")
    print(f"写入: {pairs_path}")
    print(f"写入: {hash_path}")
    print(f"写入: {report_path}")
    print(f"写入: {manifest_path}")
    print(f"账本: {run_dir / 'ledger.jsonl'}")
    return 0


def _main_v2(args: argparse.Namespace, argv: list[str] | None) -> int:
    """``--version v2``: section pairs (T13). Same path conventions as v1."""
    started = time.monotonic()
    k_eval: int = args.k_eval if args.k_eval is not None else DEFAULT_K_EVAL_V2

    base_dir = replay_dir(args.version)
    clone_dir: Path = args.clone_dir or (shared_dir() / "vault-clone")
    config_path: Path = args.config or (base_dir.parent / "replay_config.json")
    db_path: Path = args.db_path or (shared_dir() / DEFAULT_SNAPSHOT_DB_FILENAME)
    cache_path: Path = args.embed_cache_path or (shared_dir() / DEFAULT_EMBED_CACHE_FILENAME)
    pool_path: Path = args.pool_path or (base_dir / "pool.jsonl")
    out_dir = _resolve_out_dir(args, base_dir)
    dataset_version = f"replay-{args.version}"

    if args.check:
        problems = check_pairs_v2(out_dir, pool_path=pool_path, k_eval=k_eval, dataset_version=dataset_version)
        if problems:
            for problem in problems:
                print(f"STOP: {problem}")
            return 1
        print("OK")
        return 0

    pairs_path = out_dir / PAIRS_FILENAME
    hash_path = out_dir / PAIRS_HASH_FILENAME
    if pairs_path.exists() or hash_path.exists():
        print(
            f"STOP: {out_dir} 下已存在 {PAIRS_FILENAME} / {PAIRS_HASH_FILENAME}（已冻结）。"
            "要重新生成，必须加 --new-version <label> 写到一个新目录（或改 --out）。"
        )
        return 1

    embed_settings = load_embedding_config()
    if not (embed_settings.base_url and embed_settings.model):
        print(
            "STOP: KS_RELATION_EMBED_BASE_URL / KS_RELATION_EMBED_MODEL 未配置。"
            "先 `set -a; source backend/.env; set +a` 再运行。"
        )
        return 1

    pool = [entry for entry in read_jsonl(pool_path, PoolEntry) if isinstance(entry, PoolEntry)]
    exclude_dirs = _load_exclude_dirs(config_path)

    run_id = new_run_id("pairs")
    run_dir = base_dir / "runs" / run_id
    ledger = Ledger(run_dir / "ledger.jsonl")

    manifest = start_manifest(
        run_id,
        argv=sys.argv[1:] if argv is None else list(argv),
        inputs=[pool_path, config_path],
        config={
            "version": args.version,
            "out_dir": str(out_dir),
            "k_recall": args.k_recall,
            "k_eval": k_eval,
            "max_per_note": MAX_CANDIDATES_PER_OLD_NOTE,
            "max_new_sections_per_note": MAX_NEW_SECTIONS_PER_NOTE,
            "min_new_section_body_chars": MIN_NEW_SECTION_BODY_CHARS,
            "min_candidate_body_chars": MIN_CANDIDATE_BODY_CHARS,
            "section_max_chars": V2_SECTION_MAX_CHARS,
            "seed": args.seed,
            "embed_provider": embed_settings.provider,
            "embed_model": embed_settings.model,
            "dataset_version": dataset_version,
        },
    )

    original_head = _run_git(clone_dir, "rev-parse", "HEAD").strip()
    cache = EmbedCache(cache_path)
    try:
        embedder = CachedEmbedder(embed_settings, cache, ledger, run_id)
        result = build_pairs_v2(
            pool,
            clone=clone_dir,
            db=db_path,
            embedder=embedder,
            embed_cache=cache,
            embed_model=embed_settings.model,
            exclude_dirs=exclude_dirs,
            dataset_version=dataset_version,
            k_recall=args.k_recall,
            k_eval=k_eval,
            seed=args.seed,
        )
    finally:
        cache.close()
        checkout(clone_dir, original_head)

    out_dir.mkdir(parents=True, exist_ok=True)
    append_jsonl(pairs_path, result.pairs)
    pairs_hash = sha256_file(pairs_path)
    hash_path.write_text(f"{pairs_hash}  {PAIRS_FILENAME}\n", encoding="utf-8")

    stats_path = out_dir / PAIRS_STATS_FILENAME
    stats_path.write_text(
        json.dumps(pairs_stats_v2(result), indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )

    ledger_records = ledger.records()
    report_path = out_dir / PAIRS_REPORT_FILENAME
    report_path.write_text(
        _render_report_v2(
            run_id=run_id,
            result=result,
            k_eval=k_eval,
            seed=args.seed,
            elapsed_s=time.monotonic() - started,
            ledger_rows=len(ledger_records),
            ledger_new_note_rows=sum(1 for record in ledger_records if record.new_note_key),
        ),
        encoding="utf-8",
    )

    manifest_path = run_dir / "manifest.json"
    finish_manifest(manifest, outputs=[pairs_path, hash_path, report_path, stats_path], write_to=manifest_path)

    dev_count = sum(1 for pair in result.pairs if pair.split == "dev")
    test_count = sum(1 for pair in result.pairs if pair.split == "test")
    print(
        f"总对数: {len(result.pairs)} (dev={dev_count}, test={test_count})；新章节数: {len(result.sections)}"
    )
    print(f"pairs.sha256: {pairs_hash}")
    print(f"写入: {pairs_path}")
    print(f"写入: {hash_path}")
    print(f"写入: {report_path}")
    print(f"写入: {stats_path}")
    print(f"写入: {manifest_path}")
    print(f"账本: {run_dir / 'ledger.jsonl'}（{len(ledger_records)} 行）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
