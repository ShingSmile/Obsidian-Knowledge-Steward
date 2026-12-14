"""M4a CLI: section pairs for the teacher's training data, from one snapshot of the vault.

    build_teacher_pairs.py --out DIR [--k 2] [--seed 20261129] [--limit-notes N]
                           [--snapshot COMMIT] [--exclude-pairs <replay pairs.jsonl>]
    build_teacher_pairs.py --mode holdout --snapshot COMMIT --added-since ISO-TIME --out DIR [...]
    build_teacher_pairs.py --scale-only [--snapshot COMMIT] [--limit-notes N]
    build_teacher_pairs.py --check --out DIR

Logic in ``backend/app/relations/teacher_pairs.py``; the section draw
(``sample_sections``) and the pair id formula (``make_pair_id_v2``) are the
ones of ``eval/relations/build_pairs.py --version v2``.

``early`` (default, dataset ``teacher-early-v1``): the snapshot defaults to
the ``snapshot_commit`` of the replay set's earliest test new note
(``--exclude-pairs``, default ``data/private/replay/v2/pairs.jsonl``, read
only); every new note of that file is excluded on both sides. ``holdout``
(``teacher-holdout-v1``): the snapshot is given, the new notes are those
first added at or after ``--added-since``, nothing is excluded.

``--k``: at most this many eligible sections per new note, drawn with
``--seed`` as in v2 (``0``: all of them). Each drawn section gets its top 3
candidate sections from ``recall_sections`` (v2's arguments).

Writes into ``--out``: ``pairs.jsonl``, ``pairs.sha256``, ``selection.json``
(parameters, counts, input hashes, code version; no time stamps) and
``pairs_report.md`` (counts only), plus ``runs/<run_id>/`` (run manifest and
the embedding ledger). ``pairs.jsonl`` is written under another name while
the build runs and renamed last, so a failed build leaves none (exit 1). An
``--out`` that already holds ``pairs.jsonl`` or ``pairs.sha256`` is refused.

The snapshot's library is written from git objects into ``--work-dir``
(default ``data/private/m4/work/vault``; the clone's working tree is never
touched) and indexed into ``<work-dir>/snapshot.sqlite3``; the vector cache is
the replay's shared one. Section ids depend on the work directory's location,
so keep it fixed. With the real clone, ``--out`` and ``--work-dir`` must be
under ``data/private/m4/``.

``--scale-only`` counts the new sections per K (2, 4, 6, all) without
indexing or vectors and writes nothing. ``--check`` checks the hash, the
counts in ``selection.json`` and the invariants of ``pairs.jsonl``.

Stdout carries counts, hashes and commit prefixes only.
"""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timezone
import fcntl
import importlib.util
import json
import os
from pathlib import Path
import sys
import time
import traceback
from typing import Any

