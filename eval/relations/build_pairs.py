"""T06 CLI: walk the replay pool, recall + freeze candidate pairs.

    build_pairs.py [--version v1] [--out DIR] [--new-version LABEL]
                   [--k-recall 10] [--k-eval 5]
    build_pairs.py --check [--out DIR] [--version v1]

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

The replay clone (``shared_dir()/vault-clone``) is a shared resource: this
script records whatever commit it had checked out *before* it touched
anything, and always restores that in a ``finally`` block, even on error.
"""
from __future__ import annotations

import argparse
import hashlib
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from typing import Any, Sequence

ROOT_DIR = Path(__file__).resolve().parents[2]
BACKEND_DIR = ROOT_DIR / "backend"
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.indexing.parser import FRONTMATTER_RE, parse_markdown_note  # noqa: E402
from app.relations.candidates import recall  # noqa: E402
from app.relations.contracts import CandidatePair, NoteVersion  # noqa: E402
from app.relations.jsonl import append_jsonl, read_jsonl  # noqa: E402
from app.relations.ledger import Ledger  # noqa: E402
from app.relations.manifest import finish_manifest, new_run_id, sha256_file, start_manifest  # noqa: E402
from app.relations.materials import build_materials  # noqa: E402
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
    parser.add_argument("--k-eval", type=int, default=DEFAULT_K_EVAL, help="Keep top-N as pairs (default: 5).")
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


if __name__ == "__main__":
    raise SystemExit(main())
