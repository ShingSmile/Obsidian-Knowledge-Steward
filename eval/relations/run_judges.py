"""CLI for T08: run a relation judge (A1 / A2 / B) over a pairs file.

    run_judges.py --system A1 --pairs <pairs.jsonl> [--out <dir>] [--limit N]

Groups ``--pairs`` into judgment units (v1: by new_note_key; v2: by
``(new_note_key, new_section.section_id)``, one B call per new section; first-appearance
order), by the pairs' ``dataset_version`` (mixing versions is an error), judges each note with the chosen system, applies
``enforce_single_l3`` once over everything collected, and writes:

    <out>/judgments.jsonl   -- one PairJudgment per input pair
    <out>/manifest.json     -- RunManifest (git state, input/output hashes)
    <out>/ledger.jsonl      -- UsageRecord rows (only ever written by B)
    <out>/traces.jsonl      -- B's per-call message/response/parse trace

``--out`` defaults to ``replay_dir(<v1|v2 by dataset>)/runs/<run_id>/`` (2026-11-27 审查补充)
for ``replay-v1`` / ``replay-v2``; for the M3 hard sets (``revision-v1`` /
``planted-v1``, T18) it defaults to ``<directory of --pairs>/runs/<run_id>/``.
Whichever directory is used -- default or explicit -- this script refuses
to run if it already exists and is not empty, and never deletes or
truncates anything in it itself: a prior run's results are never silently
clobbered.

Never reads a labels file -- there is no --labels/--annotator argument, by
design (task card "不要做": 不读任何 labels 文件). ``--limit`` caps the
number of judgment units processed (v1: new notes; v2: new sections; not candidate pairs); B's smoke test uses
it to keep a real-model run to exactly 2 notes.

E3a: ``--thinking off`` (B / Bplus) sends every call with thinking disabled;
the manifest's ``config.thinking`` records ``default`` or ``disabled``.
``--prompt-version b_v3`` (B) / ``bplus_v2`` (Bplus) on a section-pair
dataset: the same prompt, recall reasons naming only the channels.

See the task card (``.handover/modules/relation/tasks/T08-判断器A1A2B.md``)
and ``backend/app/relations/judges/`` for the judging logic itself (this
script is thin glue: argument parsing, grouping, file I/O).
"""
from __future__ import annotations

from dataclasses import replace
import sys
from pathlib import Path

from app.relations.contracts import CandidatePair, PairJudgment
from app.relations.jsonl import append_jsonl, read_jsonl
from app.relations.judges.base import SECTION_PAIR_DATASET_VERSIONS, Judge, RunContext, enforce_single_l3
from app.relations.judges.rules import A1Judge, A2Judge
from app.relations.judges.single_call import (
    BPLUS_PROMPT_VERSION,
    DATASET_PROMPT_VERSION,
    PROMPT_PATHS,
    BJudge,
    load_guide,
)
from app.relations.ledger import Ledger
from app.relations.llm import THINKING_DISABLED, load_chat_config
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
    "thinking",
)

# Default output roots for the frozen replay datasets (unchanged). Any other
# known dataset (the T18 hard sets) writes next to its --pairs file instead.
_REPLAY_DATA_DIRS: dict[str, str] = {"replay-v1": "v1", "replay-v2": "v2"}

# E3a: on a section-pair dataset B and B+ may also judge with the request
# format whose recall reason names only the channels (same system prompt).
_SECTION_ALTERNATIVE_PROMPT: dict[str, str] = {"B": "b_v3", "Bplus": "bplus_v2"}
# --thinking -> RunManifest.config["thinking"] (B / B+; A1 / A2 keep None).
_THINKING_IN_MANIFEST: dict[str, str] = {"default": "default", "off": THINKING_DISABLED}