ROOT_DIR = Path(__file__).resolve().parents[2]
BACKEND_DIR = ROOT_DIR / "backend"
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.relations import teacher_pairs as tp  # noqa: E402
from app.relations.contracts import CandidatePair  # noqa: E402
from app.relations.jsonl import read_jsonl  # noqa: E402
from app.relations.ledger import Ledger  # noqa: E402
from app.relations.live_inputs import (  # noqa: E402
    DEFAULT_K_EVAL_V2,
    DEFAULT_K_RECALL,
    MAX_CANDIDATES_PER_OLD_NOTE,
    MIN_CANDIDATE_BODY_CHARS,
    MIN_NEW_SECTION_BODY_CHARS,
)
from app.relations.manifest import finish_manifest, git_state, new_run_id, sha256_file, start_manifest  # noqa: E402
from app.relations.paths import replay_dir, shared_dir  # noqa: E402
from app.relations.snapshot import (  # noqa: E402
    DEFAULT_EMBED_CACHE_FILENAME,
    CachedEmbedder,
    EmbedCache,
    load_embedding_config,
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


_bp = _load_sibling("relations_build_pairs_for_teacher", "build_pairs.py")
make_pair_id_v2 = _bp.make_pair_id_v2
sample_sections = _bp.sample_sections
DEFAULT_SEED: int = _bp.DEFAULT_SECTION_SEED
DEFAULT_K: int = _bp.MAX_NEW_SECTIONS_PER_NOTE
SCALE_KS = (2, 4, 6, tp.NO_LIMIT)

PAIRS_FILENAME = "pairs.jsonl"
PAIRS_HASH_FILENAME = "pairs.sha256"
SELECTION_FILENAME = "selection.json"
REPORT_FILENAME = "pairs_report.md"
PARTIAL_SUFFIX = ".partial"
SNAPSHOT_DB_FILENAME = "snapshot.sqlite3"
WORKTREE_DIRNAME = "vault"


def private_m4_dir() -> Path:
    """``<replay root>/../m4``: ``data/private/m4`` next to the replay root (``KS_REPLAY_DIR`` aware,
    so a run from a pinned code copy with ``KS_REPLAY_DIR`` pointing at the main tree lands there)."""
    return replay_dir("v2").parent.parent / "m4"


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="build_teacher_pairs.py", description=__doc__.splitlines()[0])
    parser.add_argument("--out", type=Path, default=None, help="output directory (not needed by --scale-only)")
    parser.add_argument("--mode", choices=tp.MODES, default=tp.EARLY)
    parser.add_argument("--snapshot", default=None, help="snapshot commit (early: default from --exclude-pairs)")
    parser.add_argument("--exclude-pairs", type=Path, default=None, help="early: replay pairs whose new notes are excluded")
    parser.add_argument("--added-since", default=None, help="holdout: ISO time; new notes first added at or after it")
    parser.add_argument("--k", type=int, default=DEFAULT_K, help=f"sections per new note at most (default {DEFAULT_K}; 0 = all)")
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED, help=f"section draw seed (default {DEFAULT_SEED})")
    parser.add_argument("--limit-notes", type=int, default=None, help="only the first N new notes (by first add time)")
    parser.add_argument("--clone-dir", type=Path, default=None, help="the vault's git clone (default: the replay's)")
    parser.add_argument("--config", type=Path, default=None, help="replay_config.json (exclude_dirs)")
    parser.add_argument("--embed-cache-path", type=Path, default=None, help="vector cache (default: the replay's)")
    parser.add_argument("--work-dir", type=Path, default=None, help="working copy + index (default data/private/m4/work)")
    parser.add_argument("--check", action="store_true", help="check --out's frozen files")
    parser.add_argument("--scale-only", action="store_true", help="count new sections per K, write nothing")
    return parser


class _Stop(Exception):
    """A refusal with a message that carries no note text or path."""


def _relative(path: Path) -> str:
    try:
        return str(path.resolve().relative_to(ROOT_DIR))
    except ValueError:
        return str(path.resolve())


def _inside(path: Path, parent: Path) -> bool:
    try:
        path.resolve().relative_to(parent.resolve())
    except ValueError:
        return False
    return True


def _load_exclude_dirs(config_path: Path) -> list[str]:
    data = json.loads(config_path.read_text(encoding="utf-8"))
    exclude_dirs = data.get("exclude_dirs", [])
    if not isinstance(exclude_dirs, list):
        raise _Stop("--config 的 exclude_dirs 必须是列表")
    return [str(item) for item in exclude_dirs]


class _Paths:
    def __init__(self, args: argparse.Namespace) -> None:
        self.clone = (args.clone_dir or (shared_dir() / "vault-clone")).resolve()
        self.config = (args.config or (replay_dir("v2").parent / "replay_config.json")).resolve()
        self.cache = (args.embed_cache_path or (shared_dir() / DEFAULT_EMBED_CACHE_FILENAME)).resolve()
        self.work = (args.work_dir or (private_m4_dir() / "work")).resolve()
        self.exclude_pairs = (args.exclude_pairs or (replay_dir("v2") / "pairs.jsonl")).resolve()
        self.out = args.out.resolve() if args.out is not None else None
        real_clone = (shared_dir() / "vault-clone").resolve()
        if self.clone == real_clone:
            for label, path in (("--out", self.out), ("--work-dir", self.work)):
                if path is not None and not _inside(path, private_m4_dir()):
                    raise _Stop(f"用真实的库时 {label} 必须在 data/private/m4/ 下")


