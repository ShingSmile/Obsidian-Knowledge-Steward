"""T05 CLI: checkout + sync + recall for one pool note_key, for debugging.

    recall_debug.py --note-key <pool 里任一 key> [--version v1] [--k 10] [--show-titles]

Checks the replay clone out to that note's ``snapshot_commit``, brings the
shared snapshot index + vector cache up to date (``snapshot.sync_index`` /
``CachedEmbedder``), warms the new note's own vectors, then runs
``candidates.recall()`` and prints the top ``--k`` candidates.

Privacy: stdout only ever contains note_key, commit hashes, ranks, scores
and counts -- never a title, path or body. ``--show-titles`` additionally
prints each candidate's title; it exists for a human user running this
interactively at their own discretion and is never passed by any other
script or automation in this repo.

The replay clone (``shared_dir()/vault-clone``, T11 rework: one shared copy
reused by every dataset version, not forked per version) is a shared
resource: this script records whatever commit it had checked out *before*
it touched anything, and always restores that in a ``finally`` block, even
on error -- so running this never leaves the clone parked on a different
commit.
"""
from __future__ import annotations

import argparse
import dataclasses
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time

ROOT_DIR = Path(__file__).resolve().parents[2]
BACKEND_DIR = ROOT_DIR / "backend"
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.indexing.parser import parse_markdown_note  # noqa: E402
from app.relations.candidates import (  # noqa: E402
    CandidateHit,
    SectionHit,
    count_empty_shell_sections,
    parse_new_note_stable,
    recall,
    recall_sections,
    section_ref_from_v2,
)
from app.relations.contracts import NoteVersion  # noqa: E402
from app.relations.jsonl import read_jsonl  # noqa: E402
from app.relations.ledger import Ledger  # noqa: E402
from app.relations.manifest import finish_manifest, new_run_id, start_manifest  # noqa: E402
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
from app.relations.timeline import PoolEntry, build_lineage, read_blob  # noqa: E402

DEFAULT_SNAPSHOT_DB_FILENAME = "snapshot.sqlite3"


def _run_git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return result.stdout


def _load_pool_entry(pool_path: Path, note_key: str) -> PoolEntry:
    for entry in read_jsonl(pool_path, PoolEntry):
        assert isinstance(entry, PoolEntry)
        if entry.note_key == note_key:
            return entry
    raise SystemExit(f"STOP: note_key not found in pool: {note_key}")


def _load_exclude_dirs(config_path: Path) -> list[str]:
    data = json.loads(config_path.read_text(encoding="utf-8"))
    exclude_dirs = data.get("exclude_dirs", [])
    if not isinstance(exclude_dirs, list):
        raise ValueError(f"{config_path}: 'exclude_dirs' must be a list")
    return [str(item) for item in exclude_dirs]


def _build_new_note(repo: Path, lineages: dict, entry: PoolEntry) -> NoteVersion:
    lineage = lineages.get(entry.note_key)
    if lineage is None:
        raise SystemExit(f"STOP: note_key not found in lineage: {entry.note_key}")
    version = next((v for v in lineage.versions if v.commit == entry.content_commit), None)
    if version is None:
        raise SystemExit("STOP: pool entry's content_commit has no matching lineage version.")
    content = read_blob(repo, version.blob)

    with tempfile.TemporaryDirectory() as temp_dir:
        temp_path = Path(temp_dir) / (Path(entry.path).name or "note.md")
        temp_path.write_text(content, encoding="utf-8")
        parsed = parse_markdown_note(temp_path)

    folder = Path(entry.path).parent.as_posix()
    if folder == ".":
        folder = ""

    return NoteVersion(
        note_key=entry.note_key,
        path=entry.path,
        title=parsed.title,
        commit=entry.content_commit,
        first_add_time=entry.first_add_time,
        folder=folder,
        aliases=list(parsed.aliases),
        content=content,
        char_count=len(content),
    )


def _new_note_chunk_texts(new_note: NoteVersion) -> list[str]:
    parsed = parse_new_note_stable(new_note)
    return [chunk.text for chunk in parsed.chunks_v2]


