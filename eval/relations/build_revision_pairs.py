"""T19 CLI: build and freeze the revision replay set ``revision-v1``.

    build_revision_pairs.py [--out DIR] [--seed N] [--max-sections 150]
    build_revision_pairs.py --check DIR

Mines the sections the author edited in place inside the replay window,
applies the card's filters, caps the count at ``--max-sections``, and for
every kept section builds the ``update`` and ``stale`` section pairs with
recall top 3 and one program label each (``app.relations.revision``). Writes
``pairs.jsonl`` + ``pairs.sha256`` + ``labels.program.jsonl`` +
``labels.sha256`` + ``stats.json`` to ``--out`` (default
``data/private/revision/v1``), plus a run manifest and the embedding ledger
under ``<out>/runs/<run_id>/``. An output directory that already holds the
frozen files is refused.

Same inputs and rules as the replay set, nothing re-defaulted here: window
from ``build_pool.py``'s defaults, ``exclude_dirs`` from
``replay_config.json``, the dev/test cut from ``v2/pool.jsonl`` (latest dev
``first_add_time``), the per-note section cap and ``make_pair_id_v2`` from
``build_pairs.py``. The clone, snapshot db and vector cache are the shared
ones under ``shared_dir()``; the clone's checkout before the run is restored
in a ``finally`` block, even on error.

``--check DIR`` checks DIR's recorded hashes, runs the self-check on DIR's
files (violations per rule, all should be 0), rebuilds from scratch in memory
and compares the two files' sha256 with DIR's. Exit 0 only if all agree.

Privacy: stdout, stats.json and the manifest carry counts, hashes, numeric
parameters and the locations of this run's own input/output files only --
never a note title, path, heading or text. Progress goes to stderr (counts
only).
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from typing import Any, Sequence

ROOT_DIR = Path(__file__).resolve().parents[2]
BACKEND_DIR = ROOT_DIR / "backend"
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from pydantic import BaseModel  # noqa: E402

from app.relations import revision  # noqa: E402
from app.relations.contracts import CandidatePair, LabelRecord  # noqa: E402
from app.relations.jsonl import append_jsonl, read_jsonl  # noqa: E402
from app.relations.ledger import Ledger  # noqa: E402
from app.relations.manifest import finish_manifest, new_run_id, sha256_file, start_manifest  # noqa: E402
from app.relations.paths import replay_dir, revision_dir, shared_dir  # noqa: E402
from app.relations.snapshot import (  # noqa: E402
    DEFAULT_EMBED_CACHE_FILENAME,
    CachedEmbedder,
    EmbedCache,
    checkout,
    load_embedding_config,
)
from app.relations.timeline import PoolEntry, build_lineage  # noqa: E402


def _load_sibling(module_name: str, filename: str) -> Any:
    """Load another ``eval/relations`` script (not a package) by file path."""
    path = Path(__file__).resolve().parent / filename
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"unable to load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_bp = _load_sibling("relations_build_pairs_for_revision", "build_pairs.py")
_bpool = _load_sibling("relations_build_pool_for_revision", "build_pool.py")

WINDOW = (_bpool.DEFAULT_WINDOW_START, _bpool.DEFAULT_WINDOW_END)
MAX_NEW_SECTIONS_PER_NOTE: int = _bp.MAX_NEW_SECTIONS_PER_NOTE
DEFAULT_SEED: int = _bp.DEFAULT_SECTION_SEED
make_pair_id_v2 = _bp.make_pair_id_v2
DEFAULT_MAX_SECTIONS = 150
TOOL_VERSION = "build_revision_pairs.py"

PAIRS_FILENAME = "pairs.jsonl"
PAIRS_HASH_FILENAME = "pairs.sha256"
LABELS_FILENAME = "labels.program.jsonl"
LABELS_HASH_FILENAME = "labels.sha256"
STATS_FILENAME = "stats.json"
FROZEN_FILES = (PAIRS_FILENAME, PAIRS_HASH_FILENAME, LABELS_FILENAME, LABELS_HASH_FILENAME)


def jsonl_bytes(records: Sequence[BaseModel]) -> bytes:
    """Exactly the bytes ``append_jsonl`` writes for ``records`` into a new file."""
    return "".join(record.model_dump_json() + "\n" for record in records).encode("utf-8")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _recorded_hash(path: Path) -> str:
    text = path.read_text(encoding="utf-8").strip()
    return text.split()[0] if text else ""


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="build_revision_pairs.py", description="Build the revision-v1 set (T19).")
    parser.add_argument("--out", type=Path, default=None, help="Output directory (default: data/private/revision/v1).")
    parser.add_argument(
        "--check", type=Path, default=None, metavar="DIR", help="Verify DIR: hashes, self-check, rebuild and compare."
    )
    parser.add_argument(
        "--seed", type=int, default=DEFAULT_SEED, help=f"Seed for every draw (default: {DEFAULT_SEED})."
    )
    parser.add_argument(
        "--max-sections",
        type=int,
        default=DEFAULT_MAX_SECTIONS,
        help=f"Cap on sections after the filters (default: {DEFAULT_MAX_SECTIONS}).",
    )
    parser.add_argument("--clone-dir", type=Path, default=None, help="Override the vault clone directory.")
    parser.add_argument("--config", type=Path, default=None, help="Override replay_config.json path.")
    parser.add_argument("--db-path", type=Path, default=None, help="Override the snapshot sqlite db path.")
    parser.add_argument("--embed-cache-path", type=Path, default=None, help="Override the embed cache path.")
    parser.add_argument("--pool-path", type=Path, default=None, help="Override the replay pool.jsonl (dev/test cut).")
    return parser


class _Inputs:
    def __init__(self, args: argparse.Namespace) -> None:
        self.clone_dir: Path = args.clone_dir or (shared_dir() / "vault-clone")
        self.config_path: Path = args.config or (replay_dir("v2").parent / "replay_config.json")
        self.db_path: Path = args.db_path or (shared_dir() / _bp.DEFAULT_SNAPSHOT_DB_FILENAME)
        self.cache_path: Path = args.embed_cache_path or (shared_dir() / DEFAULT_EMBED_CACHE_FILENAME)
        self.pool_path: Path = args.pool_path or (replay_dir("v2") / "pool.jsonl")


def _progress(done: int, total: int) -> None:
    if done == total or done % 10 == 0:
        print(f"快照 {done}/{total}", file=sys.stderr, flush=True)


def run_pipeline(
    *,
    inputs: _Inputs,
    ledger: Ledger,
    run_id: str,
    seed: int,
    max_sections: int,
) -> dict[str, Any]:
    """Mine -> cap -> build, restoring the clone's checkout afterwards."""
    embed_settings = load_embedding_config()
    pool = [entry for entry in read_jsonl(inputs.pool_path, PoolEntry) if isinstance(entry, PoolEntry)]
    cutoff = revision.dev_cutoff(pool)
    exclude_dirs = _bp._load_exclude_dirs(inputs.config_path)

    original_head = subprocess.run(
        ["git", "-C", str(inputs.clone_dir), "rev-parse", "HEAD"], capture_output=True, text=True, check=True
    ).stdout.strip()
    cache = EmbedCache(inputs.cache_path)
    try:
        lineages = build_lineage(inputs.clone_dir)
        print("扫描修改历史……", file=sys.stderr, flush=True)
        scan = revision.find_revisions(
            inputs.clone_dir,
            lineages,
            window_start=WINDOW[0],
            window_end=WINDOW[1],
            exclude_dirs=exclude_dirs,
            seed=seed,
            max_sections_per_note=MAX_NEW_SECTIONS_PER_NOTE,
        )
        sampled = revision.cap_sections(scan.revisions, max_sections=max_sections, seed=seed, cutoff=cutoff)
        print(f"筛完 {len(scan.revisions)} 个节，抽样后 {len(sampled)} 个；开始召回", file=sys.stderr, flush=True)
        embedder = CachedEmbedder(embed_settings, cache, ledger, run_id)
        build = revision.build_revision_pairs(
            sampled,
            clone=inputs.clone_dir,
            db=inputs.db_path,
            lineages=lineages,
            embedder=embedder,
            embed_cache=cache,
            embed_model=embed_settings.model,
            exclude_dirs=exclude_dirs,
            cutoff=cutoff,
            make_pair_id=make_pair_id_v2,
            tool_version=TOOL_VERSION,
            progress=_progress,
        )
    finally:
        cache.close()
        checkout(inputs.clone_dir, original_head)

    def split_counts(items: Sequence[revision.Revision]) -> dict[str, int]:
        dev = sum(1 for item in items if revision.split_of(item.commit_time, cutoff) == "dev")
        return {"dev": dev, "test": len(items) - dev}

    return {
        "cutoff": cutoff,
        "scan": scan,
        "sampled": sampled,
        "build": build,
        "filtered_split": split_counts(scan.revisions),
        "sampled_split": split_counts(sampled),
        "embed_model": embed_settings.model,
        "embed_provider": embed_settings.provider,
    }