def _selection(args: argparse.Namespace, paths: _Paths) -> tuple[tp.Selection, tp.Exclusion, list[str]]:
    if args.k < 0 or (args.limit_notes is not None and args.limit_notes < 1):
        raise _Stop("--k 不能为负（0 是不限），--limit-notes 必须是正整数")
    if not paths.config.is_file():
        raise _Stop("找不到 --config（replay_config.json）")
    exclude_dirs = _load_exclude_dirs(paths.config)
    if args.mode == tp.EARLY:
        if args.added_since is not None:
            raise _Stop("--added-since 只用于 --mode holdout")
        if not paths.exclude_pairs.is_file():
            raise _Stop("找不到 --exclude-pairs")
        exclusion = tp.load_exclusion(paths.exclude_pairs)
        snapshot = args.snapshot or tp.early_snapshot_commit(paths.exclude_pairs)
        added_since = None
    else:
        if args.snapshot is None or args.added_since is None:
            raise _Stop("--mode holdout 要给 --snapshot 和 --added-since")
        if args.exclude_pairs is not None:
            raise _Stop("--mode holdout 不排除任何笔记，不收 --exclude-pairs")
        exclusion = tp.Exclusion()
        snapshot = args.snapshot
        added_since = datetime.fromisoformat(args.added_since)
        if added_since.tzinfo is None:
            raise _Stop("--added-since 要带时区（例如 +08:00）")
        added_since = added_since.astimezone(timezone.utc)
    selection = tp.select(
        paths.clone, snapshot, mode=args.mode, exclude_dirs=exclude_dirs, exclusion=exclusion, added_since=added_since
    )
    return selection, exclusion, exclude_dirs


def _print_selection(selection: tp.Selection) -> None:
    c = selection.counts
    print(f"快照提交: {selection.snapshot_commit[:10]}（取法 {selection.mode}）")
    print(
        f"快照里的笔记: {c.get('tree_markdown', 0)}（符号链接跳过 {c.get('tree_symlinks', 0)}）；"
        f"排除名单 {c.get('exclusion_list', 0)} 篇，快照里排除 {c.get('excluded_notes', 0)} 篇"
        f"（按路径 {c.get('excluded_by_path', 0)}，只按笔记编号 {c.get('excluded_by_key_only', 0)}；"
        f"名单里不在快照的 {c.get('exclusion_not_in_snapshot', 0)}）"
    )
    print(
        f"不当新笔记: 结构目录 {c.get('out_of_scope_excluded_dir', 0)}、点开头目录 {c.get('out_of_scope_dot_dir', 0)}、"
        f"首次加入早于下限 {c.get('out_of_scope_added_before', 0)}；可当新笔记的 {c.get('new_note_pool', 0)} 篇"
    )


def main(argv: list[str] | None = None) -> int:
    args = _build_arg_parser().parse_args(argv)
    try:
        if sum((args.check, args.scale_only)) > 1:
            raise _Stop("--check 和 --scale-only 只能选一个")
        paths = _Paths(args)
        if args.scale_only:
            return _main_scale(args, paths)
        if paths.out is None:
            raise _Stop("要给 --out")
        if args.check:
            return _main_check(paths)
        return _main_build(args, argv, paths)
    except (_Stop, tp.TeacherPairsError) as exc:
        print(f"STOP: {exc}")
        return 1


# ---------------------------------------------------------------------------
# --scale-only
# ---------------------------------------------------------------------------


def _main_scale(args: argparse.Namespace, paths: _Paths) -> int:
    selection, _exclusion, _dirs = _selection(args, paths)
    _print_selection(selection)
    started = time.monotonic()
    result = tp.scale(paths.clone, selection, ks=SCALE_KS, limit_notes=args.limit_notes)
    print(f"新笔记 {result['new_notes']} 篇，其中有合格章节的 {result['notes_with_eligible']} 篇")
    print("| 每篇最多取的章节数 K | 新章节数 |")
    print("|---|---|")
    for k in SCALE_KS:
        label = "不限" if k == tp.NO_LIMIT else str(k)
        print(f"| {label} | {result[f'k={k if k != tp.NO_LIMIT else 'all'}']} |")
    print(f"耗时 {time.monotonic() - started:.0f} 秒")
    return 0


# ---------------------------------------------------------------------------
# Build
# ---------------------------------------------------------------------------


def _write_text(path: Path, text: str) -> Path:
    temp = path.with_name(path.name + PARTIAL_SUFFIX)
    temp.write_text(text, encoding="utf-8")
    return temp


