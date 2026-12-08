"""T21b CLI: extract a vault guide from a git repository of Markdown notes.

    set -a; source backend/.env; set +a
    backend/.venv/bin/python eval/relations/extract_guide.py --repo <git repo> \\
        (--until <commit> | --before <YYYY-MM-DD>) [--config replay_config.json] \\
        [--scan <existing scan.json>] --out <dir>

Scans the history up to the cutoff (or reads ``--scan``, which must be a scan
of that same cutoff with the same ``exclude_dirs``), lets the guide agent
read the scan through its four read-only actions, fills in each rule's
evidence from the scan and writes into ``--out`` (which must not exist yet,
or be empty):

    guide.json     the guide (validated)        guide.md     its rendering
    trace.jsonl    one line per agent step      ledger.jsonl one row per HTTP attempt
    scan.json      the scan (only when --scan is not given)
    manifest.json  command, code version, clean / dirty tree, prompt and scan sha256

stdout carries counts and cost only. Exit code: 0 with a guide, 2 when the
agent handed in no accepted result (budget used up, model error, or a result
rejected twice), 1 on bad input.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import sys

ROOT_DIR = Path(__file__).resolve().parents[2]
BACKEND_DIR = ROOT_DIR / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.relations.guide.extract import (  # noqa: E402
    DEFAULT_MAX_OBSERVATION_CHARS,
    DEFAULT_MAX_STEPS,
    PROMPT_PATH,
    PROMPT_VERSION,
    SYSTEM,
    extract_guide,
)
from app.relations.guide.scan import HistoryScan, commit_before, scan_history  # noqa: E402
from app.relations.guide.schema import render_guide  # noqa: E402
from app.relations.judges.base import RunContext  # noqa: E402
from app.relations.ledger import Ledger, load_prices, summarize  # noqa: E402
from app.relations.llm import load_chat_config  # noqa: E402
from app.relations.manifest import finish_manifest, new_run_id, start_manifest  # noqa: E402

PRICES_PATH = ROOT_DIR / "eval" / "relations" / "prices.json"


def _load_exclude_dirs(config_path: Path) -> list[str]:
    """``exclude_dirs`` from a replay config (same format and check as ``guide_scan.py``)."""
    data = json.loads(config_path.read_text(encoding="utf-8"))
    exclude_dirs = data.get("exclude_dirs", [])
    if not isinstance(exclude_dirs, list):
        raise ValueError("--config: 'exclude_dirs' must be a list")
    return [str(item) for item in exclude_dirs]


def _parse_before(text: str) -> datetime:
    moment = datetime.fromisoformat(text)
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=timezone.utc)


def _resolve_commit(repo: Path, rev: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}"],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise ValueError("--until does not name a commit in --repo")
    return result.stdout.strip()


def _out_dir_problem(path: Path) -> str | None:
    if not path.exists():
        return None
    if not path.is_dir():
        return f"{path} already exists and is not a directory"
    if any(path.iterdir()):
        return f"{path} already exists and is not empty (refusing to mix with a prior run)"
    return None


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="extract_guide.py", description="Extract a vault guide (T21b).")
    parser.add_argument("--repo", type=Path, required=True, help="Git repository of the vault (read only).")
    cutoff = parser.add_mutually_exclusive_group(required=True)
    cutoff.add_argument("--until", help="Cutoff commit (inclusive).")
    cutoff.add_argument("--before", help="Cutoff = last first-parent commit before this date (UTC if no zone).")
    parser.add_argument("--config", type=Path, default=None, help="Replay config JSON whose 'exclude_dirs' to use.")
    parser.add_argument("--scan", type=Path, default=None, help="An existing scan.json of the same cutoff.")
    parser.add_argument("--out", type=Path, required=True, help="Output directory (must not exist, or be empty).")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_arg_parser().parse_args(argv)
    repo: Path = args.repo
    problem = _out_dir_problem(args.out)
    if problem is not None:
        print(f"ERROR: {problem}", file=sys.stderr)
        return 1

    try:
        exclude_dirs = sorted({d.strip("/") for d in _load_exclude_dirs(args.config) if d.strip("/")}) if args.config else []
        until = _resolve_commit(repo, args.until) if args.until else commit_before(repo, _parse_before(args.before))
        if args.scan is not None:
            scan = HistoryScan.model_validate_json(args.scan.read_text(encoding="utf-8"))
            if scan.until_commit != until:
                raise ValueError("--scan was made at a different cutoff than --until / --before")
            if sorted(scan.params.exclude_dirs) != exclude_dirs:
                raise ValueError("--scan was made with different exclude_dirs than --config")
        else:
            scan = scan_history(repo, until=until, exclude_dirs=exclude_dirs)
    except (ValueError, OSError, subprocess.CalledProcessError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    chat_config = load_chat_config()
    if scan.events and (not chat_config.base_url or not chat_config.model):
        print(
            "ERROR: missing chat config; set KS_RELATION_* or KS_CLOUD_* env vars first, "
            "e.g. `set -a; source backend/.env; set +a`.",
            file=sys.stderr,
        )
        return 1

    args.out.mkdir(parents=True, exist_ok=True)
    if args.scan is not None:
        scan_path = args.scan
    else:
        scan_path = args.out / "scan.json"
        scan_path.write_text(scan.to_json(), encoding="utf-8")

    run_id = new_run_id(SYSTEM)
    config = {
        "system": SYSTEM,
        "until_commit": scan.until_commit,
        "exclude_dirs": exclude_dirs,
        "prompt_version": PROMPT_VERSION,
        "max_steps": DEFAULT_MAX_STEPS,
        "max_observation_chars": DEFAULT_MAX_OBSERVATION_CHARS,
        "provider": chat_config.provider,
        "model": chat_config.model,
        "temperature": chat_config.temperature,
        "max_tokens": chat_config.max_tokens,
        "json_mode": chat_config.json_mode,
        "timeout_s": chat_config.timeout_s,
        "max_retries": chat_config.max_retries,
    }
    manifest = start_manifest(run_id, list(sys.argv), [PROMPT_PATH, scan_path], config)

    ledger_path = args.out / "ledger.jsonl"
    ctx = RunContext(run_id=run_id, ledger=Ledger(ledger_path), chat_config=chat_config, out_dir=args.out)
    extraction = extract_guide(scan, repo, ctx)

    trace_path = args.out / "trace.jsonl"
    steps = extraction.agent.steps if extraction.agent is not None else []
    with trace_path.open("w", encoding="utf-8") as handle:
        for step in steps:
            handle.write(json.dumps(step.to_dict(), ensure_ascii=False) + "\n")
    outputs = [trace_path]
    if args.scan is None:
        outputs.append(scan_path)
    if extraction.guide is not None:
        guide_path, md_path = args.out / "guide.json", args.out / "guide.md"
        guide_path.write_text(json.dumps(extraction.guide, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        md_path.write_text(render_guide(extraction.guide), encoding="utf-8")
        outputs += [guide_path, md_path]
    if ledger_path.exists():
        outputs.append(ledger_path)
    stop_reason = extraction.agent.stop_reason if extraction.agent is not None else "no_events"
    manifest = manifest.model_copy(
        update={
            "config": {
                **manifest.config,
                "stop_reason": stop_reason,
                "rules_proposed": extraction.proposed_rules,
                "rules_dropped": extraction.dropped_rules,
            }
        }
    )
    finish_manifest(manifest, outputs, args.out / "manifest.json")

    records = Ledger(ledger_path).records()
    prices = load_prices(PRICES_PATH)
    cost = summarize(records, prices)
    rules = len(extraction.guide["rules"]) if extraction.guide is not None else 0
    print(f"截止提交: {scan.until_commit[:8]}，重合事件: {scan.counts.events}")
    print(f"结束原因: {stop_reason}，步数: {len(steps)}")
    print(f"模型调用: {len(extraction.agent.call_ids) if extraction.agent else 0} 次（账本 {len(records)} 行）")
    print(
        "token: 输入 {} （其中命中缓存 {}），输出 {}".format(
            sum(r.input_tokens for r in records),
            sum(r.cached_input_tokens for r in records),
            sum(r.output_tokens for r in records),
        )
    )
    unpriced = f"，未定价的调用 {cost['unpriced_call_count']} 次" if cost["unpriced_call_count"] else ""
    print(f"费用: {cost['total_cost']:.4f} {prices.get('currency', '')}{unpriced}")
    print(f"规则: 提出 {extraction.proposed_rules} 条，没有证据丢掉 {extraction.dropped_rules} 条，留下 {rules} 条")
    return 0 if extraction.guide is not None else 2


if __name__ == "__main__":
    raise SystemExit(main())
