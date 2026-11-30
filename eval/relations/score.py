"""CLI for T09: score one run's judgments against gold labels.

    score.py --pairs <pairs.jsonl> --labels <labels.primary.jsonl> \
        --run <run_dir> [--index-ledger <path> ...] \
        [--prices <prices.json>] [--out <dir>] [--summary-out <path>] \
        [--sections-per-note <number | pairs_stats.json>]

``--sections-per-note`` (v2 only, T16): the 每篇新笔记平均章节数 used to fold
per-new-section cost/tokens up to per-new-note numbers. Either a plain
number, or a JSON file path whose top-level ``sections_per_note`` is read
(T13's ``pairs_stats.json``; its ``eligible_sections_per_note``, if present,
is printed in the report header for reference only). Omitted -> cost_100 is
reported as "未折算".

``<run_dir>`` is the *scored* run's artifact bundle (the B/C/D judging run):
    <run_dir>/manifest.json     RunManifest (required)
    <run_dir>/judgments.jsonl   PairJudgment rows for this run (optional; empty if absent)
    <run_dir>/ledger.jsonl      UsageRecord rows (optional; empty if absent)

``--index-ledger`` (repeatable; 2026-11-27 审查补充) points at additional
ledger file(s) holding the whole-library/new-note vectorizing calls.
Indexing is architecturally separate from judging and is commonly logged
under its own run_id (even a shared ledger many judging runs all draw
from): rows there are matched by whether their ``new_note_key`` belongs to
one of *this* run's new notes (not by run_id) -- see
``app.relations.scoring._scope_ledger`` for the exact rule. Pass only the
index-ledger file(s) that are actually relevant to this run; nothing here
further time-scopes them.

This script is itself a run: it writes its own manifest via
``start_manifest(new_run_id("score"), ...)``/``finish_manifest`` (2026-11-27
审查补充), next to the report it produces, so a reported number is always
traceable to *two* runs -- the one being scored and the one that scored it
-- not just one. The report header, report.json and summary.json all carry
both runs' run_id/git_commit/official, and the non-official banner fires if
*either* one is not official.

See ``backend/app/relations/scoring.py`` for the underlying logic (this
script is thin glue: argument parsing, file I/O, printing) and
``.handover/modules/relation/tasks/T09-评分一致率与报表.md`` for the task.

Real candidate pairs/labels/judgments (built by T04/T06/T07) do not exist
yet at the time this CLI was written, so it only ever runs against
explicitly-passed fixture files -- there is no default path into
``data/private/replay/``.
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

from app.relations.contracts import (  # noqa: E402
    CandidatePair,
    LabelRecord,
    PairJudgment,
    RunManifest,
)
from app.relations.jsonl import read_jsonl  # noqa: E402
from app.relations.ledger import Ledger, load_prices  # noqa: E402
from app.relations.manifest import finish_manifest, new_run_id, sha256_file, start_manifest  # noqa: E402
from app.relations.scoring import (  # noqa: E402
    build_report_payload,
    build_summary,
    render_score_report_markdown,
    score_run,
)

_DEFAULT_PRICES = ROOT_DIR / "eval" / "relations" / "prices.json"


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="score.py")
    parser.add_argument("--pairs", type=Path, required=True, help="pairs.jsonl")
    parser.add_argument("--labels", type=Path, required=True, help="gold labels.primary.jsonl")
    parser.add_argument("--run", type=Path, required=True, help="scored run's directory (manifest/judgments/ledger)")
    parser.add_argument(
        "--index-ledger",
        type=Path,
        action="append",
        default=None,
        help="additional ledger file holding indexing calls (repeatable); see module docstring",
    )
    parser.add_argument("--prices", type=Path, default=_DEFAULT_PRICES, help="prices.json")
    parser.add_argument(
        "--out", type=Path, default=None, help="output dir for report.md/report.json/manifest.json; defaults to eval/results/relations/<run_id>/"
    )
    parser.add_argument(
        "--summary-out",
        type=Path,
        default=None,
        help="output path for the summary json; defaults to eval/results/relations/<run_id>-summary.json",
    )
    parser.add_argument(
        "--sections-per-note",
        default=None,
        help="number, or path to a JSON file with top-level 'sections_per_note' (v2 only)",
    )
    return parser


def _resolve_sections_per_note(raw: str | None) -> tuple[float | None, str | None, float | None]:
    """-> (sections_per_note, source description, eligible_sections_per_note)."""
    if raw is None:
        return None, None, None
    try:
        value = float(raw)
    except ValueError:
        path = Path(raw)
        if not path.exists():
            raise ValueError(f"--sections-per-note 既不是数值也不是存在的文件: {raw}")
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or "sections_per_note" not in data:
            raise ValueError(f"{path} 顶层缺少 sections_per_note")
        value = float(data["sections_per_note"])
        eligible = data.get("eligible_sections_per_note")
        eligible_value = float(eligible) if eligible is not None else None
        source = f"{path}（sha256={sha256_file(path)}）"
        _check_factor(value)
        return value, source, eligible_value
    _check_factor(value)
    return value, "命令行直接给定数值", None


def _check_factor(value: float) -> None:
    if not value > 0 or value != value or value == float("inf"):
        raise ValueError(f"折算系数必须是正的有限数: {value}")


def _read_jsonl_or_empty(path: Path, model: type) -> list:
    if not path.exists():
        return []
    return list(read_jsonl(path, model))


def main(argv: list[str] | None = None) -> int:
    parser = _build_arg_parser()
    try:
        args = parser.parse_args(argv)
        index_ledger_paths: list[Path] = list(args.index_ledger or [])

        if not args.pairs.exists():
            print(f"ERROR: pairs file not found: {args.pairs}", file=sys.stderr)
            return 1
        if not args.labels.exists():
            print(f"ERROR: labels file not found: {args.labels}", file=sys.stderr)
            return 1
        manifest_path = args.run / "manifest.json"
        if not manifest_path.exists():
            print(f"ERROR: run manifest not found: {manifest_path}", file=sys.stderr)
            return 1
        if not args.prices.exists():
            print(f"ERROR: prices file not found: {args.prices}", file=sys.stderr)
            return 1
        for index_ledger_path in index_ledger_paths:
            if not index_ledger_path.exists():
                print(f"ERROR: index ledger file not found: {index_ledger_path}", file=sys.stderr)
                return 1

        pairs = read_jsonl(args.pairs, CandidatePair)
        labels = read_jsonl(args.labels, LabelRecord)
        scored_manifest = RunManifest.model_validate_json(manifest_path.read_text(encoding="utf-8"))
        judgments = _read_jsonl_or_empty(args.run / "judgments.jsonl", PairJudgment)
        judgments_path = args.run / "judgments.jsonl"
        ledger_path = args.run / "ledger.jsonl"
        ledger_records = list(Ledger(ledger_path).records())
        for index_ledger_path in index_ledger_paths:
            ledger_records.extend(Ledger(index_ledger_path).records())
        prices = load_prices(args.prices)

        metrics = score_run(pairs, labels, judgments, ledger_records, prices)
        sections_per_note, sections_source, eligible_spn = _resolve_sections_per_note(
            args.sections_per_note
        )

        pairs_hash = sha256_file(args.pairs)
        labels_hash = sha256_file(args.labels)
        price_version = str(prices.get("version", "unknown"))

        # This CLI invocation is itself a run (2026-11-27 审查补充): its own
        # manifest records every input file actually used, including the
        # scored run's judgments/ledger (when present) and every
        # --index-ledger path, so the scoring numbers are traceable back to
        # exactly what was read, not just to the judging run.
        scoring_inputs = [args.pairs, args.labels]
        if judgments_path.exists():
            scoring_inputs.append(judgments_path)
        if ledger_path.exists():
            scoring_inputs.append(ledger_path)
        scoring_inputs.extend(index_ledger_paths)
        scoring_inputs.append(args.prices)

        scoring_manifest = start_manifest(
            new_run_id("score"),
            ["score.py", *(argv if argv is not None else sys.argv[1:])],
            scoring_inputs,
            config={"scored_run_id": scored_manifest.run_id},
        )

        header_kwargs = dict(
            scored_manifest=scored_manifest,
            scoring_manifest=scoring_manifest,
            pairs_hash=pairs_hash,
            labels_hash=labels_hash,
            price_version=price_version,
        )
        factor_kwargs = dict(
            sections_per_note=sections_per_note,
            sections_per_note_source=sections_source,
            eligible_sections_per_note=eligible_spn,
        )
        report_markdown = render_score_report_markdown(metrics, **header_kwargs, **factor_kwargs)
        report_payload = build_report_payload(metrics, **header_kwargs, **factor_kwargs)
        summary_payload = build_summary(metrics, **header_kwargs, **factor_kwargs)

        out_dir = args.out or (ROOT_DIR / "eval" / "results" / "relations" / scored_manifest.run_id)
        out_dir.mkdir(parents=True, exist_ok=True)
        report_md_path = out_dir / "report.md"
        report_json_path = out_dir / "report.json"
        report_md_path.write_text(report_markdown, encoding="utf-8")
        report_json_path.write_text(
            json.dumps(report_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )

        summary_path = args.summary_out or (
            ROOT_DIR / "eval" / "results" / "relations" / f"{scored_manifest.run_id}-summary.json"
        )
        summary_path.parent.mkdir(parents=True, exist_ok=True)
        summary_path.write_text(
            json.dumps(summary_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )

        # manifest 写在报表同目录 (task card 2026-11-27 审查补充).
        scoring_manifest_path = out_dir / "manifest.json"
        scoring_manifest = finish_manifest(
            scoring_manifest,
            outputs=[report_md_path, report_json_path, summary_path],
            write_to=scoring_manifest_path,
        )

        print(
            f"scored_run_id={scored_manifest.run_id} scored_official={scored_manifest.official} "
            f"scoring_run_id={scoring_manifest.run_id} scoring_official={scoring_manifest.official} "
            f"n_pairs={metrics['n_pairs']} "
            f"-> {report_md_path}, {report_json_path}, {summary_path}, {scoring_manifest_path}"
        )
        return 0
    except (OSError, ValueError, KeyError, json.JSONDecodeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