def _render_report(selection_payload: dict[str, Any], result: tp.BuildResult, *, elapsed_s: float, ledger_rows: int) -> str:
    counts = selection_payload["counts"]
    k_eval = selection_payload["k_eval"]
    k_label = "不限" if selection_payload["k_sections"] == tp.NO_LIMIT else str(selection_payload["k_sections"])
    lines = [
        "# M4a 老师的训练数据：章节对报告（只有计数）",
        "",
        f"- 数据版本 {selection_payload['dataset_version']}，取法 {selection_payload['mode']}，split {selection_payload['split']}",
        f"- 快照提交 {selection_payload['snapshot_commit'][:10]}；种子 {selection_payload['seed']}；每篇最多 {k_label} 个新章节；"
        f"每个新章节取召回前 {k_eval} 个候选（recall_sections k={selection_payload['k_recall']}，同一篇旧笔记 ≤"
        f"{selection_payload['max_per_old_note']}）",
        "",
        "## 规模",
        "",
        f"- 快照里的笔记 {counts.get('tree_markdown', 0)}；写进工作副本 {counts.get('written_files', 0)}；"
        f"排除 {counts.get('excluded_notes', 0)}（按路径 {counts.get('excluded_by_path', 0)}，只按笔记编号 "
        f"{counts.get('excluded_by_key_only', 0)}；名单 {counts.get('exclusion_list', 0)} 篇，其中不在快照的 "
        f"{counts.get('exclusion_not_in_snapshot', 0)}）",
        f"- 可当新笔记 {counts.get('new_note_pool', 0)} 篇（结构目录 {counts.get('out_of_scope_excluded_dir', 0)}、点开头目录 "
        f"{counts.get('out_of_scope_dot_dir', 0)}、首次加入早于下限 {counts.get('out_of_scope_added_before', 0)} 篇不当）；"
        f"这次用了 {counts.get('new_notes', 0)} 篇",
        f"- 有合格章节的新笔记 {counts.get('notes_with_eligible', 0)}；合格章节共 {counts.get('eligible_sections', 0)}",
        f"- 新章节 {counts.get('new_sections', 0)}；章节对 {counts.get('pairs', 0)}",
        "",
        "## 每篇新笔记取到的章节数",
        "",
        "| 章节数 | 笔记篇数 |",
        "|---|---|",
    ]
    for n in sorted(result.sections_per_note):
        lines.append(f"| {n} | {result.sections_per_note[n]} |")
    lines += ["", "## 每个新章节的候选数（不足的照 v2 不补）", "", "| 候选数 | 新章节数 |", "|---|---|"]
    for n in range(k_eval, -1, -1):
        lines.append(f"| {n} | {result.candidates_per_section.get(n, 0)} |")
    lines += ["", "## 召回通路（命中该通路的章节对数）", "", "| 通路 | 对数 |", "|---|---|"]
    for channel in tp.CHANNELS:
        lines.append(f"| {channel} | {result.channel_pairs.get(channel, 0)} |")
    sync, embed = result.sync, result.embed
    lines += [
        "",
        "## 索引、向量、耗时",
        "",
        f"- 同步：扫描 {sync.get('scanned_notes', 0)}、新建 {sync.get('created_notes', 0)}、更新 {sync.get('updated_notes', 0)}、"
        f"跳过未变 {sync.get('skipped_unchanged_notes', 0)}、删除 {sync.get('deleted_notes', 0)}、修正段数 "
        f"{sync.get('clamped_chunk_count', 0)}；空壳章节 {counts.get('empty_shell_sections', 0)}",
        f"- 向量缓存：建库 命中 {embed.get('sync_cache_hits', 0)} / 新算 {embed.get('sync_cache_misses', 0)}；新章节 命中 "
        f"{embed.get('section_cache_hits', 0)} / 新算 {embed.get('section_cache_misses', 0)}；账本 {ledger_rows} 行",
        f"- 耗时 {elapsed_s / 60:.1f} 分钟",
        "",
    ]
    return "\n".join(lines)


