"""E4c 判断缓存在真实修改历史上能命中多少：沿库的 git 历史，给“入库后又被改过”的笔记的每个版本照线上的做法造一遍
初判的请求，只算哈希，数相邻两版之间逐字相同的请求（缓存会命中）和没命中的原因。不调对话模型；向量模型照常走
`CachedEmbedder` 和它的缓存（免费）。只打印计数。

    backend/.venv/bin/python eval/relations/cache_history.py --repo <库的 git 仓库的一份副本> --work <工作目录> \\
        [--since 2026-06-01] [--config <回放配置>] [--window-days 7] [--max-versions 10] [--max-notes N] \\
        [--embed-cache <向量缓存文件>]

做法（卡：.handover/modules/relation/tasks/E4c-真实修改历史上的命中率.md）：

1. 选笔记和版本：谱系用 `timeline.build_lineage`；“入库后又被改过”和 `history_stats.py` 同一个数法（单篇或小批新增、
   不在排除目录里、`--since` 按新增时间不早于那天 0 点 UTC；“改”= 内容 blob 和上一个版本不同，纯改名不算）。每篇的
   版本 = 新增的那一版 + 新增后 `--window-days` 天内（含端点）每一次内容变化之后的那一版，按时间排，`--max-versions`
   只留前几个；相邻两版成一对。`--max-notes` 按新增时间取前几篇。
2. 造请求：按提交在主线上的先后逐个提交 `snapshot.checkout` → 增量 `snapshot.sync_index`（同一个索引库一直往前走），
   再对落在这个提交上的每个版本照 `app.writeback.analyze._Run._recall` 造章节对：新笔记就是检出的那个文件（在库里也在
   索引里、不当自己的候选），`eligible_sections` 的前 `DEFAULT_MAX_SECTIONS_PER_NOTE` 节，`build_section_recall_context`
   一个版本建一次，每节 `recall_sections(...)[:DEFAULT_K_EVAL_V2]`，候选从磁盘读（路径不规范、读不出来的丢掉，同线上），
   `build_materials_v2`。一节有至少一个候选就是一条初判请求：用户消息是 `single_call.build_user_message_v2(这一节的
   章节对, recall_reason_format(版本号))`，系统消息是这个版本号的提示词文件。
3. 两种格式各算一遍：`b_v3`（稳定格式，召回原因只写被哪几路召回）和 `b_v2`（旧格式，带名次和分数）；同一批章节对、
   同一份材料。请求的哈希 = sha256(版本号 + 系统消息 + 用户消息)。
4. 命中：后一版的一条请求的哈希等于前一版任意一条请求的哈希（按内容比，不按位置）。没命中的原因（只对稳定格式）按
   顺序记在最先成立的一条：新章节 / 正文变了 / 目录变了 / 候选不是同一批 / 候选顺序变了 / 其余。

卡里没写、这里补定的：
- “入库时间”：新笔记和候选都用谱系里第一次入库的时间（卡 1 节）。候选的谱系按提交时间解析（`snapshot.path_index_at`，
  和 `build_pairs_v2` 同一个做法）；在谱系里找不到的候选和线上读不了的候选一样丢掉、计数。
- 索引的排除目录照线上（`analyze.live_exclude_dirs`）：回放配置的 `exclude_dirs` 加上这一版的库里所有以 `.` 开头的
  目录名。线上不分析以 `.` 开头的目录里的笔记（`check_note_path`），所以待过这种目录的笔记不选，单独报篇数。
- 章节的“同一个”：标题路径相同，一篇里有几个标题路径相同的章节时再按第几个区分（新笔记和候选章节都这样认）；
  候选章节还要属于同一篇笔记（谱系编号，改名不变）。“候选的集合”按这个认法比，候选内容变了不算集合变。
- 前一版里同一节没有请求（那时没有候选，或者排在 20 节之外）、正文和目录又都没变的，记在“候选不是同一批”
  （前一版是空的一批）。
- “正文变了”比的是章节全文（不是截到 1500 字之后的）；“目录”是 `materials._note_outline`（标题 + 前 20 个小标题，
  请求里的“所属笔记目录”就是它）。
- 第 6 类在总数之外再分三小类报：候选的内容或元数据变了 / 新笔记自己的元数据（路径、文件夹、标签、别名）变了 /
  召回的通道变了（按这个顺序记在最先成立的一个上）。
- 按笔记算的命中率：一篇笔记所有“后一版”的请求里命中的占比；后一版一条请求都没有的笔记不进中位数，单独报篇数。
- 接着跑：每算完一个版本就往明细追加一行并落盘；同一个 `--work` 再跑时，(笔记编号, 提交) 已经在明细里的版本不重算。
  `--work` 里记着仓库 HEAD、排除目录、向量模型、提示词和召回参数，再跑时任何一项变了就拒绝（明细会混）。同步索引到
  一半被打断时索引库作废、下次从头建（向量都在缓存里，不用重算）；写了一半的最后一行明细丢掉重算。
- `--repo` 必须是 git 仓库的顶层、工作区干净（含没跟踪的文件），也不能有被 .gitignore 忽略、又会被同步进索引的 .md
  （它们不随历史变，会混进每个版本的库）。结束（含出错、Ctrl-C）时切回原来的分支（或提交）。
- 出错时只打印异常的类名（异常消息里可能有笔记的路径），退出码 1；已算完的版本留在明细里。

隐私：打印的只有计数、比例、提交短号、代码版本和 `--work` 的位置；明细里只有不透明的笔记编号（谱系的 note_key）、
版本序号、提交短号、哈希和计数。`--work` 里的索引库、向量缓存有原文，调用方要把 `--work` 指到 `data/private/` 下。
"""
from __future__ import annotations