def _list_sections(clone_dir: Path, entry: PoolEntry) -> int:
    """Print the new note's section ids / whether the heading path is empty / body chars."""
    from app.relations.candidates import section_body_char_count

    lineages = build_lineage(clone_dir)
    new_note = _build_new_note(clone_dir, lineages, entry)
    parsed = parse_new_note_stable(new_note)
    print(f"新笔记 note_key={entry.note_key} 章节数={len(parsed.sections_v2)}")
    for section in parsed.sections_v2:
        print(
            f"section_id={section.section_id}\theading_empty={not (section.heading_path or '')}"
            f"\tpseudo={section.is_pseudo}\tchars={section.char_count}"
            f"\tbody_chars={section_body_char_count(section.text)}"
        )
    return 0


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="recall_debug.py",
        description="Checkout + sync + four-channel recall for one pool note_key (T05 debug CLI).",
    )
    parser.add_argument("--note-key", required=True, help="A note_key from pool.jsonl.")
    parser.add_argument(
        "--section",
        default=None,
        help="T12: recall candidate SECTIONS for this section_id of the note. "
        "Omit to just list the note's section ids (heading empty?, body chars) "
        "-- unless --note-level is given.",
    )
    parser.add_argument(
        "--note-level",
        action="store_true",
        help="Run the original T05 note-level recall (no --section needed).",
    )
    parser.add_argument("--version", default="v1", help="Replay dataset version sub-directory (default: v1).")
    parser.add_argument("--k", type=int, default=10, help="Number of fused candidates to print (default: 10).")
    parser.add_argument(
        "--show-titles",
        action="store_true",
        help="Also print each candidate's title. For interactive human use only -- "
        "no other script in this repo passes this flag.",
    )
    parser.add_argument("--clone-dir", type=Path, default=None, help="Override the vault clone directory.")
    parser.add_argument("--config", type=Path, default=None, help="Override replay_config.json path.")
    parser.add_argument("--db-path", type=Path, default=None, help="Override the snapshot sqlite db path.")
    parser.add_argument("--embed-cache-path", type=Path, default=None, help="Override the embed cache path.")
    return parser


