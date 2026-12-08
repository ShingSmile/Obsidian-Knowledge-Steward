"""T20c CLI: freeze a planted vault's exam cases as ``planted-v1`` section pairs.

    build_planted_pairs.py --vault-dir <dir> --split dev|test [--check]

``<dir>`` is ``build_planted_vault.py``'s ``--out`` directory (``vault/`` +
``cases.json``). The build (``app.relations.planted_pairs``) indexes the vault
at its HEAD with the replay's snapshot index and section recall, keeps the top
3 candidate sections of each case's new section, labels the one pair whose
candidate is the case's old note, and drops (and counts) a case whose old note
is not in the top 3. ``--split`` is written into every pair (``dev`` for the
dev vault, ``test`` for the blind one).

Everything is written inside ``<dir>``: ``pairs.jsonl`` + ``pairs.sha256`` +
``labels.program.jsonl`` + ``labels.sha256`` + ``pairs_stats.json``, the run
manifest and embedding ledger under ``runs/<run_id>/``, and the snapshot db,
vector cache and the new notes' scratch files under ``shared/`` (``KS_REPLAY_DIR``
points at ``<dir>`` and Python's temp directory at ``<dir>/shared/tmp`` while
the build runs). The real replay directory
(``data/private/replay`` or the ``KS_REPLAY_DIR`` already set) is never read or
written; a ``<dir>`` inside it is refused. A ``<dir>`` that already holds the
frozen files is refused too.

``--check`` checks the recorded hashes, runs the self-check on the files, then
rebuilds in memory (same index and cache; the rebuild's ledger goes to a
temporary directory under ``shared/``, removed afterwards) and compares the two
files' sha256 with the frozen ones. Exit 0 only if everything agrees.

Stdout: counts, hashes and the self-check -- no note text. The vault is made up,
so case ids and categories may be printed.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
from pathlib import Path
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

from app.relations import planted_pairs as pp  # noqa: E402
from app.relations.contracts import CandidatePair, LabelRecord  # noqa: E402
from app.relations.jsonl import append_jsonl, read_jsonl  # noqa: E402
from app.relations.ledger import Ledger  # noqa: E402
from app.relations.live_inputs import MIN_NEW_SECTION_BODY_CHARS  # noqa: E402
from app.relations.manifest import finish_manifest, new_run_id, sha256_file, start_manifest  # noqa: E402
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


_bp = _load_sibling("relations_build_pairs_for_planted", "build_pairs.py")
make_pair_id_v2 = _bp.make_pair_id_v2
SNAPSHOT_DB_FILENAME: str = _bp.DEFAULT_SNAPSHOT_DB_FILENAME
TOOL_VERSION = "build_planted_pairs.py"

PAIRS_FILENAME = "pairs.jsonl"
PAIRS_HASH_FILENAME = "pairs.sha256"
LABELS_FILENAME = "labels.program.jsonl"
LABELS_HASH_FILENAME = "labels.sha256"
STATS_FILENAME = "pairs_stats.json"
FROZEN_FILES = (PAIRS_FILENAME, PAIRS_HASH_FILENAME, LABELS_FILENAME, LABELS_HASH_FILENAME, STATS_FILENAME)


def jsonl_bytes(records: Sequence[BaseModel]) -> bytes:
    """Exactly the bytes ``append_jsonl`` writes for ``records`` into a new file."""
    return "".join(record.model_dump_json() + "\n" for record in records).encode("utf-8")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _recorded_hash(path: Path) -> str:
    text = path.read_text(encoding="utf-8").strip()
    return text.split()[0] if text else ""


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="build_planted_pairs.py", description="Freeze a planted vault's exam cases as planted-v1 pairs (T20c)."
    )
    parser.add_argument(
        "--vault-dir", type=Path, required=True, help="build_planted_vault.py's --out directory (vault/ + cases.json)."
    )
    parser.add_argument("--split", required=True, choices=["dev", "test"], help="dev for the dev vault, test for the blind one.")
    parser.add_argument(
        "--check", action="store_true", help="Verify the frozen files: hashes, self-check, rebuild and compare."
    )
    return parser


class _Layout:
    def __init__(self, vault_dir: Path) -> None:
        self.vault_dir = vault_dir
        self.vault = vault_dir / pp.VAULT_DIRNAME
        self.cases = vault_dir / pp.CASES_FILENAME
        self.pairs = vault_dir / PAIRS_FILENAME
        self.labels = vault_dir / LABELS_FILENAME
        self.stats = vault_dir / STATS_FILENAME

    def shared_files(self, shared: Path) -> tuple[Path, Path]:
        return shared / SNAPSHOT_DB_FILENAME, shared / DEFAULT_EMBED_CACHE_FILENAME


def _embed_config_problem() -> str | None:
    settings = load_embedding_config()
    if settings.base_url and settings.model:
        return None
    return "KS_RELATION_EMBED_BASE_URL / KS_RELATION_EMBED_MODEL 未配置。先 `set -a; source backend/.env; set +a` 再运行。"


def run_build(layout: _Layout, cases: pp.PlantedCases, *, split: str, ledger: Ledger, run_id: str) -> pp.PlantedBuild:
    """The build, with ``shared_dir()`` moved into the vault directory."""
    settings = load_embedding_config()
    with pp.isolated_replay_root(layout.vault_dir) as shared:
        db_path, cache_path = layout.shared_files(shared)
        cache = EmbedCache(cache_path)
        try:
            embedder = CachedEmbedder(settings, cache, ledger, run_id)
            return pp.build_planted_pairs(
                cases,
                vault=layout.vault,
                db=db_path,
                embedder=embedder,
                embed_cache=cache,
                embed_model=settings.model,
                split=split,  # type: ignore[arg-type]
                make_pair_id=make_pair_id_v2,
                tool_version=TOOL_VERSION,
            )
        finally:
            cache.close()


def stats_payload(build: pp.PlantedBuild, cases: pp.PlantedCases, *, split: str, hashes: dict[str, str]) -> dict[str, Any]:
    """``pairs_stats.json``: counts, parameters and the two hashes (nothing that changes between runs)."""
    return {
        "dataset_version": pp.DATASET_VERSION,
        "vault_id": cases.vault_id,
        "split": split,
        "head_commit": cases.head_commit,
        "parameters": {
            "k_recall": pp.DEFAULT_K_RECALL,
            "k_eval": pp.DEFAULT_K_EVAL_V2,
            "max_per_old_note": pp.MAX_CANDIDATES_PER_OLD_NOTE,
            "min_candidate_body_chars": pp.MIN_CANDIDATE_BODY_CHARS,
            "min_new_section_body_chars": MIN_NEW_SECTION_BODY_CHARS,
        },
        "counts": dict(build.counts),
        "by_category": {category: dict(row) for category, row in build.by_category.items()},
        "sha256": dict(hashes),
    }


def render_table(
    build: pp.PlantedBuild, cases: pp.PlantedCases, *, split: str, elapsed_s: float, ledger_rows: int, hashes: dict[str, str]
) -> list[str]:
    counts, sync, embed = build.counts, build.sync_totals, build.embed_counts
    lines = [
        f"埋规矩的小库 {pp.DATASET_VERSION}：库 {cases.vault_id}，split {split}，HEAD {cases.head_commit}",
        f"考题数: {counts['cases']}",
        f"成对的新章节数: {counts['new_sections']}",
        f"丢掉（召回前 {pp.DEFAULT_K_EVAL_V2} 里没有指定的旧笔记）: {counts['dropped_not_in_top_k']}",
        "各 category 的考题（考题 / 成对 / 丢掉）:",
    ]
    for category, row in build.by_category.items():
        lines.append(f"  {category}: {row['cases']} / {row['kept']} / {row['dropped']}")
    lines += [
        f"章节对总数: {counts['pairs']}",
        f"带标签的对数: {counts['labeled_pairs']}",
        f"同步: 扫描 {sync.get('scanned_notes', 0)}、新建 {sync.get('created_notes', 0)}、更新 "
        f"{sync.get('updated_notes', 0)}、跳过未变 {sync.get('skipped_unchanged_notes', 0)}、删除 "
        f"{sync.get('deleted_notes', 0)}",
        f"向量缓存: 建库 命中 {embed.get('sync_cache_hits', 0)} / 新算 {embed.get('sync_cache_misses', 0)}；"
        f"新章节 命中 {embed.get('section_cache_hits', 0)} / 新算 {embed.get('section_cache_misses', 0)}；"
        f"账本 {ledger_rows} 行",
        f"耗时: {elapsed_s:.0f} 秒",
        f"{PAIRS_FILENAME} sha256: {hashes[PAIRS_FILENAME]}",
        f"{LABELS_FILENAME} sha256: {hashes[LABELS_FILENAME]}",
    ]
    return lines


def self_check_lines(layout: _Layout, cases: pp.PlantedCases, *, split: str) -> tuple[list[str], int]:
    """The self-check on the files in the vault directory: per-rule lines and the total."""
    try:
        pairs = [pair for pair in read_jsonl(layout.pairs, CandidatePair) if isinstance(pair, CandidatePair)]
        labels = [label for label in read_jsonl(layout.labels, LabelRecord) if isinstance(label, LabelRecord)]
        stats = json.loads(layout.stats.read_text(encoding="utf-8"))
        dropped = {str(category): int(row["dropped"]) for category, row in stats["by_category"].items()}
    except Exception as exc:  # noqa: BLE001 - reported, never raised
        return [f"自检: 文件解析失败（{exc.__class__.__name__}）", "自检：违反 1 条"], 1
    violations = pp.check_planted_set(
        pairs,
        labels,
        cases,
        split=split,
        head_paths=pp.head_note_paths(layout.vault, cases.head_commit),
        dropped_by_category=dropped,
        make_pair_id=make_pair_id_v2,
    )
    lines = ["自检（每条规则的违反数）:"]
    for index, (rule, count) in enumerate(zip(pp.CHECK_RULES, violations), 1):
        lines.append(f"  {index}. {rule}: {count}")
    lines.append(f"自检：违反 {sum(violations)} 条")
    return lines, sum(violations)


def _prepare(args: argparse.Namespace) -> tuple[_Layout, pp.PlantedCases]:
    """Refuse a directory inside the replay root before touching it, load the
    inputs, and check the vault is at the cases' HEAD before anything is written."""
    layout = _Layout(pp.refuse_replay_root(args.vault_dir))
    if not layout.cases.is_file() or not layout.vault.is_dir():
        raise pp.PlantedPairsError(f"{layout.vault_dir} 下要有 {pp.VAULT_DIRNAME}/ 和 {pp.CASES_FILENAME}")
    cases = pp.load_cases(layout.cases)
    pp.check_vault_at_head(layout.vault, cases.head_commit)
    return layout, cases