import argparse
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import importlib.util
from itertools import groupby
import json
import os
from pathlib import Path
import sqlite3
import statistics
import subprocess
import sys
import time
from typing import Any

ROOT_DIR = Path(__file__).resolve().parents[2]
BACKEND_DIR = ROOT_DIR / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.path_semantics import PathContractError, resolve_vault_relative  # noqa: E402
from app.relations.candidates import (  # noqa: E402
    build_section_recall_context,
    parse_new_note_stable,
    recall_sections,
    section_ref_from_v2,
)
from app.relations.contracts import CandidatePair, NoteVersion  # noqa: E402
from app.relations.judges.single_call import (  # noqa: E402
    PROMPT_PATHS,
    _load_prompt,
    build_user_message_v2,
    recall_reason_format,
)
from app.relations.ledger import Ledger  # noqa: E402
from app.relations.live_inputs import (  # noqa: E402
    DEFAULT_K_EVAL_V2,
    DEFAULT_K_RECALL,
    MAX_CANDIDATES_PER_OLD_NOTE,
    MIN_CANDIDATE_BODY_CHARS,
    candidate_section_ref,
    eligible_sections,
    note_version_from_raw,
)
from app.relations.materials import _note_outline, build_materials_v2  # noqa: E402
from app.relations.snapshot import (  # noqa: E402
    DEFAULT_EMBED_CACHE_FILENAME,
    CachedEmbedder,
    EmbedCache,
    _is_excluded,
    checkout,
    load_embedding_config,
    path_index_at,
    sync_index,
)
from app.relations.timeline import (  # noqa: E402
    NoteLineage,
    NoteVersionRef,
    _excluded_by_dir,
    _has_dot_prefixed_dir,
    _lineage_paths,
    build_lineage,
)

# 线上分析的常量和小工具，只导入不改：每篇章节上限、线上章节对的三个标签、索引和账本的文件名、排除目录的算法、
# 解析新笔记时的落点（`_parse_root`）、索引里的笔记路径、候选路径是否规范。
from app.writeback.analyze import (  # noqa: E402
    DEFAULT_MAX_SECTIONS_PER_NOTE,
    ENV_EXCLUDE_DIRS,
    INDEX_DB_FILENAME,
    LEDGER_FILENAME,
    LIVE_DATASET_VERSION,
    LIVE_SOURCE,
    LIVE_SPLIT,
    _indexed_note_paths,
    _parse_root,
    is_canonical_vault_path,
    live_exclude_dirs,
)
from app.writeback.fingerprint import read_note_text  # noqa: E402
from app.writeback.jobs import git_code_version  # noqa: E402


def _load_sibling(module_name: str, filename: str) -> Any:
    """按文件路径载入 `eval/relations` 下的另一个脚本（不是包）；先登记进 `sys.modules`（它们用了 dataclass）。"""
    path = Path(__file__).resolve().parent / filename
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"unable to load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


_history_stats = _load_sibling("relations_history_stats_for_cache_history", "history_stats.py")
_link_rules_report = _load_sibling("relations_link_rules_report_for_cache_history", "link_rules_report.py")
load_exclude_dirs = _history_stats._load_exclude_dirs  # 回放配置的 exclude_dirs，读法同 history_stats.py
git_worktree_dirty = _link_rules_report.git_worktree_dirty  # 工作区有没有未提交的改动（含没跟踪的文件）

# ---------------------------------------------------------------- 常量

STABLE_FORMAT = "b_v3"  # 召回原因只写通道（线上现在用的）
OLD_FORMAT = "b_v2"  # 召回原因带名次和分数
FORMATS = (STABLE_FORMAT, OLD_FORMAT)

DEFAULT_WINDOW_DAYS = 7
DEFAULT_MAX_VERSIONS = 10
DETAILS_FILENAME = "cache_history.jsonl"
META_FILENAME = "cache_history_meta.json"
INDEX_STATE_FILENAME = "index_state.json"
DETAILS_FORMAT = 1
PART_HASH_CHARS = 16
COMMIT_CHARS = 12

REASON_NEW_SECTION = "new_section"
REASON_BODY = "body_changed"
REASON_OUTLINE = "outline_changed"
REASON_CANDIDATE_SET = "candidate_set_changed"
REASON_CANDIDATE_ORDER = "candidate_order_changed"
REASON_OTHER = "other"
REASONS = (REASON_NEW_SECTION, REASON_BODY, REASON_OUTLINE, REASON_CANDIDATE_SET, REASON_CANDIDATE_ORDER, REASON_OTHER)
REASON_LABELS = {
    REASON_NEW_SECTION: "这个章节是新的（前一版里没有同一个标题路径的章节）",
    REASON_BODY: "章节正文变了",
    REASON_OUTLINE: "正文没变，整篇的目录变了",
    REASON_CANDIDATE_SET: "正文和目录都没变，候选不是同一批（候选章节的集合变了）",
    REASON_CANDIDATE_ORDER: "候选是同一批，只是顺序变了",
    REASON_OTHER: "候选的内容或元数据变了（其余的全归这里）",
}
OTHER_CANDIDATE = "candidate_content"
OTHER_NEW_META = "new_note_meta"
OTHER_CHANNELS = "channels"
OTHER_UNEXPLAINED = "unexplained"


