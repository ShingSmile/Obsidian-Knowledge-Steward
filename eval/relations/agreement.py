"""CLI for T09: compare primary vs second annotator labels.

    agreement.py --pairs <pairs.jsonl> --primary <labels.primary.jsonl> \
        --second <labels.second.jsonl> [--out <agreement.md>]

See ``backend/app/relations/agreement.py`` for the underlying logic (this
script is thin glue: argument parsing, file I/O, printing) and
``.handover/modules/relation/tasks/T09-评分一致率与报表.md`` for the task.

``--pairs`` is only used for context (N_pairs vs. N_second coverage, and an
orphan-id sanity check); ``agreement()`` itself only needs the two label
files.

This script is itself a run (2026-11-27 审查补充): it writes its own
manifest via ``start_manifest(new_run_id("agreement"), ...)``/
``finish_manifest``, next to agreement.md, with ``inputs`` = pairs/primary/
second. The report header carries that run's run_id/git_commit/official,
and the non-official banner fires if it is not official (there is no
separate "被评运行" here -- agreement compares two annotators, not a
system run).
"""
from __future__ import annotations

import argparse
from pathlib import Path
import sys

ROOT_DIR = Path(__file__).resolve().parents[2]
BACKEND_DIR = ROOT_DIR / "backend"
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.relations.agreement import agreement, render_agreement_markdown  # noqa: E402
from app.relations.contracts import CandidatePair, LabelRecord  # noqa: E402
from app.relations.jsonl import latest_labels, read_jsonl  # noqa: E402
from app.relations.manifest import finish_manifest, new_run_id, sha256_file, start_manifest  # noqa: E402


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="agreement.py")
    parser.add_argument("--pairs", type=Path, required=True, help="pairs.jsonl")
    parser.add_argument("--primary", type=Path, required=True, help="labels.primary.jsonl")
    parser.add_argument("--second", type=Path, required=True, help="labels.second.jsonl")
    parser.add_argument(
        "--out", type=Path, default=None, help="output path for agreement.md; defaults next to --second"
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_arg_parser()
    try:
        args = parser.parse_args(argv)

        for label, path in (("pairs", args.pairs), ("primary", args.primary), ("second", args.second)):
            if not path.exists():
                print(f"ERROR: {label} file not found: {path}", file=sys.stderr)
                return 1

        pairs = read_jsonl(args.pairs, CandidatePair)
        primary_records = read_jsonl(args.primary, LabelRecord)
        second_records = read_jsonl(args.second, LabelRecord)

        result = agreement(primary_records, second_records)

        pairs_index = {pair.pair_id for pair in pairs}
        second_ids = {
            pair_id
            for (pair_id, annotator) in latest_labels(second_records)
            if annotator == "second"
        }
        orphan_second_count = len(second_ids - pairs_index)

        pairs_hash = sha256_file(args.pairs)
        primary_hash = sha256_file(args.primary)
        second_hash = sha256_file(args.second)

        # This CLI invocation is itself a run (2026-11-27 审查补充).
        scoring_manifest = start_manifest(
            new_run_id("agreement"),
            ["agreement.py", *(argv if argv is not None else sys.argv[1:])],
            [args.pairs, args.primary, args.second],
            config={},
        )

        markdown = render_agreement_markdown(
            result,
            scoring_manifest=scoring_manifest,
            pairs_total=len(pairs),
            pairs_hash=pairs_hash,
            primary_hash=primary_hash,
            second_hash=second_hash,
            orphan_second_count=orphan_second_count,
        )

        out_path = args.out or (args.second.parent / "agreement.md")
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(markdown, encoding="utf-8")

        # manifest 写在报表同目录 (task card 2026-11-27 审查补充).
        scoring_manifest_path = out_path.parent / "manifest.json"
        scoring_manifest = finish_manifest(
            scoring_manifest, outputs=[out_path], write_to=scoring_manifest_path
        )

        print(
            f"n_common={result['n_common']} n_second={result['n_second']} "
            f"raw_agreement={result['raw_agreement']} cohen_kappa={result['cohen_kappa']} "
            f"scoring_run_id={scoring_manifest.run_id} scoring_official={scoring_manifest.official} "
            f"-> {out_path}, {scoring_manifest_path}"
        )
        return 0
    except (OSError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