def main(argv: list[str] | None = None) -> int:
    args = _build_arg_parser().parse_args(argv)
    try:
        layout, cases = _prepare(args)
        if args.check:
            return _main_check(args, layout, cases)
        return _main_build(args, layout, cases, argv)
    except pp.PlantedPairsError as error:
        print(f"STOP: {error}")
        return 1


def _main_build(args: argparse.Namespace, layout: _Layout, cases: pp.PlantedCases, argv: list[str] | None) -> int:
    started = time.monotonic()
    taken = [name for name in FROZEN_FILES if (layout.vault_dir / name).exists()]
    if taken:
        print(f"STOP: {layout.vault_dir} 下已有冻结文件（{', '.join(taken)}）；要核对用 --check。")
        return 1
    problem = _embed_config_problem()
    if problem:
        print(f"STOP: {problem}")
        return 1

    run_id = new_run_id("planted-pairs")
    run_dir = layout.vault_dir / "runs" / run_id
    ledger = Ledger(run_dir / "ledger.jsonl")
    settings = load_embedding_config()
    manifest = start_manifest(
        run_id,
        argv=sys.argv[1:] if argv is None else list(argv),
        inputs=[layout.cases],
        config={
            "vault_dir": str(layout.vault_dir),
            "split": args.split,
            "dataset_version": pp.DATASET_VERSION,
            "head_commit": cases.head_commit,
            "k_recall": pp.DEFAULT_K_RECALL,
            "k_eval": pp.DEFAULT_K_EVAL_V2,
            "max_per_old_note": pp.MAX_CANDIDATES_PER_OLD_NOTE,
            "embed_provider": settings.provider,
            "embed_model": settings.model,
        },
    )

    build = run_build(layout, cases, split=args.split, ledger=ledger, run_id=run_id)

    append_jsonl(layout.pairs, build.pairs)
    pairs_hash = sha256_file(layout.pairs)
    (layout.vault_dir / PAIRS_HASH_FILENAME).write_text(f"{pairs_hash}  {PAIRS_FILENAME}\n", encoding="utf-8")
    append_jsonl(layout.labels, build.labels)
    labels_hash = sha256_file(layout.labels)
    (layout.vault_dir / LABELS_HASH_FILENAME).write_text(f"{labels_hash}  {LABELS_FILENAME}\n", encoding="utf-8")
    hashes = {PAIRS_FILENAME: pairs_hash, LABELS_FILENAME: labels_hash}
    layout.stats.write_text(
        json.dumps(stats_payload(build, cases, split=args.split, hashes=hashes), ensure_ascii=False, indent=2, sort_keys=True)
        + "\n",
        encoding="utf-8",
    )
    finish_manifest(
        manifest,
        outputs=[layout.vault_dir / name for name in FROZEN_FILES],
        write_to=run_dir / "manifest.json",
    )

    for line in render_table(
        build,
        cases,
        split=args.split,
        elapsed_s=time.monotonic() - started,
        ledger_rows=len(ledger.records()),
        hashes=hashes,
    ):
        print(line)
    check_lines, total = self_check_lines(layout, cases, split=args.split)
    for line in check_lines:
        print(line)
    print(f"run_id: {run_id}")
    return 0 if total == 0 else 1