# ---------------------------------------------------------------- 选笔记和版本


@dataclass(frozen=True)
class SelectedNote:
    lineage: NoteLineage
    versions: tuple[NoteVersionRef, ...]  # 按时间排，已截到 --max-versions
    cut: int  # 被 --max-versions 截掉的版本数


@dataclass(frozen=True)
class Selection:
    edited: int  # 窗口内又改过的笔记（和 history_stats 同一个数法，含待过以 . 开头的目录的）
    dot_dir: int  # 其中待过以 . 开头的目录、线上不分析的
    notes: tuple[SelectedNote, ...]  # 这次要算的（--max-notes 之后）


def window_versions(lineage: NoteLineage, window: timedelta) -> list[NoteVersionRef]:
    """新增的那一版 + 新增后 `window` 内（含端点）每一次内容变化之后的那一版。

    “内容变化”和 `history_stats.content_edit_times` 同一个判法（blob 和紧挨着的上一个版本不同；纯改名不算，改名
    同时改了内容的算）；那个函数只给时间，这里要版本本身。"""
    if not lineage.versions:
        return []
    versions = [lineage.versions[0]]
    previous = lineage.versions[0].blob
    for version in lineage.versions[1:]:
        if version.blob != previous and version.time - lineage.first_add_time <= window:
            versions.append(version)
        previous = version.blob
    return versions


def select_notes(
    lineages: Mapping[str, NoteLineage],
    *,
    exclude_dirs: Sequence[str],
    since: datetime | None,
    window: timedelta,
    max_versions: int,
    max_notes: int | None,
) -> Selection:
    kept = [note for note in lineages.values() if not _excluded_by_dir(_lineage_paths(note), exclude_dirs)]
    if since is not None:
        kept = [note for note in kept if note.first_add_time >= since]
    edited: list[tuple[NoteLineage, list[NoteVersionRef]]] = []
    for note in kept:
        if note.bulk_import:
            continue
        versions = window_versions(note, window)
        if len(versions) >= 2:
            edited.append((note, versions))
    reachable = [(note, versions) for note, versions in edited if not _has_dot_prefixed_dir(_lineage_paths(note))]
    reachable.sort(key=lambda item: (item[0].first_add_time, item[0].note_key))
    taken = reachable if max_notes is None else reachable[:max_notes]
    return Selection(
        edited=len(edited),
        dot_dir=len(edited) - len(reachable),
        notes=tuple(
            SelectedNote(
                lineage=note, versions=tuple(versions[:max_versions]), cut=max(0, len(versions) - max_versions)
            )
            for note, versions in taken
        ),
    )


# ---------------------------------------------------------------- 哈希


def _h(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:PART_HASH_CHARS]


def _hj(value: object) -> str:
    return _h(json.dumps(value, ensure_ascii=False, sort_keys=True))


def request_hash(prompt_version: str, system_prompt: str, user_message: str) -> str:
    """一条初判请求的键：sha256(版本号 + 系统消息 + 用户消息)，逐字。"""
    payload = json.dumps(
        {
            "prompt_version": prompt_version,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_message},
            ],
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _occurrence_keys(heading_paths: Sequence[str], owner: str = "") -> list[str]:
    """每个章节的“认法”：(所属笔记, 标题路径, 同一篇里第几个这个标题路径) 的哈希，按文档顺序。"""
    seen: Counter[str] = Counter()
    keys: list[str] = []
    for heading_path in heading_paths:
        keys.append(_hj([owner, heading_path, seen[heading_path]]))
        seen[heading_path] += 1
    return keys


def _candidate_section_keys(db: Path, note_path: str, note_key: str) -> dict[str, str]:
    """索引里一篇笔记的每个章节 → 它的认法（section_id → 键）。"""
    connection = sqlite3.connect(db)
    try:
        rows = connection.execute(
            "SELECT s.section_id, COALESCE(s.heading_path, '') FROM section_v2 AS s "
            "JOIN note AS n ON n.note_id = s.note_id WHERE n.path = ? ORDER BY s.section_ordinal;",
            (note_path,),
        ).fetchall()
    finally:
        connection.close()
    keys = _occurrence_keys([row[1] for row in rows], owner=note_key)
    return {row[0]: key for row, key in zip(rows, keys)}


def _note_meta(note: NoteVersion) -> list[object]:
    """请求里一篇笔记的元数据行（标题以外的标题在目录里）。"""
    return [note.title, note.path, note.folder, note.first_add_time.isoformat(), note.tags, note.aliases]


# ---------------------------------------------------------------- 一个版本的请求


def _candidate_note(
    worktree: Path, path: str, path_index: Mapping[str, str], lineages: Mapping[str, NoteLineage]
) -> NoteVersion | None:
    """同 `analyze._Run._candidate_note`：路径不规范、出了库目录、读不出来的返回 None；另外谱系里找不到的也是 None。
    “入库时间”用谱系里第一次入库的时间。"""
    if not is_canonical_vault_path(path, vault_dir=worktree):
        return None
    note_key = path_index.get(path)
    if note_key is None:
        return None
    try:
        raw_text = read_note_text(resolve_vault_relative(path, vault_root=worktree))
    except (PathContractError, OSError, ValueError):
        return None
    return note_version_from_raw(
        note_key=note_key, path=path, commit="", first_add_time=lineages[note_key].first_add_time, raw_text=raw_text
    )