def _run_section_mode(
    args: argparse.Namespace,
    *,
    entry: PoolEntry,
    new_note: NoteVersion,
    embedder: CachedEmbedder,
    cache: EmbedCache,
    embed_model: str,
    db_path: Path,
    lineages: dict,
    clone_dir: Path,
    run_dir: Path,
    manifest,  # noqa: ANN001
    sync_stats_path: Path,
) -> int:
    parsed = parse_new_note_stable(new_note)
    section = next((s for s in parsed.sections_v2 if s.section_id == args.section), None)
    if section is None:
        raise SystemExit(f"STOP: section_id not in note {entry.note_key}: {args.section}")
    new_section = section_ref_from_v2(section)

    commit_time = commit_time_of(clone_dir, entry.snapshot_commit)
    lineage_index = path_index_at(lineages, commit_time)

    shells = count_empty_shell_sections(db_path, excluded_note_paths=[new_note.path])
    results: list[SectionHit] = recall_sections(
        db_path,
        new_section,
        new_note,
        lineage_index=lineage_index,
        k=args.k,
        embed_cache=cache,
        embed_model=embed_model,
        embedder=embedder,
    )
    print(f"新笔记 note_key={entry.note_key} section_id={new_section.section_id}")
    print(f"本次排除的空壳章节数: {shells}")
    print(f"向量缓存命中={embedder.cache_hit_count} 新算={embedder.cache_miss_count}（累计，含索引）")
    print(f"候选章节数: {len(results)}")
    for hit in results:
        channel_bits = " ".join(
            f"{c.channel}:rank={c.rank},score={c.score:.4f}" for c in hit.recall.channels
        )
        print(
            f"#{hit.recall.fused_rank}\tnote_key={hit.note_key}\tsection_id={hit.section_id}\t"
            f"heading_empty={not hit.heading_path}\tfused_score={hit.recall.fused_score:.6f}\t{channel_bits}"
        )
    finish_manifest(manifest, outputs=[sync_stats_path], write_to=run_dir / "manifest.json")
    print(f"账本: {run_dir / 'ledger.jsonl'}")
    print(f"同步统计: {sync_stats_path}")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = _build_arg_parser().parse_args(argv)

    base_dir = replay_dir(args.version)
    clone_dir: Path = args.clone_dir or (shared_dir() / "vault-clone")
    config_path: Path = args.config or (base_dir.parent / "replay_config.json")
    db_path: Path = args.db_path or (shared_dir() / DEFAULT_SNAPSHOT_DB_FILENAME)
    cache_path: Path = args.embed_cache_path or (shared_dir() / DEFAULT_EMBED_CACHE_FILENAME)
    pool_path = base_dir / "pool.jsonl"

    embed_settings = load_embedding_config()
    if not (embed_settings.base_url and embed_settings.model):
        print(
            "STOP: KS_RELATION_EMBED_BASE_URL / KS_RELATION_EMBED_MODEL 未配置。"
            "先 `set -a; source backend/.env; set +a` 再运行。"
        )
        return 1

    entry = _load_pool_entry(pool_path, args.note_key)
    exclude_dirs = _load_exclude_dirs(config_path)

    if args.section is None and not args.note_level:
        return _list_sections(clone_dir, entry)

    run_id = new_run_id("index")
    run_dir = base_dir / "runs" / run_id
    ledger = Ledger(run_dir / "ledger.jsonl")

    manifest = start_manifest(
        run_id,
        argv=sys.argv[1:] if argv is None else list(argv),
        inputs=[pool_path, config_path],
        config={
            "note_key": entry.note_key,
            "snapshot_commit": entry.snapshot_commit,
            "version": args.version,
            "k": args.k,
            "embed_provider": embed_settings.provider,
            "embed_model": embed_settings.model,
        },
    )

    original_head = _run_git(clone_dir, "rev-parse", "HEAD").strip()
    cache = EmbedCache(cache_path)
    try:
        # build_lineage() walks history from whatever is currently checked
        # out backwards, so it must run *before* checkout() moves the clone
        # to entry.snapshot_commit -- snapshot_commit is deliberately the
        # commit right before the new note was added, so a lineage walk
        # from there would never see the new note's own lineage at all.
        # (path_index_at()'s own commit_time cutoff below is what actually
        # restricts the *library* view to snapshot_commit's state; lineages
        # itself just needs to cover at least up through content_commit.)
        lineages = build_lineage(clone_dir)

        print(f"checkout -> {entry.snapshot_commit[:7]}")
        checkout(clone_dir, entry.snapshot_commit)

        embedder = CachedEmbedder(embed_settings, cache, ledger, run_id)
        index_start = time.monotonic()
        stats = sync_index(db_path, clone_dir, exclude_dirs=exclude_dirs, embedder=embedder)
        index_elapsed_s = time.monotonic() - index_start
        print(
            f"索引完成，用时 {index_elapsed_s:.1f}s："
            f"扫描={stats.scanned_notes} 新建={stats.created_notes} 更新={stats.updated_notes} "
            f"跳过={stats.skipped_unchanged_notes} 删除={stats.deleted_notes} "
            f"章节表补建行数={stats.section_fts_backfilled_rows} "
            f"向量缓存命中={stats.cached_segment_count} 新算={stats.embedded_segment_count} "
            f"修正段数={stats.clamped_chunk_count}"
        )

        run_dir.mkdir(parents=True, exist_ok=True)
        sync_stats_path = run_dir / "sync_stats.json"
        sync_stats_path.write_text(
            json.dumps(dataclasses.asdict(stats), indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )

        new_note = _build_new_note(clone_dir, lineages, entry)

        if args.section is not None:
            return _run_section_mode(
                args,
                entry=entry,
                new_note=new_note,
                embedder=embedder,
                cache=cache,
                embed_model=embed_settings.model,
                db_path=db_path,
                lineages=lineages,
                clone_dir=clone_dir,
                run_dir=run_dir,
                manifest=manifest,
                sync_stats_path=sync_stats_path,
            )

        # Warm the new note's own v2-segment vectors, attributed to this
        # note's own cost (task card §6, 2026-11-27 审查补充: pass
        # new_note_key here; sync_index's own library-indexing calls above
        # never pass it, so that stays a one-off, unattributed cost).
        embedder.embed(_new_note_chunk_texts(new_note), new_note_key=entry.note_key)

        commit_time = commit_time_of(clone_dir, entry.snapshot_commit)
        lineage_index = path_index_at(lineages, commit_time)

        results: list[CandidateHit] = recall(
            db_path,
            new_note,
            lineage_index=lineage_index,
            k=args.k,
            embed_cache=cache,
            embed_model=embed_settings.model,
        )

        title_by_path: dict[str, str] = {}
        if args.show_titles:
            import sqlite3

            connection = sqlite3.connect(db_path)
            try:
                for row in connection.execute("SELECT path, title FROM note;"):
                    title_by_path[row[0]] = row[1]
            finally:
                connection.close()

        print(f"新笔记 note_key={entry.note_key}")
        print(f"候选数: {len(results)}")
        for hit in results:
            channel_bits = " ".join(
                f"{channel_hit.channel}:rank={channel_hit.rank},score={channel_hit.score:.4f}"
                for channel_hit in hit.recall.channels
            )
            line = (
                f"#{hit.recall.fused_rank}\tnote_key={hit.note_key}\t"
                f"fused_score={hit.recall.fused_score:.6f}\t{channel_bits}"
            )
            if args.show_titles:
                line += f"\ttitle={title_by_path.get(hit.path, '?')!r}"
            print(line)

        outputs: list[Path] = [sync_stats_path]
        finish_manifest(manifest, outputs=outputs, write_to=run_dir / "manifest.json")
        print(f"账本: {run_dir / 'ledger.jsonl'}")
        print(f"同步统计: {sync_stats_path}")
        print(f"manifest: {run_dir / 'manifest.json'}")
        return 0
    finally:
        cache.close()
        checkout(clone_dir, original_head)


if __name__ == "__main__":
    raise SystemExit(main())