def _main_build(args: argparse.Namespace, argv: list[str] | None, paths: _Paths) -> int:
    started = time.monotonic()
    out = paths.out
    assert out is not None
    taken = [name for name in (PAIRS_FILENAME, PAIRS_HASH_FILENAME) if (out / name).exists()]
    if taken:
        raise _Stop(f"--out 里已有 {', '.join(taken)}（已冻结）；换一个 --out")
    settings = load_embedding_config()
    if not (settings.base_url and settings.model):
        raise _Stop("KS_RELATION_EMBED_BASE_URL / KS_RELATION_EMBED_MODEL 未配置。先 `set -a; source backend/.env; set +a`")

    selection, _exclusion, exclude_dirs = _selection(args, paths)
    _print_selection(selection)

    out.mkdir(parents=True, exist_ok=True)
    paths.work.mkdir(parents=True, exist_ok=True)
    lock = (paths.work / ".lock").open("w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as exc:
        lock.close()
        raise _Stop("--work-dir 正被另一次构建占用") from exc

    run_id = new_run_id("teacher-pairs")
    run_dir = out / "runs" / run_id
    ledger = Ledger(run_dir / "ledger.jsonl")
    inputs = [paths.config] + ([paths.exclude_pairs] if args.mode == tp.EARLY else [])
    manifest = start_manifest(
        run_id,
        argv=sys.argv[1:] if argv is None else list(argv),
        inputs=inputs,
        config={"mode": args.mode, "snapshot_commit": selection.snapshot_commit, "k_sections": args.k, "seed": args.seed,
                "limit_notes": args.limit_notes, "dataset_version": tp.DATASET_VERSIONS[args.mode],
                "embed_model": settings.model},
    )
    partial = out / (PAIRS_FILENAME + PARTIAL_SUFFIX)
    written: list[Path] = []
    try:
        cache = EmbedCache(paths.cache)
        try:
            with partial.open("w", encoding="utf-8") as handle:

                def write(pair: CandidatePair) -> None:
                    handle.write(pair.model_dump_json())
                    handle.write("\n")

                result = tp.build_teacher_pairs(
                    selection,
                    clone=paths.clone,
                    worktree=paths.work / WORKTREE_DIRNAME,
                    db=paths.work / SNAPSHOT_DB_FILENAME,
                    embedder=CachedEmbedder(settings, cache, ledger, run_id),
                    embed_cache=cache,
                    embed_model=settings.model,
                    exclude_dirs=exclude_dirs,
                    k_sections=args.k,
                    seed=args.seed,
                    sample_sections=sample_sections,
                    make_pair_id=make_pair_id_v2,
                    write=write,
                    limit_notes=args.limit_notes,
                )
        finally:
            cache.close()

        pairs_hash = sha256_file(partial)
        commit, dirty, diff_sha = git_state(ROOT_DIR)
        payload: dict[str, Any] = {
            "dataset_version": tp.DATASET_VERSIONS[args.mode],
            "mode": args.mode,
            "split": tp.SPLITS[args.mode],
            "source": tp.SOURCE,
            "snapshot_commit": selection.snapshot_commit,
            "seed": args.seed,
            "k_sections": args.k,
            "k_eval": DEFAULT_K_EVAL_V2,
            "k_recall": DEFAULT_K_RECALL,
            "max_per_old_note": MAX_CANDIDATES_PER_OLD_NOTE,
            "min_new_section_body_chars": MIN_NEW_SECTION_BODY_CHARS,
            "min_candidate_body_chars": MIN_CANDIDATE_BODY_CHARS,
            "limit_notes": args.limit_notes,
            "added_since": args.added_since,
            "embed_model": settings.model,
            "counts": {**selection.counts, **result.counts},
            "inputs": {
                "exclude_pairs": _relative(paths.exclude_pairs) if args.mode == tp.EARLY else None,
                "exclude_pairs_sha256": sha256_file(paths.exclude_pairs) if args.mode == tp.EARLY else None,
                "replay_config_sha256": sha256_file(paths.config),
            },
            "pairs_sha256": pairs_hash,
            "code": {"git_commit": commit, "git_dirty": dirty, "git_diff_sha256": diff_sha},
        }
        written.append(_write_text(out / SELECTION_FILENAME, json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"))
        written.append(_write_text(
            out / REPORT_FILENAME,
            _render_report(payload, result, elapsed_s=time.monotonic() - started, ledger_rows=len(ledger.records())),
        ))
        written.append(_write_text(out / PAIRS_HASH_FILENAME, f"{pairs_hash}  {PAIRS_FILENAME}\n"))
        for temp in written:
            os.replace(temp, temp.with_name(temp.name[: -len(PARTIAL_SUFFIX)]))
        os.replace(partial, out / PAIRS_FILENAME)  # last: pairs.jsonl exists only once everything else does
    except Exception as exc:  # noqa: BLE001 - any failure: no pairs.jsonl, non-zero exit, details in the run dir
        for temp in [partial, *written]:
            temp.unlink(missing_ok=True)
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / "error.log").write_text(traceback.format_exc(), encoding="utf-8")
        print(f"STOP: 构建失败（{type(exc).__name__}），没有写 {PAIRS_FILENAME}；详情在 {_relative(run_dir / 'error.log')}")
        return 1
    finally:
        lock.close()

    finish_manifest(
        manifest,
        outputs=[out / name for name in (PAIRS_FILENAME, PAIRS_HASH_FILENAME, SELECTION_FILENAME, REPORT_FILENAME)],
        write_to=run_dir / "manifest.json",
    )
    counts = payload["counts"]
    print(
        f"新笔记 {counts.get('new_notes', 0)}（有合格章节 {counts.get('notes_with_eligible', 0)}），"
        f"新章节 {counts.get('new_sections', 0)}，章节对 {counts.get('pairs', 0)}；"
        f"每个新章节的候选数分布 {dict(sorted(result.candidates_per_section.items()))}"
    )
    print(f"{PAIRS_FILENAME} sha256: {pairs_hash}")
    print(f"运行: {run_id}（账本 {len(ledger.records())} 行）；耗时 {time.monotonic() - started:.0f} 秒")
    return 0


# ---------------------------------------------------------------------------
# --check
# ---------------------------------------------------------------------------


def _main_check(paths: _Paths) -> int:
    out = paths.out
    assert out is not None
    missing = [name for name in (PAIRS_FILENAME, PAIRS_HASH_FILENAME, SELECTION_FILENAME) if not (out / name).exists()]
    if missing:
        raise _Stop(f"--out 里缺少 {', '.join(missing)}")
    problems: list[str] = []
    actual = sha256_file(out / PAIRS_FILENAME)
    recorded = (out / PAIRS_HASH_FILENAME).read_text(encoding="utf-8").split()
    selection = json.loads((out / SELECTION_FILENAME).read_text(encoding="utf-8"))
    if not recorded or recorded[0] != actual or selection.get("pairs_sha256") != actual:
        problems.append(f"{PAIRS_FILENAME} 的哈希和 {PAIRS_HASH_FILENAME} / {SELECTION_FILENAME} 记的不一致（文件被改过）")
    exclusion = tp.Exclusion()
    if selection.get("mode") == tp.EARLY:
        recorded_sha = (selection.get("inputs") or {}).get("exclude_pairs_sha256")
        if not paths.exclude_pairs.is_file() or sha256_file(paths.exclude_pairs) != recorded_sha:
            problems.append("--exclude-pairs 和构建时用的排除名单来源不是同一份（sha256 不同），排除名单这条没法核对")
        else:
            exclusion = tp.load_exclusion(paths.exclude_pairs)
    try:
        pairs = [pair for pair in read_jsonl(out / PAIRS_FILENAME, CandidatePair) if isinstance(pair, CandidatePair)]
    except ValueError as exc:
        problems.append(f"{PAIRS_FILENAME} 解析失败：{type(exc).__name__}")
        pairs = []
    counts = selection.get("counts") or {}
    found = {
        "pairs": len(pairs),
        "new_sections": len({(p.new_note.note_key, p.new_section.section_id) for p in pairs if p.new_section}),
    }
    if counts.get("pairs") != found["pairs"]:
        problems.append(f"{SELECTION_FILENAME} 记的对数 {counts.get('pairs')}，文件里是 {found['pairs']}")
    # A drawn new section that recalled nothing has no pair, so the file may hold fewer sections, never more.
    if found["new_sections"] > counts.get("new_sections", -1):
        problems.append(f"{SELECTION_FILENAME} 记的新章节 {counts.get('new_sections')}，文件里有 {found['new_sections']}")
    broken = tp.check_pairs(pairs, selection=selection, exclusion=exclusion, make_pair_id=make_pair_id_v2)
    for rule, text in tp.CHECK_RULES.items():
        ids = broken.get(rule, [])
        print(f"  {text}: 违反 {len(ids)} 对" + (f"（例：{'，'.join(ids[:5])}）" if ids else ""))
        if ids:
            problems.append(f"不变量「{text}」不满足：{len(ids)} 对")
    print(f"章节对 {found['pairs']}，新章节 {found['new_sections']}，新笔记 {len(Counter(p.new_note.note_key for p in pairs))}")
    for problem in problems:
        print(f"STOP: {problem}")
    if problems:
        return 1
    print("OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