def build_version_record(
    *,
    worktree: Path,
    db: Path,
    lineages: Mapping[str, NoteLineage],
    path_index: Mapping[str, str],
    note: SelectedNote,
    index: int,
    embedder: CachedEmbedder,
    cache: EmbedCache,
    embed_model: str,
    system_prompts: Mapping[str, str],
) -> dict[str, Any]:
    """库已经检出到这个版本的提交、索引已经同步：照线上造这一版的初判请求，返回明细的一行（只有编号、哈希、计数）。"""
    lineage = note.lineage
    version = note.versions[index]
    new_note = note_version_from_raw(
        note_key=lineage.note_key,
        path=version.path,
        commit="",
        first_add_time=lineage.first_add_time,
        raw_text=read_note_text(worktree / version.path),
    )
    parsed = parse_new_note_stable(new_note)
    sections = parsed.sections_v2
    section_keys = _occurrence_keys([section.heading_path or "" for section in sections])
    key_by_section_id = {section.section_id: key for section, key in zip(sections, section_keys)}
    eligible = eligible_sections(sections)
    picked = eligible[:DEFAULT_MAX_SECTIONS_PER_NOTE]

    indexed = _indexed_note_paths(db)
    if new_note.path not in indexed:
        raise ValueError("cache_history: the new note is not in the synced index")
    lineage_index = {path: path for path in indexed}  # 同线上：路径就是标识
    context = (
        build_section_recall_context(
            db, new_note, cache=cache, model=embed_model, min_candidate_body_chars=MIN_CANDIDATE_BODY_CHARS
        )
        if picked
        else None
    )

    candidate_notes: dict[str, NoteVersion | None] = {}
    candidate_keys: dict[str, dict[str, str]] = {}
    dropped = 0
    requests: list[dict[str, Any]] = []
    for section in picked:
        new_section = section_ref_from_v2(section)
        hits = recall_sections(
            db,
            new_section,
            new_note,
            lineage_index=lineage_index,
            k=DEFAULT_K_RECALL,
            max_per_note=MAX_CANDIDATES_PER_OLD_NOTE,
            embed_cache=cache,
            embed_model=embed_model,
            embedder=embedder,
            min_candidate_body_chars=MIN_CANDIDATE_BODY_CHARS,
            context=context,
        )[:DEFAULT_K_EVAL_V2]
        pairs: list[CandidatePair] = []
        cands: list[str] = []
        for number, hit in enumerate(hits):
            candidate_section, note_path = candidate_section_ref(db, hit.section_id)
            if note_path != hit.note_key:
                raise ValueError("cache_history: a recalled section does not belong to its candidate note")
            if note_path not in candidate_notes:
                candidate_notes[note_path] = _candidate_note(worktree, note_path, path_index, lineages)
            candidate = candidate_notes[note_path]
            if candidate is None:
                dropped += 1
                continue
            if note_path not in candidate_keys:
                candidate_keys[note_path] = _candidate_section_keys(db, note_path, candidate.note_key)
            pairs.append(
                CandidatePair(
                    pair_id=f"p_{index}_{len(requests)}_{number}",  # 不进判断器的输入
                    dataset_version=LIVE_DATASET_VERSION,
                    source=LIVE_SOURCE,
                    split=LIVE_SPLIT,
                    snapshot_commit="",
                    new_note=new_note,
                    candidate=candidate,
                    new_section=new_section,
                    candidate_section=candidate_section,
                    recall=hit.recall,
                    materials=build_materials_v2(new_note, new_section, candidate, candidate_section),
                )
            )
            cands.append(candidate_keys[note_path][candidate_section.section_id])
        if not pairs:
            continue  # 这一节没有候选：线上不发请求
        request: dict[str, Any] = {"key": key_by_section_id[section.section_id], "cands": cands}
        for prompt_version in FORMATS:
            user_message = build_user_message_v2(pairs, recall_reason_format(prompt_version))
            request[prompt_version] = request_hash(prompt_version, system_prompts[prompt_version], user_message)
        request["cand_body"] = _hj(
            [
                [
                    *_note_meta(pair.candidate),
                    pair.materials.candidate_summary,
                    pair.materials.candidate_segments[0].heading_path,
                    pair.materials.candidate_segments[0].text,
                    pair.candidate_section.char_count if pair.candidate_section is not None else None,
                ]
                for pair in pairs
            ]
        )
        request["channels"] = _hj([[hit.channel for hit in pair.recall.channels] for pair in pairs])
        requests.append(request)

    return {
        "note": lineage.note_key,
        "version": index,
        "commit": version.commit[:COMMIT_CHARS],
        "meta": _hj(_note_meta(new_note)[1:]),  # 标题在目录里，不重复算
        "outline": _h(_note_outline(new_note)),
        "sections": [[key, _h(section.text)] for key, section in zip(section_keys, sections)],
        "eligible": len(eligible),
        "over_limit": len(eligible) - len(picked),
        "dropped": dropped,
        "requests": requests,
    }


# ---------------------------------------------------------------- 仓库和工作目录


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, encoding="utf-8", check=True
    ).stdout


