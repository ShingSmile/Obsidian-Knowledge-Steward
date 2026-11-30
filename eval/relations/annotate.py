"""CLI for T07/T14: export the annotation page, import labels, sample for
the second annotator.

    annotate.py export --annotator primary
    annotate.py import --annotator primary --file <exported.json>
    annotate.py sample-second --n 50

``--version`` (default ``v2``, T14) selects which ``replay_dir(version)``
every subcommand reads and writes; v1's whole-note pairs have no section
fields, so exporting a v1 ``pairs.jsonl`` through this (v2-only) page fails
with a clear error telling the caller to use v2 data instead (see
``backend/app/relations/annotation.py::_group_key``). ``import`` and
``sample-second`` are otherwise version-agnostic -- they just read/write
under whichever version directory is selected.

See ``backend/app/relations/annotation.py`` for the underlying logic (this
script is thin glue: argument parsing, file I/O, printing) and
``.handover/modules/relation/tasks/T14-标注页v2.md`` for the task.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import sys


ROOT_DIR = Path(__file__).resolve().parents[2]
BACKEND_DIR = ROOT_DIR / "backend"
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.relations.annotation import (  # noqa: E402
    export_annotation_page,
    import_labels,
    sample_second,
)
from app.relations.contracts import CandidatePair, LabelRecord  # noqa: E402
from app.relations.jsonl import latest_labels, read_jsonl  # noqa: E402
from app.relations.paths import replay_dir  # noqa: E402

# Same date-seed convention as T04's pool sampling (seed 20261126); fixed so
# "same inputs in -> same sample out" holds unless a caller overrides it.
DEFAULT_SEED = 20261126


def _build_arg_parser() -> "argparse.ArgumentParser":
    import argparse

    parser = argparse.ArgumentParser(prog="annotate.py")
    parser.add_argument(
        "--version", default="v2", help="Replay dataset version directory (default: v2)."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    export_p = sub.add_parser(
        "export", help="Export the single-file annotation page for one annotator."
    )
    export_p.add_argument("--annotator", required=True, choices=["primary", "second"])
    export_p.add_argument(
        "--pairs-file", type=Path, default=None, help="Defaults to <replay_dir>/pairs.jsonl."
    )
    export_p.add_argument(
        "--out", type=Path, default=None, help="Defaults to <replay_dir>/annotate/<annotator>.html."
    )
    export_p.add_argument("--seed", type=int, default=DEFAULT_SEED)

    import_p = sub.add_parser(
        "import", help="Validate and append-only import one exported label file."
    )
    import_p.add_argument("--annotator", required=True, choices=["primary", "second"])
    import_p.add_argument("--file", type=Path, required=True)
    import_p.add_argument(
        "--pairs-file", type=Path, default=None, help="Defaults to <replay_dir>/pairs.jsonl."
    )
    import_p.add_argument(
        "--labels-file",
        type=Path,
        default=None,
        help="Defaults to <replay_dir>/labels.<annotator>.jsonl.",
    )

    sample_p = sub.add_parser(
        "sample-second",
        help="Stratified-sample pairs for the second annotator and export annotate/second.html.",
    )
    sample_p.add_argument("--n", type=int, default=50)
    sample_p.add_argument("--max-non-none", type=int, default=25)
    sample_p.add_argument("--seed", type=int, default=DEFAULT_SEED)
    sample_p.add_argument("--pairs-file", type=Path, default=None)
    sample_p.add_argument(
        "--primary-labels-file",
        type=Path,
        default=None,
        help="Defaults to <replay_dir>/labels.primary.jsonl.",
    )
    sample_p.add_argument(
        "--allowed-dirs",
        default=None,
        help=(
            "Comma-separated folder prefixes, or '*' for everything. Defaults to "
            "replay_config.json's second_annotator_dirs, or '*' if that file is absent."
        ),
    )
    sample_p.add_argument("--out-html", type=Path, default=None)
    sample_p.add_argument("--out-json", type=Path, default=None)

    return parser


def _load_pairs(pairs_file: Path) -> list[CandidatePair]:
    return list(read_jsonl(pairs_file, CandidatePair))


def _count_groups(pairs: list[CandidatePair]) -> int:
    """Number of distinct annotation groups ``pairs`` would render as.

    Mirrors ``annotation.py``'s own ``(new_note.note_key,
    new_section.section_id)`` grouping key (T14: v2 groups by section, not
    by whole note) -- used only to print a count for the operator, never to
    build the page itself. Pairs are v2-only by the time this prints
    (``export_annotation_page`` already succeeded), so ``new_section`` is
    always set here.
    """
    keys = {
        (pair.new_note.note_key, pair.new_section.section_id)
        for pair in pairs
        if pair.new_section is not None
    }
    return len(keys)


def _cmd_export(args: "argparse.Namespace") -> int:
    base = replay_dir(args.version)
    pairs_file = args.pairs_file or (base / "pairs.jsonl")
    if not pairs_file.exists():
        print(f"ERROR: pairs file not found: {pairs_file}", file=sys.stderr)
        return 1

    pairs = _load_pairs(pairs_file)
    out = args.out or (base / "annotate" / f"{args.annotator}.html")
    export_annotation_page(pairs, annotator=args.annotator, seed=args.seed, out=out)
    print(f"wrote {out} ({len(pairs)} pairs, {_count_groups(pairs)} groups, seed={args.seed})")
    return 0


def _cmd_import(args: "argparse.Namespace") -> int:
    base = replay_dir(args.version)
    pairs_file = args.pairs_file or (base / "pairs.jsonl")
    if not pairs_file.exists():
        print(f"ERROR: pairs file not found: {pairs_file}", file=sys.stderr)
        return 1
    if not args.file.exists():
        print(f"ERROR: export file not found: {args.file}", file=sys.stderr)
        return 1

    pairs = _load_pairs(pairs_file)
    pairs_index = {pair.pair_id for pair in pairs}
    labels_path = args.labels_file or (base / f"labels.{args.annotator}.jsonl")

    stats = import_labels(
        args.file, annotator=args.annotator, pairs_index=pairs_index, labels_path=labels_path
    )
    print(
        f"total={stats.total} appended={stats.appended} "
        f"skipped_duplicate={stats.skipped_duplicate} "
        f"rejected_unknown_pair_id={stats.rejected_unknown_pair_id} "
        f"rejected_invalid_label={stats.rejected_invalid_label} "
        f"rejected_annotator_mismatch={stats.rejected_annotator_mismatch} "
        f"-> {labels_path}"
    )
    return 0


def _resolve_allowed_dirs(args: "argparse.Namespace", base: Path) -> list[str]:
    if args.allowed_dirs:
        return [item.strip() for item in args.allowed_dirs.split(",") if item.strip()]

    # replay_config.json lives one level up from the version directory
    # (data/private/replay/replay_config.json, shared across versions) --
    # written by T04, which may not exist yet.
    config_path = base.parent / "replay_config.json"
    if config_path.exists():
        config = json.loads(config_path.read_text(encoding="utf-8"))
        configured = config.get("second_annotator_dirs")
        if configured:
            return list(configured)

    # Confirmed real-world default (Q-002): everything may be shown to the
    # second annotator except structural dirs, which are never in the pool
    # to begin with (excluded earlier, by T04/T06).
    return ["*"]


def _cmd_sample_second(args: "argparse.Namespace") -> int:
    base = replay_dir(args.version)
    pairs_file = args.pairs_file or (base / "pairs.jsonl")
    if not pairs_file.exists():
        print(f"ERROR: pairs file not found: {pairs_file}", file=sys.stderr)
        return 1

    primary_labels_file = args.primary_labels_file or (base / "labels.primary.jsonl")
    if not primary_labels_file.exists():
        print(f"ERROR: primary labels file not found: {primary_labels_file}", file=sys.stderr)
        return 1

    pairs = _load_pairs(pairs_file)
    records = read_jsonl(primary_labels_file, LabelRecord)
    latest = latest_labels(records)
    primary_labels = {
        pair_id: record
        for (pair_id, annotator), record in latest.items()
        if annotator == "primary"
    }

    allowed_dirs = _resolve_allowed_dirs(args, base)
    selected_ids = sample_second(
        pairs,
        primary_labels,
        allowed_dirs=allowed_dirs,
        n=args.n,
        max_non_none=args.max_non_none,
        seed=args.seed,
    )

    by_id = {pair.pair_id: pair for pair in pairs}
    selected_pairs = [by_id[pair_id] for pair_id in selected_ids]

    out_html = args.out_html or (base / "annotate" / "second.html")
    export_annotation_page(selected_pairs, annotator="second", seed=args.seed, out=out_html)

    out_json = args.out_json or (base / "second_pairs.json")
    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_json.write_text(
        json.dumps(
            {
                "seed": args.seed,
                "n": args.n,
                "max_non_none": args.max_non_none,
                "allowed_dirs": allowed_dirs,
                "pair_ids": selected_ids,
                "generated_at": datetime.now(timezone.utc).isoformat(),
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    print(
        f"selected {len(selected_ids)} pairs across {_count_groups(selected_pairs)} groups "
        f"-> {out_html}, {out_json}"
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = _build_arg_parser()
    try:
        args = parser.parse_args(argv)
        if args.command == "export":
            return _cmd_export(args)
        if args.command == "import":
            return _cmd_import(args)
        if args.command == "sample-second":
            return _cmd_sample_second(args)
        print(f"ERROR: unknown command {args.command!r}", file=sys.stderr)
        return 1
    except (OSError, json.JSONDecodeError, RuntimeError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