def _main_check(args: argparse.Namespace, layout: _Layout, cases: pp.PlantedCases) -> int:
    started = time.monotonic()
    missing = [name for name in FROZEN_FILES if not (layout.vault_dir / name).exists()]
    if missing:
        print(f"STOP: {layout.vault_dir} 下缺少 {', '.join(missing)}")
        return 1
    problem = _embed_config_problem()
    if problem:
        print(f"STOP: {problem}")
        return 1

    ok = True
    stored = {PAIRS_FILENAME: sha256_file(layout.pairs), LABELS_FILENAME: sha256_file(layout.labels)}
    for name, hash_name in ((PAIRS_FILENAME, PAIRS_HASH_FILENAME), (LABELS_FILENAME, LABELS_HASH_FILENAME)):
        same = _recorded_hash(layout.vault_dir / hash_name) == stored[name]
        ok = ok and same
        print(f"{hash_name} 与 {name}: {'一致' if same else '不一致（文件被改过）'}")

    check_lines, total = self_check_lines(layout, cases, split=args.split)
    for line in check_lines:
        print(line)
    ok = ok and total == 0

    shared = layout.vault_dir / pp.SHARED_DIRNAME
    shared.mkdir(parents=True, exist_ok=True)
    scratch = tempfile.TemporaryDirectory(prefix="check-", dir=shared)
    try:
        ledger = Ledger(Path(scratch.name) / "ledger.jsonl")
        build = run_build(layout, cases, split=args.split, ledger=ledger, run_id=new_run_id("planted-pairs-check"))
        ledger_rows = len(ledger.records())
    finally:
        scratch.cleanup()
    rebuilt = {
        PAIRS_FILENAME: _sha256_bytes(jsonl_bytes(build.pairs)),
        LABELS_FILENAME: _sha256_bytes(jsonl_bytes(build.labels)),
    }
    print("重建:")
    for line in render_table(
        build, cases, split=args.split, elapsed_s=time.monotonic() - started, ledger_rows=ledger_rows, hashes=rebuilt
    ):
        print(f"  {line}")
    for name in (PAIRS_FILENAME, LABELS_FILENAME):
        same = rebuilt[name] == stored[name]
        ok = ok and same
        print(f"重建的 {name} 与已有的: {'哈希相同' if same else '哈希不同'}（{rebuilt[name]}）")
    print("OK" if ok else "STOP: 有不一致，见上")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