@dataclass(frozen=True)
class Head:
    commit: str
    branch: str | None


def current_head(repo: Path) -> Head:
    commit = _git(repo, "rev-parse", "HEAD").strip()
    result = subprocess.run(
        ["git", "-C", str(repo), "symbolic-ref", "-q", "--short", "HEAD"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    branch = result.stdout.strip() if result.returncode == 0 else ""
    return Head(commit=commit, branch=branch or None)


def restore_head(repo: Path, head: Head) -> None:
    if head.branch is not None:
        _git(repo, "checkout", "-q", head.branch, "--")
    else:
        checkout(repo, head.commit)


def _is_repo_toplevel(repo: Path) -> bool:
    try:
        top = _git(repo, "rev-parse", "--show-toplevel").strip()
    except (OSError, subprocess.CalledProcessError):
        return False
    return Path(top).resolve() == repo.resolve()


def _index_exclude_dirs(worktree: Path, config_excludes: Sequence[str]) -> list[str]:
    """同线上：配置的排除目录名 + 库里所有以 `.` 开头的目录名。"""
    return live_exclude_dirs(worktree, {ENV_EXCLUDE_DIRS: ",".join(config_excludes)})


def stray_markdown_count(repo: Path, config_excludes: Sequence[str]) -> int:
    """被 .gitignore 忽略、又会被同步进索引的 .md 个数（没跟踪也没忽略的，工作区检查已经算“不干净”）。"""
    output = _git(repo, "ls-files", "-z", "--others", "--ignored", "--exclude-standard", "--", "*.md")
    exclude = _index_exclude_dirs(repo, config_excludes)
    return sum(
        1 for rel in output.split("\0") if rel and not _is_excluded(repo / rel, worktree=repo, exclude_dirs=exclude)
    )


def _first_parent_order(repo: Path) -> dict[str, int]:
    """主线（只走第一个父提交）上每个提交的先后位置；谱系里的版本都在主线上。"""
    commits = _git(repo, "rev-list", "--first-parent", "--reverse", "HEAD").split()
    return {commit: position for position, commit in enumerate(commits)}


def _write_json_atomic(path: Path, value: object) -> None:
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(json.dumps(value, ensure_ascii=False, sort_keys=True), encoding="utf-8")
    os.replace(temp, path)


def run_meta(
    *, head: Head, config_excludes: Sequence[str], embed_model: str, system_prompts: Mapping[str, str]
) -> dict[str, Any]:
    """决定请求内容的那些东西；同一个 --work 再跑时必须都一样。"""
    return {
        "format": DETAILS_FORMAT,
        "repo_head": head.commit,
        "exclude_dirs": _hj(sorted(config_excludes)),
        "embed_model": embed_model,
        "prompts": {name: _h(system_prompts[name]) for name in FORMATS},
        "recall": [
            DEFAULT_MAX_SECTIONS_PER_NOTE,
            DEFAULT_K_RECALL,
            DEFAULT_K_EVAL_V2,
            MAX_CANDIDATES_PER_OLD_NOTE,
            MIN_CANDIDATE_BODY_CHARS,
        ],
    }


def check_meta(work: Path, meta: Mapping[str, Any]) -> list[str]:
    """`--work` 是新的就记下 `meta`，返回 []；已有的和这次不一样时返回不一样的项名。"""
    path = work / META_FILENAME
    if not path.exists():
        if (work / DETAILS_FILENAME).exists():
            return ["meta_missing"]
        _write_json_atomic(path, meta)
        return []
    recorded = json.loads(path.read_text(encoding="utf-8"))
    return [name for name in meta if recorded.get(name) != meta[name]]


def read_records(path: Path) -> dict[tuple[str, str], dict[str, Any]]:
    """明细 → {(笔记编号, 提交短号): 那一行}。最后一行写了一半（没有换行结尾）时把它截掉。"""
    if not path.exists():
        return {}
    data = path.read_bytes()
    complete, newline, partial = data.rpartition(b"\n")
    if partial:
        with path.open("r+b") as handle:
            handle.truncate(len(complete) + len(newline))
    records: dict[tuple[str, str], dict[str, Any]] = {}
    for line in complete.split(b"\n"):
        if not line.strip():
            continue
        record = json.loads(line)
        records[(record["note"], record["commit"])] = record
    return records


def _reset_index_if_interrupted(work: Path, db: Path) -> None:
    """上次同步到一半被打断（状态不是 synced）就把索引库删掉，下次从头建。"""
    state_path = work / INDEX_STATE_FILENAME
    state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {}
    if state.get("status") == "synced":
        return
    for suffix in ("", "-wal", "-shm", "-journal"):
        Path(f"{db}{suffix}").unlink(missing_ok=True)


@dataclass
class ProcessStats:
    computed: int = 0
    reused: int = 0
    sync_seconds: float = 0.0
    build_seconds: float = 0.0


def process(
    *,
    repo: Path,
    work: Path,
    selection: Selection,
    lineages: Mapping[str, NoteLineage],
    commit_order: Mapping[str, int],
    embed_config,  # noqa: ANN001 - snapshot.EmbeddingConfig
    cache_path: Path,
    config_excludes: Sequence[str],
    system_prompts: Mapping[str, str],
    run_id: str,
    progress: bool = True,
) -> ProcessStats:
    """把还没算过的版本按提交在主线上的先后算完，每个版本一行追加进明细。调用方负责事后切回原来的 HEAD。"""
    details_path = work / DETAILS_FILENAME
    done = read_records(details_path)
    items = sorted(
        (
            (commit_order[version.commit], note.lineage.note_key, index, note, version)
            for note in selection.notes
            for index, version in enumerate(note.versions)
        ),
        key=lambda item: item[:3],
    )
    stats = ProcessStats()
    pending = [item for item in items if (item[1], item[4].commit[:COMMIT_CHARS]) not in done]
    stats.reused = len(items) - len(pending)
    if not pending:
        return stats

    db = work / INDEX_DB_FILENAME
    state_path = work / INDEX_STATE_FILENAME
    _reset_index_if_interrupted(work, db)
    cache = EmbedCache(cache_path)
    try:
        embedder = CachedEmbedder(embed_config, cache, Ledger(work / LEDGER_FILENAME), run_id)
        with _parse_root(work), details_path.open("a", encoding="utf-8") as out:
            for _position, group in groupby(pending, key=lambda item: item[0]):
                group_items = list(group)
                commit = group_items[0][4].commit
                started = time.monotonic()
                checkout(repo, commit)
                _write_json_atomic(state_path, {"status": "syncing", "commit": commit[:COMMIT_CHARS]})
                sync_index(db, repo, exclude_dirs=_index_exclude_dirs(repo, config_excludes), embedder=embedder)
                _write_json_atomic(state_path, {"status": "synced", "commit": commit[:COMMIT_CHARS]})
                path_index = path_index_at(lineages, group_items[0][4].time)
                synced = time.monotonic()
                stats.sync_seconds += synced - started
                for _order, _key, index, note, _version in group_items:
                    record = build_version_record(
                        worktree=repo,
                        db=db,
                        lineages=lineages,
                        path_index=path_index,
                        note=note,
                        index=index,
                        embedder=embedder,
                        cache=cache,
                        embed_model=embed_config.model,
                        system_prompts=system_prompts,
                    )
                    out.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
                    out.flush()
                    os.fsync(out.fileno())
                    stats.computed += 1
                    if progress:
                        print(
                            f"[cache_history] {stats.reused + stats.computed}/{len(items)} 个版本"
                            f"（提交 {commit[:COMMIT_CHARS]}）",
                            file=sys.stderr,
                            flush=True,
                        )
                stats.build_seconds += time.monotonic() - synced
    finally:
        cache.close()
    return stats


# ---------------------------------------------------------------- 汇总


def _miss_reason(
    request: Mapping[str, Any],
    *,
    previous: Mapping[str, Any],
    current: Mapping[str, Any],
    previous_sections: Mapping[str, str],
    current_sections: Mapping[str, str],
    previous_requests: Mapping[str, Mapping[str, Any]],
) -> tuple[str, str | None]:
    key = request["key"]
    if key not in previous_sections:
        return REASON_NEW_SECTION, None
    if previous_sections[key] != current_sections[key]:
        return REASON_BODY, None
    if previous["outline"] != current["outline"]:
        return REASON_OUTLINE, None
    previous_request = previous_requests.get(key)
    previous_cands = list(previous_request["cands"]) if previous_request is not None else []
    if sorted(previous_cands) != sorted(request["cands"]):
        return REASON_CANDIDATE_SET, None
    if previous_cands != list(request["cands"]):
        return REASON_CANDIDATE_ORDER, None
    assert previous_request is not None  # 一条请求至少一个候选，前一版没有请求时上面已经记成集合变了
    if previous_request["cand_body"] != request["cand_body"]:
        return REASON_OTHER, OTHER_CANDIDATE
    if previous["meta"] != current["meta"]:
        return REASON_OTHER, OTHER_NEW_META
    if previous_request["channels"] != request["channels"]:
        return REASON_OTHER, OTHER_CHANNELS
    return REASON_OTHER, OTHER_UNEXPLAINED


def summarize(selection: Selection, records: Mapping[tuple[str, str], Mapping[str, Any]]) -> dict[str, Any]:
    """纯函数：选出的版本 + 明细 → 计数。"""
    hits = {name: 0 for name in FORMATS}
    reasons = {name: 0 for name in REASONS}
    other = {name: 0 for name in (OTHER_CANDIDATE, OTHER_NEW_META, OTHER_CHANNELS, OTHER_UNEXPLAINED)}
    requests = dropped = over_limit = all_requests = 0
    note_rates: list[float] = []
    for note in selection.notes:
        chain = [records[(note.lineage.note_key, version.commit[:COMMIT_CHARS])] for version in note.versions]
        for record in chain:
            dropped += int(record["dropped"])
            over_limit += int(record["over_limit"])
            all_requests += len(record["requests"])
        note_requests = note_hits = 0
        for previous, current in zip(chain, chain[1:]):
            previous_hashes = {name: {request[name] for request in previous["requests"]} for name in FORMATS}
            previous_sections = {key: text for key, text in previous["sections"]}
            current_sections = {key: text for key, text in current["sections"]}
            previous_requests = {request["key"]: request for request in previous["requests"]}
            for request in current["requests"]:
                requests += 1
                note_requests += 1
                for name in FORMATS:
                    if request[name] in previous_hashes[name]:
                        hits[name] += 1
                if request[STABLE_FORMAT] in previous_hashes[STABLE_FORMAT]:
                    note_hits += 1
                    continue
                reason, other_kind = _miss_reason(
                    request,
                    previous=previous,
                    current=current,
                    previous_sections=previous_sections,
                    current_sections=current_sections,
                    previous_requests=previous_requests,
                )
                reasons[reason] += 1
                if other_kind is not None:
                    other[other_kind] += 1
        if note_requests:
            note_rates.append(note_hits / note_requests)
    return {
        "edited_notes": selection.edited,
        "dot_dir_notes": selection.dot_dir,
        "notes": len(selection.notes),
        "versions": sum(len(note.versions) for note in selection.notes),
        "version_pairs": sum(len(note.versions) - 1 for note in selection.notes),
        "versions_cut": sum(note.cut for note in selection.notes),
        "requests": requests,
        "hits": hits,
        "note_hit_rate_median": statistics.median(note_rates) if note_rates else None,
        "notes_with_requests": len(note_rates),
        "reasons": reasons,
        "other": other,
        "all_versions_requests": all_requests,
        "dropped_candidates": dropped,
        "sections_over_limit": over_limit,
    }


def _ratio(numerator: int, denominator: int) -> str:
    if denominator == 0:
        return f"{numerator} / 0（没有数）"
    return f"{numerator} / {denominator} = {numerator / denominator * 100:.2f}%"


def render(
    report: Mapping[str, Any],
    *,
    head: str,
    since: str | None,
    window_days: float,
    max_versions: int,
    max_notes: int | None,
    config_excludes: int,
) -> list[str]:
    median = report["note_hit_rate_median"]
    reasons = report["reasons"]
    other = report["other"]
    lines = [
        "E4c 判断缓存在修改历史上的命中率（只算初判的请求：查证的每一步、互链取舍的请求不在这个数里；不调对话模型）",
        f"仓库 HEAD：{head}；--since：{since or '没给（全部历史）'}；窗口：{window_days:g} 天；"
        f"每篇最多 {max_versions} 个版本；--max-notes：{max_notes if max_notes is not None else '没给（全部）'}",
        f"排除目录：回放配置里的 {config_excludes} 个" + ("" if config_excludes else "（没给 --config）")
        + "；索引另外排除每一版库里以 . 开头的目录（同线上）",
        f"入库后 {window_days:g} 天内又改过的笔记（单篇或小批新增、不在排除目录里）：{report['edited_notes']} 篇；"
        f"其中待过以 . 开头的目录、线上不分析的 {report['dot_dir_notes']} 篇不算；这次算 {report['notes']} 篇",
        f"版本：{report['versions']} 个（被 --max-versions 截掉 {report['versions_cut']} 个）；"
        f"版本对：{report['version_pairs']} 对",
        f"后一版的请求：{report['requests']} 条（所有版本的请求共 {report['all_versions_requests']} 条）",
        f"稳定格式（{STABLE_FORMAT}）命中：{_ratio(report['hits'][STABLE_FORMAT], report['requests'])}",
        f"旧格式（{OLD_FORMAT}）命中：{_ratio(report['hits'][OLD_FORMAT], report['requests'])}",
        "按笔记算的命中率中位数（稳定格式）："
        + ("没有数" if median is None else f"{median * 100:.2f}%")
        + f"（后一版有请求的笔记 {report['notes_with_requests']} 篇；一条都没有的 "
        f"{report['notes'] - report['notes_with_requests']} 篇不算）",
        "没命中的原因（稳定格式，记在最先成立的一条上）：",
    ]
    for number, name in enumerate(REASONS, start=1):
        lines.append(f"  {number}. {REASON_LABELS[name]}：{reasons[name]}")
    lines.append(
        f"     第 6 类里：候选的内容或元数据变了 {other[OTHER_CANDIDATE]}，新笔记自己的路径、文件夹、标签、别名变了 "
        f"{other[OTHER_NEW_META]}，召回的通道变了 {other[OTHER_CHANNELS]}"
        + (f"，说不出来的 {other[OTHER_UNEXPLAINED]}" if other[OTHER_UNEXPLAINED] else "")
    )
    lines.append(
        f"所有版本里：候选被丢掉 {report['dropped_candidates']} 个（路径不规范、读不出来、谱系里找不到）；"
        f"超过每篇 {DEFAULT_MAX_SECTIONS_PER_NOTE} 节上限、没造请求的章节 {report['sections_over_limit']} 个"
    )
    return lines


# ---------------------------------------------------------------- 命令行


def _since(value: str) -> datetime:
    try:
        return datetime.strptime(value, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("格式是 2026-06-01") from exc


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="cache_history.py",
        description=(
            "E4c：沿库的修改历史给“入库后又被改过”的笔记的每个版本照线上造初判的请求，只算哈希，数相邻两版之间"
            "逐字相同的请求和没命中的原因（不调对话模型；只打印计数）。"
        ),
    )
    parser.add_argument("--repo", type=Path, required=True, help="库的 git 仓库的一份副本（会被来回检出；结束时切回）。")
    parser.add_argument("--work", type=Path, required=True, help="工作目录：索引库、向量账本、明细；已有内容时接着跑。")
    parser.add_argument("--since", type=_since, default=None, help="只算新增时间不早于这天 0 点（UTC）的笔记，格式 2026-06-01。")
    parser.add_argument("--config", type=Path, default=None, help="回放配置（读 exclude_dirs）；不给就不排除目录。")
    parser.add_argument("--window-days", type=float, default=DEFAULT_WINDOW_DAYS, help="新增后多少天内的修改算数（默认 7）。")
    parser.add_argument("--max-versions", type=int, default=DEFAULT_MAX_VERSIONS, help="每篇最多取前几个版本（默认 10）。")
    parser.add_argument("--max-notes", type=int, default=None, help="只取前几篇（按新增时间；试跑用）。")
    parser.add_argument(
        "--embed-cache", type=Path, default=None, help="向量缓存文件（读写）；不给就在 --work 里新建一个。"
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_arg_parser().parse_args(argv)
    if args.window_days <= 0 or args.max_versions < 2 or (args.max_notes is not None and args.max_notes < 1):
        print("参数不对：--window-days 要大于 0，--max-versions 至少 2，--max-notes 至少 1。", file=sys.stderr)
        return 2
    repo: Path = args.repo.resolve()
    work: Path = args.work.resolve()
    embed_config = load_embedding_config()
    if not (embed_config.base_url and embed_config.model):
        print(
            "向量模型没有配置：设 KS_RELATION_EMBED_BASE_URL / KS_RELATION_EMBED_MODEL；"
            "先 `set -a; source backend/.env; set +a` 再运行。",
            file=sys.stderr,
        )
        return 2
    if not _is_repo_toplevel(repo):
        print("--repo 要是一个 git 仓库的顶层目录。", file=sys.stderr)
        return 2
    if git_worktree_dirty(repo) is not False:
        print("--repo 的工作区不干净（或拿不到状态），拒绝：这个脚本要来回检出，只对一份干净的副本跑。", file=sys.stderr)
        return 2
    config_excludes = load_exclude_dirs(args.config) if args.config else []
    stray = stray_markdown_count(repo, config_excludes)
    if stray:
        print(
            f"--repo 里有 {stray} 个被 .gitignore 忽略、又会被同步进索引的 .md 文件，拒绝：它们不随历史变，"
            "会混进每个版本的库。在副本里删掉再跑。",
            file=sys.stderr,
        )
        return 2

    head = current_head(repo)
    system_prompts = {name: _load_prompt(PROMPT_PATHS[name]) for name in FORMATS}
    work.mkdir(parents=True, exist_ok=True)
    meta = run_meta(
        head=head, config_excludes=config_excludes, embed_model=embed_config.model, system_prompts=system_prompts
    )
    changed = check_meta(work, meta)
    if changed:
        print(
            f"--work 里的明细是另一组条件算的（不一样的项：{', '.join(changed)}），拒绝接着跑；换一个新的 --work。"
            + (f"（上次被强行打断、没切回原来的提交？明细记的 HEAD 和现在的 {head.commit[:COMMIT_CHARS]} 不一样）"
               if "repo_head" in changed else ""),
            file=sys.stderr,
        )
        return 2

    window = timedelta(days=args.window_days)
    lineages = build_lineage(repo)
    commit_order = _first_parent_order(repo)
    selection = select_notes(
        lineages,
        exclude_dirs=config_excludes,
        since=args.since,
        window=window,
        max_versions=args.max_versions,
        max_notes=args.max_notes,
    )
    cache_path = args.embed_cache.resolve() if args.embed_cache is not None else work / DEFAULT_EMBED_CACHE_FILENAME
    run_id = f"cache-history-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}"
    started = time.monotonic()
    try:
        stats = process(
            repo=repo,
            work=work,
            selection=selection,
            lineages=lineages,
            commit_order=commit_order,
            embed_config=embed_config,
            cache_path=cache_path,
            config_excludes=config_excludes,
            system_prompts=system_prompts,
            run_id=run_id,
        )
    except Exception as exc:  # noqa: BLE001 - 异常消息里可能有笔记的路径：只报类名
        print(
            f"出错，停下：{exc.__class__.__name__}（已算完的版本留在明细里，同一条命令再跑会接着算）",
            file=sys.stderr,
        )
        return 1
    finally:
        restore_head(repo, head)
    elapsed = time.monotonic() - started

    report = summarize(selection, read_records(work / DETAILS_FILENAME))
    for line in render(
        report,
        head=_git(repo, "rev-parse", "--short", head.commit).strip(),
        since=args.since.strftime("%Y-%m-%d") if args.since else None,
        window_days=args.window_days,
        max_versions=args.max_versions,
        max_notes=args.max_notes,
        config_excludes=len(config_excludes),
    ):
        print(line)
    per_version = (
        f"，新算的版本平均 {(stats.sync_seconds + stats.build_seconds) / stats.computed:.1f} 秒" if stats.computed else ""
    )
    print(f"明细：{work / DETAILS_FILENAME}（这次新算 {stats.computed} 个版本，接着用了已算好的 {stats.reused} 个）")
    print(
        f"用时：{elapsed:.1f} 秒（检出和同步索引 {stats.sync_seconds:.1f} 秒，"
        f"造请求 {stats.build_seconds:.1f} 秒{per_version}）"
    )
    dirty = git_worktree_dirty(ROOT_DIR)
    dirty_text = {True: "工作区有未提交的改动", False: "工作区干净", None: "拿不到工作区状态"}[dirty]
    print(f"代码版本: {git_code_version(ROOT_DIR) or '拿不到'}（{dirty_text}）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