def _build_arg_parser() -> "argparse.ArgumentParser":
    import argparse

    parser = argparse.ArgumentParser(prog="run_judges.py")
    parser.add_argument("--system", required=True, choices=["A1", "A2", "B", "Bplus"])
    parser.add_argument(
        "--guide",
        type=Path,
        default=None,
        help="guide.json (vault guide). Required by --system Bplus, an error for any other system.",
    )
    parser.add_argument("--pairs", type=Path, required=True, help="Path to a CandidatePair JSONL file.")
    parser.add_argument(
        "--out",
        type=Path,
        default=None,
        help="Output directory for judgments.jsonl/manifest.json/ledger.jsonl/traces.jsonl. "
        "Defaults to replay_dir()/runs/<run_id>/ for replay-v1/replay-v2, and to "
        "<directory of --pairs>/runs/<run_id>/ for revision-v1/planted-v1. "
        "Must not already exist non-empty.",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Only judge the first N new notes found in --pairs (default: all).",
    )
    parser.add_argument(
        "--prompt-version",
        choices=sorted(PROMPT_PATHS),
        default=None,
        help="B prompt version. Defaults by dataset version: replay-v1 -> b_v1, "
        "replay-v2 / revision-v1 / planted-v1 -> b_v2 (B+: bplus_v1). On those "
        "section-pair datasets B may also use b_v3 and B+ bplus_v2: the same prompt, "
        "each candidate's recall reason naming only the channels that recalled it.",
    )
    parser.add_argument(
        "--thinking",
        choices=sorted(_THINKING_IN_MANIFEST),
        default="default",
        help="B / Bplus only: 'off' sends every call with thinking disabled; "
        "'default' (the default) sends the request as before.",
    )
    return parser


def _dataset_version(pairs: list[CandidatePair]) -> str:
    """The one ``dataset_version`` shared by all ``pairs``; raises ValueError
    if the file mixes versions or the version is not a known one."""
    versions = {pair.dataset_version for pair in pairs}
    if len(versions) != 1:
        raise ValueError(f"pairs 文件混了多个 dataset_version：{sorted(versions)}")
    version = next(iter(versions))
    if version not in DATASET_PROMPT_VERSION:
        raise ValueError(f"不认识的 dataset_version：{version}")
    return version


def _group_pairs(pairs: list[CandidatePair], dataset_version: str) -> dict[tuple[str, ...], list[CandidatePair]]:
    """Group pairs into judgment units, in first-appearance order: v1 -> one
    new note; v2 -> one new section ``(new_note_key, section_id)``. A v2 pair
    without ``new_section`` raises (never silently falls back to per-note)."""
    groups: dict[tuple[str, ...], list[CandidatePair]] = {}
    for pair in pairs:
        if dataset_version in SECTION_PAIR_DATASET_VERSIONS:
            if pair.new_section is None or pair.candidate_section is None:
                raise ValueError(f"{pair.pair_id}: {dataset_version} pair 缺少 new_section / candidate_section")
            key = (pair.new_note.note_key, pair.new_section.section_id)
        else:
            key = (pair.new_note.note_key,)
        groups.setdefault(key, []).append(pair)
    return groups


