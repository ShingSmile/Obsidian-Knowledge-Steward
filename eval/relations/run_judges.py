"""CLI for T08: run a relation judge (A1 / A2 / B) over a pairs file.

    run_judges.py --system A1 --pairs <pairs.jsonl> [--out <dir>] [--limit N]

Groups ``--pairs`` by new_note_key (preserving the order each note first
appears in the file), judges each note with the chosen system, applies
``enforce_single_l3`` once over everything collected, and writes:

    <out>/judgments.jsonl   -- one PairJudgment per input pair
    <out>/manifest.json     -- RunManifest (git state, input/output hashes)
    <out>/ledger.jsonl      -- UsageRecord rows (only ever written by B)
    <out>/traces.jsonl      -- B's per-call message/response/parse trace

``--out`` defaults to ``replay_dir()/runs/<run_id>/`` (2026-11-27 审查补充).
Whichever directory is used -- default or explicit -- this script refuses
to run if it already exists and is not empty, and never deletes or
truncates anything in it itself: a prior run's results are never silently
clobbered.

Never reads a labels file -- there is no --labels/--annotator argument, by
design (task card "不要做": 不读任何 labels 文件). ``--limit`` caps the
number of *new notes* processed (not candidate pairs); B's smoke test uses
it to keep a real-model run to exactly 2 notes.

See the task card (``.handover/modules/relation/tasks/T08-判断器A1A2B.md``)
and ``backend/app/relations/judges/`` for the judging logic itself (this
script is thin glue: argument parsing, grouping, file I/O).
"""
from __future__ import annotations

import sys
from pathlib import Path

from app.relations.contracts import CandidatePair, PairJudgment
from app.relations.jsonl import append_jsonl, read_jsonl
from app.relations.judges.base import Judge, RunContext, enforce_single_l3
from app.relations.judges.rules import A1Judge, A2Judge
from app.relations.judges.single_call import PROMPT_PATH, PROMPT_VERSION, BJudge
from app.relations.ledger import Ledger
from app.relations.llm import load_chat_config
from app.relations.manifest import finish_manifest, new_run_id, start_manifest
from app.relations.paths import replay_dir

# Keys always present in RunManifest.config, for every --system (task card,
# 2026-11-27 审查补充: "config 记 ... 保持字段一致"). A1/A2 never call a
# model, so they fill the model-call-only keys with None rather than
# omitting them -- a reader diffing two manifests sees the same shape.
_MODEL_CALL_CONFIG_KEYS = (
    "provider",
    "model",
    "prompt_version",
    "temperature",
    "max_tokens",
    "json_mode",
    "timeout_s",
    "max_retries",
)


def _build_arg_parser() -> "argparse.ArgumentParser":
    import argparse

    parser = argparse.ArgumentParser(prog="run_judges.py")
    parser.add_argument("--system", required=True, choices=["A1", "A2", "B"])
    parser.add_argument("--pairs", type=Path, required=True, help="Path to a CandidatePair JSONL file.")
    parser.add_argument(
        "--out",
        type=Path,
        default=None,
        help="Output directory for judgments.jsonl/manifest.json/ledger.jsonl/traces.jsonl. "
        "Defaults to replay_dir()/runs/<run_id>/. Must not already exist non-empty.",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Only judge the first N new notes found in --pairs (default: all).",
    )
    return parser


def _group_by_new_note(pairs: list[CandidatePair]) -> dict[str, list[CandidatePair]]:
    groups: dict[str, list[CandidatePair]] = {}
    for pair in pairs:
        groups.setdefault(pair.new_note.note_key, []).append(pair)
    return groups


def _build_judge(system: str) -> Judge:
    if system == "A1":
        return A1Judge()
    if system == "A2":
        return A2Judge()
    return BJudge()