def stats_payload(result: dict[str, Any], *, seed: int, max_sections: int, hashes: dict[str, str]) -> dict[str, Any]:
    """``stats.json``: counts, numeric parameters and the two hashes only
    (nothing that changes between two runs over the same input)."""
    scan: revision.RevisionScan = result["scan"]
    build: revision.RevisionBuild = result["build"]
    return {
        "dataset_version": revision.DATASET_VERSION,
        "parameters": {
            "seed": seed,
            "max_sections": max_sections,
            "k_recall": revision.DEFAULT_K_RECALL,
            "k_eval": revision.DEFAULT_K_EVAL_V2,
            "max_per_old_note": revision.MAX_CANDIDATES_PER_OLD_NOTE,
            "max_new_sections_per_note": MAX_NEW_SECTIONS_PER_NOTE,
            "min_new_section_body_chars": revision.MIN_NEW_SECTION_BODY_CHARS,
            "min_candidate_body_chars": revision.MIN_CANDIDATE_BODY_CHARS,
            "bulk_import_threshold": revision.BULK_IMPORT_THRESHOLD,
            "creation_window_hours": int(revision.DEFAULT_CREATION_WINDOW.total_seconds() // 3600),
        },
        "scan": dict(scan.counts),
        "filtered_split": dict(result["filtered_split"]),
        "sampling": {
            "sections_before_cap": len(scan.revisions),
            "sections_after_cap": len(result["sampled"]),
            "after_cap_dev": result["sampled_split"]["dev"],
            "after_cap_test": result["sampled_split"]["test"],
        },
        "build": dict(build.counts),
        "pairs_total": len(build.pairs),
        "labels_total": len(build.labels),
        "sha256": dict(hashes),
    }


def render_table(
    result: dict[str, Any], *, max_sections: int, elapsed_s: float, ledger_rows: int, hashes: dict[str, str]
) -> list[str]:
    scan = result["scan"].counts
    build: revision.RevisionBuild = result["build"]
    counts = build.counts
    sync = build.sync_totals
    embed = build.embed_counts
    filtered, sampled = result["filtered_split"], result["sampled_split"]
    window_hours = int(revision.DEFAULT_CREATION_WINDOW.total_seconds() // 3600)
    return [
        f"修订回放集 {revision.DATASET_VERSION}",
        f"窗口内的修改（提交 × 文件）: {scan['modifications_in_window']}",
        f"  去掉 排除目录 / 点开头的目录: {scan['removed_excluded_dir']}",
        f"  去掉 批量提交（改动 > {revision.BULK_IMPORT_THRESHOLD} 个 .md）: {scan['removed_bulk_commit']}",
        f"  去掉 距文件首次入库不超过 {window_hours} 小时: {scan['removed_creation_window']}",
        f"  留下的修改: {scan['modifications_kept']}",
        f"改过的节（标题路径在两版各出现一次、正文不同）: {scan['changed_sections']}",
        f"  另：跳过 无标题路径的节 {scan['skipped_no_heading_path']}；标题路径重复的节 "
        f"{scan['skipped_duplicate_heading_path']}（其中含伪分节 {scan['skipped_duplicate_heading_path_pseudo']}）",
        f"  去掉 正文不足 {revision.MIN_NEW_SECTION_BODY_CHARS} 字: {scan['removed_short_body']}",
        f"  去掉 不是两边都有对方没有的行: {scan['removed_one_sided']}",
        f"  去掉 同一节的其它修订: {scan['removed_repeat_revision']}",
        f"  去掉 一次修改超过 {MAX_NEW_SECTIONS_PER_NOTE} 个节: {scan['removed_per_note_cap']}",
        f"  筛完留下的节: {scan['sections_kept']}（dev {filtered['dev']} / test {filtered['test']}）",
        f"抽样（上限 {max_sections}）: 抽前 {len(result['scan'].revisions)} → 抽后 {len(result['sampled'])}"
        f"（dev {sampled['dev']} / test {sampled['test']}）",
        f"召回（前 {revision.DEFAULT_K_EVAL_V2}）: 快照 {counts['snapshots']} 个",
        f"  丢掉 指定那一节不在前 {revision.DEFAULT_K_EVAL_V2}: {counts['dropped_not_in_top_k']}"
        f"（只缺 update {counts['dropped_update_missing_only']}、只缺 stale {counts['dropped_stale_missing_only']}、"
        f"两边都缺 {counts['dropped_both_missing']}）",
        f"  丢掉 指定那一节正文对不上: {counts['dropped_text_mismatch']}",
        f"  最终的节: {counts['sections_out']}（dev {counts['sections_out_dev']} / test {counts['sections_out_test']}）",
        f"章节对: update {counts['pairs_update']} 对（带标签 {counts['labels_update']}）、stale {counts['pairs_stale']} 对"
        f"（带标签 {counts['labels_stale']}），共 {len(build.pairs)} 对",
        f"同步汇总: 扫描 {sync.get('scanned_notes', 0)}、新建 {sync.get('created_notes', 0)}、更新 "
        f"{sync.get('updated_notes', 0)}、跳过未变 {sync.get('skipped_unchanged_notes', 0)}、删除 "
        f"{sync.get('deleted_notes', 0)}、修正段数 {sync.get('clamped_chunk_count', 0)}",
        f"向量缓存: 同步建库 命中 {embed.get('sync_cache_hits', 0)} / 新算 {embed.get('sync_cache_misses', 0)}；"
        f"新章节 命中 {embed.get('section_cache_hits', 0)} / 新算 {embed.get('section_cache_misses', 0)}；账本 {ledger_rows} 行",
        f"耗时: {elapsed_s / 60:.1f} 分钟（{elapsed_s:.0f} 秒）",
        f"{PAIRS_FILENAME} sha256: {hashes[PAIRS_FILENAME]}",
        f"{LABELS_FILENAME} sha256: {hashes[LABELS_FILENAME]}",
    ]


def self_check_lines(pairs_path: Path, labels_path: Path, *, cutoff) -> tuple[list[str], int]:
    try:
        pairs = [pair for pair in read_jsonl(pairs_path, CandidatePair) if isinstance(pair, CandidatePair)]
        labels = [label for label in read_jsonl(labels_path, LabelRecord) if isinstance(label, LabelRecord)]
    except Exception as exc:  # noqa: BLE001 - reported, never raised; the message may quote record text
        return [f"自检: 文件解析失败（{exc.__class__.__name__}）"], 1
    violations = revision.check_revision_set(pairs, labels, cutoff=cutoff, make_pair_id=make_pair_id_v2)
    lines = ["自检（每条规则的违反数）:"]
    for index, (rule, count) in enumerate(zip(revision.CHECK_RULES, violations), 1):
        lines.append(f"  {index}. {rule}: {count}")
    return lines, sum(violations)


def _embed_config_problem() -> str | None:
    settings = load_embedding_config()
    if settings.base_url and settings.model:
        return None
    return "KS_RELATION_EMBED_BASE_URL / KS_RELATION_EMBED_MODEL 未配置。先 `set -a; source backend/.env; set +a` 再运行。"


def main(argv: list[str] | None = None) -> int:
    args = _build_arg_parser().parse_args(argv)
    inputs = _Inputs(args)
    if args.check is not None:
        return _main_check(args, inputs, argv)

    started = time.monotonic()
    out_dir: Path = args.out or revision_dir("v1")
    taken = [name for name in FROZEN_FILES if (out_dir / name).exists()]
    if taken:
        print(f"STOP: {out_dir} 下已有冻结文件（{', '.join(taken)}），换一个 --out。")
        return 1
    problem = _embed_config_problem()
    if problem:
        print(f"STOP: {problem}")
        return 1

    run_id = new_run_id("revision")
    run_dir = out_dir / "runs" / run_id
    ledger = Ledger(run_dir / "ledger.jsonl")
    embed_settings = load_embedding_config()
    manifest = start_manifest(
        run_id,
        argv=sys.argv[1:] if argv is None else list(argv),
        inputs=[inputs.pool_path, inputs.config_path],
        config={
            "out_dir": str(out_dir),
            "seed": args.seed,
            "max_sections": args.max_sections,
            "dataset_version": revision.DATASET_VERSION,
            "embed_provider": embed_settings.provider,
            "embed_model": embed_settings.model,
        },
    )

    result = run_pipeline(inputs=inputs, ledger=ledger, run_id=run_id, seed=args.seed, max_sections=args.max_sections)
    build: revision.RevisionBuild = result["build"]

    out_dir.mkdir(parents=True, exist_ok=True)
    pairs_path, labels_path = out_dir / PAIRS_FILENAME, out_dir / LABELS_FILENAME
    append_jsonl(pairs_path, build.pairs)
    pairs_hash = sha256_file(pairs_path)
    (out_dir / PAIRS_HASH_FILENAME).write_text(f"{pairs_hash}  {PAIRS_FILENAME}\n", encoding="utf-8")
    append_jsonl(labels_path, build.labels)
    labels_hash = sha256_file(labels_path)
    (out_dir / LABELS_HASH_FILENAME).write_text(f"{labels_hash}  {LABELS_FILENAME}\n", encoding="utf-8")
    hashes = {PAIRS_FILENAME: pairs_hash, LABELS_FILENAME: labels_hash}

    stats_path = out_dir / STATS_FILENAME
    stats_path.write_text(
        json.dumps(stats_payload(result, seed=args.seed, max_sections=args.max_sections, hashes=hashes),
                   ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    finish_manifest(
        manifest,
        outputs=[pairs_path, out_dir / PAIRS_HASH_FILENAME, labels_path, out_dir / LABELS_HASH_FILENAME, stats_path],
        write_to=run_dir / "manifest.json",
    )

    for line in render_table(
        result,
        max_sections=args.max_sections,
        elapsed_s=time.monotonic() - started,
        ledger_rows=len(ledger.records()),
        hashes=hashes,
    ):
        print(line)
    check_lines, total = self_check_lines(pairs_path, labels_path, cutoff=result["cutoff"])
    for line in check_lines:
        print(line)
    print(f"run_id: {run_id}")
    return 0 if total == 0 else 1


def _main_check(args: argparse.Namespace, inputs: _Inputs, argv: list[str] | None) -> int:
    started = time.monotonic()
    check_dir: Path = args.check
    missing = [name for name in FROZEN_FILES if not (check_dir / name).exists()]
    if missing:
        print(f"STOP: {check_dir} 下缺少 {', '.join(missing)}")
        return 1
    problem = _embed_config_problem()
    if problem:
        print(f"STOP: {problem}")
        return 1

    ok = True
    stored = {
        PAIRS_FILENAME: sha256_file(check_dir / PAIRS_FILENAME),
        LABELS_FILENAME: sha256_file(check_dir / LABELS_FILENAME),
    }
    for name, hash_name in ((PAIRS_FILENAME, PAIRS_HASH_FILENAME), (LABELS_FILENAME, LABELS_HASH_FILENAME)):
        same = _recorded_hash(check_dir / hash_name) == stored[name]
        ok = ok and same
        print(f"{hash_name} 与 {name}: {'一致' if same else '不一致（文件被改过）'}")

    pool = [entry for entry in read_jsonl(inputs.pool_path, PoolEntry) if isinstance(entry, PoolEntry)]
    check_lines, total = self_check_lines(
        check_dir / PAIRS_FILENAME, check_dir / LABELS_FILENAME, cutoff=revision.dev_cutoff(pool)
    )
    for line in check_lines:
        print(line)
    ok = ok and total == 0

    with tempfile.TemporaryDirectory() as temp_dir:
        ledger = Ledger(Path(temp_dir) / "ledger.jsonl")
        result = run_pipeline(
            inputs=inputs, ledger=ledger, run_id=new_run_id("revision-check"), seed=args.seed,
            max_sections=args.max_sections,
        )
        ledger_rows = len(ledger.records())
    build: revision.RevisionBuild = result["build"]
    rebuilt = {
        PAIRS_FILENAME: _sha256_bytes(jsonl_bytes(build.pairs)),
        LABELS_FILENAME: _sha256_bytes(jsonl_bytes(build.labels)),
    }
    for line in render_table(
        result, max_sections=args.max_sections, elapsed_s=time.monotonic() - started, ledger_rows=ledger_rows,
        hashes=rebuilt,
    ):
        print(line)
    for name in (PAIRS_FILENAME, LABELS_FILENAME):
        same = rebuilt[name] == stored[name]
        ok = ok and same
        print(f"重建的 {name} 与 {check_dir.name}/{name}: {'哈希相同' if same else '哈希不同'}")
    print("OK" if ok else "STOP: 有不一致，见上")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