def _build_judge(system: str, prompt_version: str, guide: dict | None = None) -> Judge:
    if system == "A1":
        return A1Judge()
    if system == "A2":
        return A2Judge()
    if system == "Bplus":
        return BJudge(prompt_version=prompt_version, system="Bplus", guide=guide)
    return BJudge(prompt_version=prompt_version)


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

    if (args.system == "Bplus") != (args.guide is not None):
        parser.error("--system Bplus 必须带 --guide <guide.json>；别的方案不能带 --guide")
    if args.thinking != "default" and args.system not in ("B", "Bplus"):
        parser.error("--thinking 只对调模型的 B、Bplus 有用")

    if not args.pairs.exists():
        print(f"ERROR: pairs file not found: {args.pairs}", file=sys.stderr)
        return 1

    pairs = list(read_jsonl(args.pairs, CandidatePair))
    if not pairs:
        print(f"ERROR: no pairs in {args.pairs}", file=sys.stderr)
        return 1

    try:
        dataset_version = _dataset_version(pairs)
        groups = _group_pairs(pairs, dataset_version)
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    guide = None
    if args.system == "Bplus":
        if dataset_version not in SECTION_PAIR_DATASET_VERSIONS:
            print(f"ERROR: Bplus 只接受章节对数据集，不接受 {dataset_version}", file=sys.stderr)
            return 1
        try:
            guide = load_guide(args.guide)
        except ValueError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1

    expected_prompt = BPLUS_PROMPT_VERSION if args.system == "Bplus" else DATASET_PROMPT_VERSION[dataset_version]
    allowed_prompts = [expected_prompt]
    if dataset_version in SECTION_PAIR_DATASET_VERSIONS and args.system in _SECTION_ALTERNATIVE_PROMPT:
        allowed_prompts.append(_SECTION_ALTERNATIVE_PROMPT[args.system])
    prompt_version = args.prompt_version or expected_prompt
    if prompt_version not in allowed_prompts:
        print(
            f"ERROR: --prompt-version {prompt_version} 与数据版本 {dataset_version} 不匹配"
            f"（应为 {' 或 '.join(allowed_prompts)}）",
            file=sys.stderr,
        )
        return 1
    prompt_path = PROMPT_PATHS[prompt_version]

    run_id = new_run_id(args.system)
    if args.out is not None:
        out_dir = args.out
    elif dataset_version in _REPLAY_DATA_DIRS:
        out_dir = replay_dir(_REPLAY_DATA_DIRS[dataset_version]) / "runs" / run_id
    else:
        out_dir = args.pairs.parent / "runs" / run_id

    problem = _out_dir_problem(out_dir)
    if problem is not None:
        print(f"ERROR: {problem}", file=sys.stderr)
        return 1

    config_for_manifest: dict[str, object] = {
        "system": args.system,
        "limit": args.limit,
        "dataset_version": dataset_version,
    }
    config_for_manifest.update(dict.fromkeys(_MODEL_CALL_CONFIG_KEYS))  # None placeholders

    chat_config = None
    if args.system in ("B", "Bplus"):
        chat_config = load_chat_config()
        if not chat_config.base_url or not chat_config.model:
            print(
                f"ERROR: missing chat config for --system {args.system}; set KS_RELATION_* "
                "or KS_CLOUD_* env vars first, e.g. "
                "`set -a; source backend/.env; set +a`.",
                file=sys.stderr,
            )
            return 1
        if args.thinking == "off":
            chat_config = replace(chat_config, thinking=THINKING_DISABLED)
        config_for_manifest.update(
            provider=chat_config.provider,
            model=chat_config.model,
            prompt_version=prompt_version,
            temperature=chat_config.temperature,
            max_tokens=chat_config.max_tokens,
            json_mode=chat_config.json_mode,
            timeout_s=chat_config.timeout_s,
            max_retries=chat_config.max_retries,
            thinking=_THINKING_IN_MANIFEST[args.thinking],
        )

    # The prompt file is hashed into every run's manifest, not just B's --
    # keeps `inputs`'s key set identical across systems, and records which
    # exact b_v1.md existed at run time even for a rule-based run.
    manifest_inputs = [args.pairs, prompt_path]
    if guide is not None:
        manifest_inputs.append(args.guide)
        config_for_manifest["guide_rules"] = len(guide["rules"])
    manifest = start_manifest(run_id, list(sys.argv), manifest_inputs, config_for_manifest)

    out_dir.mkdir(parents=True, exist_ok=True)
    judgments_path = out_dir / "judgments.jsonl"
    ledger_path = out_dir / "ledger.jsonl"
    traces_path = out_dir / "traces.jsonl"

    ledger = Ledger(ledger_path)
    ctx = RunContext(run_id=run_id, ledger=ledger, chat_config=chat_config, out_dir=out_dir)
    judge = _build_judge(args.system, prompt_version, guide)

    unit_keys = list(groups.keys())
    if args.limit is not None:
        unit_keys = unit_keys[: args.limit]

    judged_pairs: list[CandidatePair] = []
    judgments: list[PairJudgment] = []
    for unit_key in unit_keys:
        note_pairs = groups[unit_key]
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
        f"run_id={run_id} system={args.system} dataset={dataset_version} "
        f"notes={len({key[0] for key in unit_keys})} units={len(unit_keys)} "
        f"pairs={len(judged_pairs)} judgments={len(judgments)} -> {judgments_path}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
