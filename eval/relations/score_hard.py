"""CLI for T18: score one run on an M3 hard set (merge / supersede only).

    score_hard.py --pairs <pairs.jsonl> --labels <labels.jsonl> --run <run_dir> \
        [--prices <prices.json>] --out <dir> [--summary-out <path>] \
        [--cluster candidate-note]

Only ``revision-v1`` / ``planted-v1`` pairs are accepted (a mix, or any other
dataset, exits 1); gold is the latest ``annotator == "program"`` label per
pair. ``score.py`` still refuses these two datasets as unknown -- they are
scored here only. See ``backend/app/relations/hard_scoring.py`` for the rules.

``<run_dir>`` is the scored run's bundle, the same as for ``score.py``:
    <run_dir>/manifest.json     RunManifest (required)
    <run_dir>/judgments.jsonl   PairJudgment rows (optional; empty if absent)
    <run_dir>/ledger.jsonl      UsageRecord rows (optional; empty if absent)

Writes ``report.md``, ``report.json`` and this scoring run's own
``manifest.json`` into ``--out``, plus the summary JSON at ``--summary-out``
(default ``<out>/summary.json``).

``--cluster candidate-note`` (T24a, off by default) adds the per-file view:
labeled new sections are put on the file of their labeled pair's candidate
note, and harmful / missed file counts are reported next to the per-section
ones for all, dev, test and every category. Without it the outputs are
unchanged.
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
    CLUSTER_CHOICES,
    build_hard_report_payload,
    build_hard_summary,
    check_run_dataset,
    render_hard_report_markdown,
    run_system,
    score_hard_run,
)
from app.relations.jsonl import read_jsonl  # noqa: E402
from app.relations.ledger import Ledger, load_prices  # noqa: E402
from app.relations.manifest import finish_manifest, new_run_id, sha256_file, start_manifest  # noqa: E402

_DEFAULT_PRICES = ROOT_DIR / "eval" / "relations" / "prices.json"


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="score_hard.py")
    parser.add_argument("--pairs", type=Path, required=True, help="hard-set pairs.jsonl")
    parser.add_argument("--labels", type=Path, required=True, help="labels jsonl holding the program labels")
    parser.add_argument("--run", type=Path, required=True, help="scored run's directory (manifest/judgments/ledger)")
    parser.add_argument("--prices", type=Path, default=_DEFAULT_PRICES, help="prices.json")
    parser.add_argument("--out", type=Path, required=True, help="output dir for report.md/report.json/manifest.json")
    parser.add_argument(
        "--summary-out", type=Path, default=None, help="summary json path; defaults to <out>/summary.json"
    )
    parser.add_argument(
        "--cluster",
        choices=list(CLUSTER_CHOICES),
        default=None,
        help="also report per file (candidate-note: the labeled pair's candidate note); off by default",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(argv)
    try:
        manifest_path = args.run / "manifest.json"
        for label, path in (
            ("pairs file", args.pairs),
            ("labels file", args.labels),
            ("run manifest", manifest_path),
            ("prices file", args.prices),
        ):
            if not path.exists():
                print(f"ERROR: {label} not found: {path}", file=sys.stderr)
                return 1

        pairs = read_jsonl(args.pairs, CandidatePair)
        labels = read_jsonl(args.labels, LabelRecord)
        scored_manifest = RunManifest.model_validate_json(manifest_path.read_text(encoding="utf-8"))
        judgments_path = args.run / "judgments.jsonl"
        ledger_path = args.run / "ledger.jsonl"
        judgments = list(read_jsonl(judgments_path, PairJudgment)) if judgments_path.exists() else []
        ledger_records = Ledger(ledger_path).records()
        prices = load_prices(args.prices)

        metrics = score_hard_run(pairs, labels, judgments, ledger_records, prices, cluster=args.cluster)  # type: ignore[arg-type]
        check_run_dataset(scored_manifest, str(metrics["dataset_version"]))

        inputs = [args.pairs, args.labels]
        inputs.extend(path for path in (judgments_path, ledger_path) if path.exists())
        inputs.append(args.prices)
        config: dict[str, object] = {
            "scored_run_id": scored_manifest.run_id,
            "dataset_version": metrics["dataset_version"],
        }
        if args.cluster is not None:
            config["cluster"] = args.cluster
        scoring_manifest = start_manifest(
            new_run_id("score-hard"),
            ["score_hard.py", *(argv if argv is not None else sys.argv[1:])],
            inputs,
            config=config,
        )
        header = dict(
            scored_manifest=scored_manifest,
            scored_system=run_system(scored_manifest, judgments),  # type: ignore[arg-type]
            scoring_manifest=scoring_manifest,
            pairs_hash=sha256_file(args.pairs),
            labels_hash=sha256_file(args.labels),
            price_version=str(prices.get("version", "unknown")),
        )

        args.out.mkdir(parents=True, exist_ok=True)
        report_md_path = args.out / "report.md"
        report_json_path = args.out / "report.json"
        summary_path = args.summary_out or (args.out / "summary.json")
        report_md_path.write_text(render_hard_report_markdown(metrics, **header), encoding="utf-8")  # type: ignore[arg-type]
        report_json_path.write_text(
            json.dumps(build_hard_report_payload(metrics, **header), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        summary_path.parent.mkdir(parents=True, exist_ok=True)
        summary_path.write_text(
            json.dumps(build_hard_summary(metrics, **header), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        scoring_manifest_path = args.out / "manifest.json"
        scoring_manifest = finish_manifest(
            scoring_manifest, outputs=[report_md_path, report_json_path, summary_path], write_to=scoring_manifest_path
        )

        print(
            f"dataset={metrics['dataset_version']} scored_run_id={scored_manifest.run_id} "
            f"scoring_run_id={scoring_manifest.run_id} official={scoring_manifest.official} "
            f"n_pairs={metrics['n_pairs']} -> {report_md_path}, {report_json_path}, {summary_path}, "
            f"{scoring_manifest_path}"
        )
        return 0
    except (OSError, ValueError, KeyError, json.JSONDecodeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
