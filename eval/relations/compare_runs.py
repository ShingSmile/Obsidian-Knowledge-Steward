"""CLI for T18: paired comparison of two runs on the same pairs.

    compare_runs.py --pairs <pairs.jsonl> --labels <labels.jsonl> \
        --run-a <run_dir> --run-b <run_dir> --out <dir>

Works on the real replay set (``replay-v2``, gold = primary annotator) and on
the two hard sets (``revision-v1`` / ``planted-v1``, gold = program labels).
Per new section it decides, for each run, "harmful" and (on should-propose
sections only) "missed" with the same rules as ``score_hard.py``; on
``replay-v2`` these equal ``score.py``'s ``by_new_section`` and
``l3_section_miss``. For each it writes a 2x2 table, the exact McNemar p and
a fixed-seed bootstrap CI of the rate difference. See
``backend/app/relations/hard_scoring.py::compare_two_runs``.

Each ``<run_dir>`` needs ``manifest.json``; ``judgments.jsonl`` is read if
present (pairs a run did not judge count as ``none``, and how many each run
is missing is reported). Writes ``compare.md``, ``compare.json`` and this
comparison's own ``manifest.json`` into ``--out``.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

ROOT_DIR = Path(__file__).resolve().parents[2]
BACKEND_DIR = ROOT_DIR / "backend"
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.relations.contracts import CandidatePair, LabelRecord, PairJudgment, RunManifest  # noqa: E402
from app.relations.hard_scoring import (  # noqa: E402
    build_compare_payload,
    check_run_dataset,
    compare_two_runs,
    render_compare_markdown,
    run_system,
)
from app.relations.jsonl import read_jsonl  # noqa: E402
from app.relations.manifest import finish_manifest, new_run_id, sha256_file, start_manifest  # noqa: E402


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="compare_runs.py")
    parser.add_argument("--pairs", type=Path, required=True, help="pairs.jsonl both runs judged")
    parser.add_argument("--labels", type=Path, required=True, help="labels jsonl (primary or program labels)")
    parser.add_argument("--run-a", type=Path, required=True, help="run A's directory (manifest/judgments)")
    parser.add_argument("--run-b", type=Path, required=True, help="run B's directory (manifest/judgments)")
    parser.add_argument("--out", type=Path, required=True, help="output dir for compare.md/compare.json/manifest.json")
    return parser


def _load_run(run_dir: Path) -> tuple[RunManifest, list[PairJudgment], list[Path]]:
    manifest_path = run_dir / "manifest.json"
    if not manifest_path.exists():
        raise ValueError(f"run manifest not found: {manifest_path}")
    manifest = RunManifest.model_validate_json(manifest_path.read_text(encoding="utf-8"))
    judgments_path = run_dir / "judgments.jsonl"
    if not judgments_path.exists():
        return manifest, [], []
    return manifest, list(read_jsonl(judgments_path, PairJudgment)), [judgments_path]  # type: ignore[arg-type]


def main(argv: list[str] | None = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(argv)
    try:
        for label, path in (("pairs file", args.pairs), ("labels file", args.labels)):
            if not path.exists():
                print(f"ERROR: {label} not found: {path}", file=sys.stderr)
                return 1

        pairs = read_jsonl(args.pairs, CandidatePair)
        labels = read_jsonl(args.labels, LabelRecord)
        manifest_a, judgments_a, inputs_a = _load_run(args.run_a)
        manifest_b, judgments_b, inputs_b = _load_run(args.run_b)

        result = compare_two_runs(pairs, labels, judgments_a, judgments_b)  # type: ignore[arg-type]
        for manifest in (manifest_a, manifest_b):
            check_run_dataset(manifest, str(result["dataset_version"]))

        compare_manifest = start_manifest(
            new_run_id("compare"),
            ["compare_runs.py", *(argv if argv is not None else sys.argv[1:])],
            [args.pairs, args.labels, *inputs_a, *inputs_b],
            config={
                "run_a": manifest_a.run_id,
                "run_b": manifest_b.run_id,
                "dataset_version": result["dataset_version"],
                "bootstrap": result["bootstrap"],
            },
        )
        header = dict(
            manifest_a=manifest_a,
            system_a=run_system(manifest_a, judgments_a),
            manifest_b=manifest_b,
            system_b=run_system(manifest_b, judgments_b),
            compare_manifest=compare_manifest,
            pairs_hash=sha256_file(args.pairs),
            labels_hash=sha256_file(args.labels),
        )

        args.out.mkdir(parents=True, exist_ok=True)
        md_path = args.out / "compare.md"
        json_path = args.out / "compare.json"
        md_path.write_text(render_compare_markdown(result, **header), encoding="utf-8")  # type: ignore[arg-type]
        json_path.write_text(
            json.dumps(build_compare_payload(result, **header), ensure_ascii=False, indent=2) + "\n",  # type: ignore[arg-type]
            encoding="utf-8",
        )
        manifest_path = args.out / "manifest.json"
        compare_manifest = finish_manifest(compare_manifest, outputs=[md_path, json_path], write_to=manifest_path)

        harmful, miss = result["harmful"], result["miss"]
        print(
            f"dataset={result['dataset_version']} run_a={manifest_a.run_id} run_b={manifest_b.run_id} "
            f"new_sections={result['new_section_count']} "
            f"harmful a={harmful['a']['k']}/{harmful['a']['n']} b={harmful['b']['k']}/{harmful['b']['n']} "  # type: ignore[index]
            f"miss a={miss['a']['k']}/{miss['a']['n']} b={miss['b']['k']}/{miss['b']['n']} "  # type: ignore[index]
            f"-> {md_path}, {json_path}, {manifest_path}"
        )
        return 0
    except (OSError, ValueError, KeyError, json.JSONDecodeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