def _out_dir_problem(path: Path) -> str | None:
    """None if ``path`` is safe to use as a fresh --out dir (does not exist
    yet, or exists and is an empty directory); otherwise a human-readable
    reason it is not (task card, 2026-11-27 审查补充: "指定的 --out 已存在
    且非空时报错退出，绝不清空已有结果"). Never deletes or modifies
    ``path`` itself -- only inspects it."""
    if not path.exists():
        return None
    if not path.is_dir():
        return f"{path} already exists and is not a directory"
    if any(path.iterdir()):
        return f"{path} already exists and is not empty (refusing to overwrite a prior run's results)"
    return None


def main(argv: list[str] | None = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(argv)

    if not args.pairs.exists():
        print(f"ERROR: pairs file not found: {args.pairs}", file=sys.stderr)
        return 1

    pairs = list(read_jsonl(args.pairs, CandidatePair))
    if not pairs:
        print(f"ERROR: no pairs in {args.pairs}", file=sys.stderr)
        return 1

    run_id = new_run_id(args.system)
    out_dir = args.out if args.out is not None else (replay_dir() / "runs" / run_id)

    problem = _out_dir_problem(out_dir)
    if problem is not None:
        print(f"ERROR: {problem}", file=sys.stderr)
        return 1

    config_for_manifest: dict[str, object] = {"system": args.system, "limit": args.limit}
    config_for_manifest.update(dict.fromkeys(_MODEL_CALL_CONFIG_KEYS))  # None placeholders

    chat_config = None
    if args.system == "B":
        chat_config = load_chat_config()
        if not chat_config.base_url or not chat_config.model:
            print(
                "ERROR: missing chat config for --system B; set KS_RELATION_* "
                "or KS_CLOUD_* env vars first, e.g. "
                "`set -a; source backend/.env; set +a`.",
                file=sys.stderr,
            )
            return 1
        config_for_manifest.update(
            provider=chat_config.provider,
            model=chat_config.model,
            prompt_version=PROMPT_VERSION,
            temperature=chat_config.temperature,
            max_tokens=chat_config.max_tokens,
            json_mode=chat_config.json_mode,
            timeout_s=chat_config.timeout_s,
            max_retries=chat_config.max_retries,
        )

    # The prompt file is hashed into every run's manifest, not just B's --
    # keeps `inputs`'s key set identical across systems, and records which
    # exact b_v1.md existed at run time even for a rule-based run.
    manifest = start_manifest(run_id, list(sys.argv), [args.pairs, PROMPT_PATH], config_for_manifest)

    out_dir.mkdir(parents=True, exist_ok=True)
    judgments_path = out_dir / "judgments.jsonl"
    ledger_path = out_dir / "ledger.jsonl"
    traces_path = out_dir / "traces.jsonl"

    ledger = Ledger(ledger_path)
    ctx = RunContext(run_id=run_id, ledger=ledger, chat_config=chat_config, out_dir=out_dir)
    judge = _build_judge(args.system)

    groups = _group_by_new_note(pairs)
    note_keys = list(groups.keys())
    if args.limit is not None:
        note_keys = note_keys[: args.limit]

    judged_pairs: list[CandidatePair] = []
    judgments: list[PairJudgment] = []
    for note_key in note_keys:
        note_pairs = groups[note_key]
        judged_pairs.extend(note_pairs)
        judgments.extend(judge.judge_note(note_pairs, ctx))

    judgments = enforce_single_l3(judgments, judged_pairs)
    # out_dir was just confirmed empty (or freshly created) above, so a
    # plain append can never mix into a stale prior run's judgments.jsonl.
    append_jsonl(judgments_path, judgments)

    outputs = [judgments_path]
    if ledger_path.exists():
        outputs.append(ledger_path)
    if traces_path.exists():
        outputs.append(traces_path)
    finish_manifest(manifest, outputs, out_dir / "manifest.json")

    print(
        f"run_id={run_id} system={args.system} notes={len(note_keys)} "
        f"pairs={len(judged_pairs)} judgments={len(judgments)} -> {judgments_path}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
