"""T23 CLI: verify a B+ run's risky judgments (system C) or re-judge them
over both notes' full text (the control C0).

    set -a; source backend/.env; set +a
    backend/.venv/bin/python eval/relations/run_verify.py --system C|C0 \\
        --pairs <pairs.jsonl> --from-run <B+ run dir> --guide <guide.json> \\
        --repo <the vault's git repository> [--config <replay config with exclude_dirs>] \\
        [--min-confidence 0.5] [--max-steps 6] [--limit N] [--out <dir>]

Reads the B+ run's ``judgments.jsonl`` / ``ledger.jsonl`` / ``manifest.json``.
A pair B+ judged merge or supersede, or with confidence below
``--min-confidence``, is escalated; every other pair keeps B+'s judgment
(``app.relations.verify``). ``--repo`` is read through git objects only, as
of each pair's snapshot commit; C0 does not read it. On the teacher's
datasets (M4a: ``teacher-early-v1`` / ``teacher-holdout-v1``, whose snapshot
already holds the new note) C's actions do not see the pair's new note, and
the manifest's config says ``hide_new_note: true``. ``--pairs`` and
``--guide`` must be the very files the B+ run used (their sha256 among its
manifest's inputs). ``--limit`` caps the number of new
sections (in first-appearance order), as in ``run_judges.py``. C's task
message writes each candidate's recall reason the way the B+ run did: the
prompt version in its manifest (``bplus_v1``, or E3a's ``bplus_v2`` that
names only the channels) picks the form, and is recorded as
``config.upstream_prompt_version``.

Writes into ``--out`` (default: ``replay_dir(v2)/runs/<run_id>/`` for
``replay-v2``, ``<directory of --pairs>/runs/<run_id>/`` for the hard sets;
refused if it exists and is not empty):

    judgments.jsonl    one PairJudgment per pair B+ judged (system C / C0)
    ledger.jsonl       the B+ run's ledger rows for these new sections (run_id
                       rewritten to this run's, system kept "Bplus", flag
                       "from_run:<B+ run id>"), then this run's own calls --
                       so scoring this run gives the cost of "B+ plus checking"
    trajectories.jsonl one line per escalated pair (C: every agent step)
    manifest.json      upstream run id and file hashes, inputs, settings, counts

stdout carries counts and cost only. Exit code 0 on success, 1 on bad input,
2 when the run is void: more than 5% of the escalated pairs got no result
because the model service was unavailable (outputs are kept; the manifest's
config records ``invalid_reason``).
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

ROOT_DIR = Path(__file__).resolve().parents[2]
BACKEND_DIR = ROOT_DIR / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.relations.contracts import CandidatePair, PairJudgment, RunManifest, UsageRecord  # noqa: E402
from app.relations.jsonl import append_jsonl, read_jsonl  # noqa: E402
from app.relations.judges.base import SECTION_PAIR_DATASET_VERSIONS, TEACHER_DATASET_VERSIONS, RunContext  # noqa: E402
from app.relations.judges.single_call import DATASET_PROMPT_VERSION, RECALL_REASON_FORMATS, load_guide  # noqa: E402
from app.relations.ledger import Ledger, load_prices, summarize  # noqa: E402
from app.relations.llm import load_chat_config  # noqa: E402
from app.relations.manifest import finish_manifest, new_run_id, sha256_file, start_manifest  # noqa: E402
from app.relations.paths import replay_dir  # noqa: E402
from app.relations.verify import (  # noqa: E402
    DEFAULT_MAX_OBSERVATION_CHARS,
    DEFAULT_MAX_STEPS,
    DEFAULT_MIN_CONFIDENCE,
    PROMPT_PATHS,
    PROMPT_VERSIONS,
    Verifier,
    model_unavailable_error,
    should_escalate,
    unit_key,
    verify_run,
)

PRICES_PATH = ROOT_DIR / "eval" / "relations" / "prices.json"
# Section-pair datasets a B+ run can exist for (run_judges.py accepts them).
_DATASETS = frozenset(DATASET_PROMPT_VERSION) & SECTION_PAIR_DATASET_VERSIONS
_REPLAY_DATA_DIRS: dict[str, str] = {"replay-v2": "v2"}
FROM_RUN_FLAG = "from_run:"
# A run is void when more than this share of the escalated pairs got no result because
# the model service failed (the same bar M1's baseline script holds B to).
MAX_MODEL_UNAVAILABLE_SHARE = 0.05


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="run_verify.py", description="Verify a B+ run (C) or its control (C0).")
    parser.add_argument("--system", required=True, choices=sorted(PROMPT_VERSIONS))
    parser.add_argument("--pairs", type=Path, required=True, help="CandidatePair JSONL (the one the B+ run judged).")
    parser.add_argument("--from-run", type=Path, required=True, help="The B+ run's directory.")
    parser.add_argument("--guide", type=Path, required=True, help="guide.json the B+ run used.")
    parser.add_argument("--repo", type=Path, default=None, help="The vault's git repository (required by C).")
    parser.add_argument("--config", type=Path, default=None, help="Replay config JSON whose 'exclude_dirs' to use.")
    parser.add_argument("--min-confidence", type=float, default=DEFAULT_MIN_CONFIDENCE)
    parser.add_argument("--max-steps", type=int, default=DEFAULT_MAX_STEPS, help="C only: agent step budget.")
    parser.add_argument("--limit", type=int, default=None, help="Only the first N new sections.")
    parser.add_argument("--out", type=Path, default=None, help="Output directory (must not exist, or be empty).")
    return parser


def _out_dir_problem(path: Path) -> str | None:
    if not path.exists():
        return None
    if not path.is_dir():
        return f"{path} already exists and is not a directory"
    if any(path.iterdir()):
        return f"{path} already exists and is not empty (refusing to overwrite a prior run's results)"
    return None


def _load_exclude_dirs(config_path: Path) -> list[str]:
    data = json.loads(config_path.read_text(encoding="utf-8"))
    exclude_dirs = data.get("exclude_dirs", [])
    if not isinstance(exclude_dirs, list):
        raise ValueError("--config: 'exclude_dirs' must be a list")
    return sorted({str(item).strip("/") for item in exclude_dirs if str(item).strip("/")})


def _dataset_version(pairs: list[CandidatePair]) -> str:
    versions = {pair.dataset_version for pair in pairs}
    if len(versions) != 1:
        raise ValueError(f"pairs 文件混了多个 dataset_version：{sorted(versions)}")
    version = next(iter(versions))
    if version not in _DATASETS:
        raise ValueError(f"只接受章节对数据集 {sorted(_DATASETS)}，不接受 {version}")
    for pair in pairs:
        if pair.new_section is None or pair.candidate_section is None:
            raise ValueError(f"{pair.pair_id}: {version} pair 缺少 new_section / candidate_section")
    return version


def _select_units(pairs: list[CandidatePair], limit: int | None) -> list[CandidatePair]:
    """Pairs of the first ``limit`` new sections (first-appearance order), grouped by new section."""
    groups: dict[tuple[str, str], list[CandidatePair]] = {}
    for pair in pairs:
        groups.setdefault(unit_key(pair), []).append(pair)
    keys = list(groups)[:limit] if limit is not None else list(groups)
    return [pair for key in keys for pair in groups[key]]


def _load_upstream(run_dir: Path, dataset_version: str) -> tuple[RunManifest, list[PairJudgment], Path, Path]:
    manifest_path = run_dir / "manifest.json"
    judgments_path = run_dir / "judgments.jsonl"
    ledger_path = run_dir / "ledger.jsonl"
    if not manifest_path.exists() or not judgments_path.exists():
        raise ValueError(f"--from-run {run_dir} 里没有 manifest.json 和 judgments.jsonl")
    manifest = RunManifest.model_validate_json(manifest_path.read_text(encoding="utf-8"))
    judgments = [row for row in read_jsonl(judgments_path, PairJudgment) if isinstance(row, PairJudgment)]
    systems = {judgment.system for judgment in judgments} or {manifest.config.get("system")}
    if systems != {"Bplus"}:
        raise ValueError(f"--from-run 不是 B+ 的运行（system={sorted(map(str, systems))}）")
    recorded = manifest.config.get("dataset_version")
    if recorded is not None and recorded != dataset_version:
        raise ValueError(f"--from-run 的 dataset_version={recorded!r}，和 pairs 的 {dataset_version!r} 不一致")
    return manifest, judgments, judgments_path, ledger_path


def upstream_ledger_rows(
    rows: list[UsageRecord],
    upstream: list[PairJudgment],
    batch: list[CandidatePair],
    *,
    run_id: str,
    upstream_run_id: str,
) -> list[UsageRecord]:
    """The B+ run's ledger rows that belong to ``batch``'s new sections, re-billed to ``run_id``.

    A row belongs when one of the batch's B+ judgments names its call id, or
    when no B+ judgment names it at all (an HTTP attempt that was retried)
    and it is billed to one of the batch's new notes.
    """
    batch_ids = {pair.pair_id for pair in batch}
    batch_notes = {pair.new_note.note_key for pair in batch}
    named_by_batch = {call for judgment in upstream if judgment.pair_id in batch_ids for call in judgment.call_ids}
    named_at_all = {call for judgment in upstream for call in judgment.call_ids}
    selected = []
    for row in rows:
        if row.run_id != upstream_run_id:
            continue
        if row.call_id in named_by_batch or (row.call_id not in named_at_all and row.new_note_key in batch_notes):
            selected.append(
                row.model_copy(update={"run_id": run_id, "flags": [*row.flags, FROM_RUN_FLAG + upstream_run_id]})
            )
    return selected


def main(argv: list[str] | None = None) -> int:
    args = _build_arg_parser().parse_args(argv)
    if args.system == "C" and args.repo is None:
        print("ERROR: --system C 需要 --repo <库的 git 仓库>", file=sys.stderr)
        return 1
    if not 0 <= args.min_confidence <= 1 or args.max_steps < 1 or (args.limit is not None and args.limit < 1):
        print("ERROR: --min-confidence 必须在 0 到 1 之间，--max-steps 和 --limit 必须是正整数", file=sys.stderr)
        return 1

    try:
        if not args.pairs.exists():
            raise ValueError(f"pairs file not found: {args.pairs}")
        pairs = [row for row in read_jsonl(args.pairs, CandidatePair) if isinstance(row, CandidatePair)]
        if not pairs:
            raise ValueError(f"no pairs in {args.pairs}")
        dataset_version = _dataset_version(pairs)
        upstream_manifest, upstream, upstream_judgments_path, upstream_ledger_path = _load_upstream(
            args.from_run, dataset_version
        )
        if sha256_file(args.pairs) not in upstream_manifest.inputs.values():
            raise ValueError(
                "--pairs 和 B+ 那次运行判的 pairs 文件不是同一份（sha256 不在它的运行清单 inputs 里）"
            )
        guide = load_guide(args.guide)
        guide_sha = sha256_file(args.guide)
        if guide_sha not in upstream_manifest.inputs.values():
            raise ValueError("--guide 和 B+ 那次运行用的规范不是同一份（sha256 不同）")
        exclude_dirs = _load_exclude_dirs(args.config) if args.config else []
        if args.repo is not None and not args.repo.exists():
            raise ValueError(f"--repo not found: {args.repo}")
        # E3a: C's task message writes the recall reason the way the B+ run did.
        upstream_prompt_version = upstream_manifest.config.get("prompt_version")
        if upstream_prompt_version is not None and upstream_prompt_version not in RECALL_REASON_FORMATS:
            raise ValueError(f"--from-run 的提示词版本 {upstream_prompt_version!r} 不认识")
    except (ValueError, OSError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    batch = _select_units(pairs, args.limit)
    upstream_by_pair = {judgment.pair_id: judgment for judgment in upstream}
    escalated = sum(should_escalate(upstream_by_pair.get(pair.pair_id), args.min_confidence) for pair in batch)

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

    chat_config = load_chat_config()
    if escalated and (not chat_config.base_url or not chat_config.model):
        print(
            "ERROR: missing chat config; set KS_RELATION_* or KS_CLOUD_* env vars first, "
            "e.g. `set -a; source backend/.env; set +a`.",
            file=sys.stderr,
        )
        return 1

    prompt_path = PROMPT_PATHS[args.system]
    inputs = [args.pairs, args.guide, prompt_path, upstream_judgments_path]
    if upstream_ledger_path.exists():
        inputs.append(upstream_ledger_path)
    config: dict[str, object] = {
        "system": args.system,
        "dataset_version": dataset_version,
        "upstream_run_id": upstream_manifest.run_id,
        "upstream_judgments_sha256": sha256_file(upstream_judgments_path),
        "upstream_ledger_sha256": sha256_file(upstream_ledger_path) if upstream_ledger_path.exists() else None,
        "upstream_prompt_version": upstream_prompt_version,
        "prompt_version": PROMPT_VERSIONS[args.system],
        "min_confidence": args.min_confidence,
        "max_steps": args.max_steps if args.system == "C" else None,
        "max_observation_chars": DEFAULT_MAX_OBSERVATION_CHARS if args.system == "C" else None,
        "limit": args.limit,
        "exclude_dirs": exclude_dirs,
        "guide_rules": len(guide["rules"]),
        "provider": chat_config.provider,
        "model": chat_config.model,
        "temperature": chat_config.temperature,
        "max_tokens": chat_config.max_tokens,
        "json_mode": chat_config.json_mode,
        "timeout_s": chat_config.timeout_s,
        "max_retries": chat_config.max_retries,
    }
    # M4a: the teacher's pairs come from a snapshot that already holds the new
    # note; C's actions must not see it (as in the replay and the live analysis).
    # Only these datasets turn it on, so every other run's manifest is as before.
    hide_new_note = args.system == "C" and dataset_version in TEACHER_DATASET_VERSIONS
    if hide_new_note:
        config["hide_new_note"] = True
    manifest = start_manifest(run_id, list(sys.argv), inputs, config)

    out_dir.mkdir(parents=True, exist_ok=True)
    ledger_path = out_dir / "ledger.jsonl"
    judgments_path = out_dir / "judgments.jsonl"
    trajectories_path = out_dir / "trajectories.jsonl"
    upstream_rows = Ledger(upstream_ledger_path).records()
    copied = upstream_ledger_rows(
        upstream_rows, upstream, batch, run_id=run_id, upstream_run_id=upstream_manifest.run_id
    )
    if copied:
        append_jsonl(ledger_path, copied)

    ledger = Ledger(ledger_path)
    ctx = RunContext(run_id=run_id, ledger=ledger, chat_config=chat_config, out_dir=out_dir)
    verifier = Verifier(
        args.system,
        guide,
        repo=args.repo,
        exclude_dirs=exclude_dirs,
        min_confidence=args.min_confidence,
        max_steps=args.max_steps,
        upstream_prompt_version=upstream_prompt_version,
        hide_new_note=hide_new_note,
    )
    result = verify_run(batch, upstream_by_pair, verifier, ctx)

    append_jsonl(judgments_path, result.judgments)
    with trajectories_path.open("w", encoding="utf-8") as handle:
        for trajectory in result.trajectories:
            handle.write(json.dumps(trajectory, ensure_ascii=False) + "\n")
    outputs = [judgments_path, trajectories_path]
    if ledger_path.exists():
        outputs.append(ledger_path)
    unavailable = result.counts["model_unavailable"]
    invalid_reason: str | None = None
    if unavailable > MAX_MODEL_UNAVAILABLE_SHARE * result.counts["escalated_pairs"]:
        first_error = next(
            error for error in map(model_unavailable_error, result.trajectories) if error is not None
        )
        invalid_reason = (
            f"这次运行作废：送去{'查证' if args.system == 'C' else '重判'}的 {result.counts['escalated_pairs']} 对里，"
            f"{unavailable} 对因为模型服务不可用没有交结果，超过 {MAX_MODEL_UNAVAILABLE_SHARE:.0%}。"
            f"第一条错误：{first_error}"
        )
    config_update = {**manifest.config, "counts": result.counts}
    if invalid_reason is not None:
        config_update["invalid_reason"] = invalid_reason
    manifest = manifest.model_copy(update={"config": config_update})
    finish_manifest(manifest, outputs, out_dir / "manifest.json")

    records = ledger.records()
    prices = load_prices(PRICES_PATH)
    own = [record for record in records if not any(flag.startswith(FROM_RUN_FLAG) for flag in record.flags)]
    own_cost, total_cost = summarize(own, prices), summarize(records, prices)
    counts = result.counts
    currency = prices.get("currency", "")
    print(f"run_id={run_id} system={args.system} upstream={upstream_manifest.run_id} -> {out_dir}")
    print(
        f"新章节 {counts['total_new_sections']}，对 {counts['total_pairs']}"
        f"（B+ 没有判断的对 {counts['upstream_missing']}）"
    )
    print(
        f"送去{'查证' if args.system == 'C' else '重判'}：对 {counts['escalated_pairs']}"
        f"（合并或取代 {counts['escalated_l3']}，低把握 {counts['escalated_low_confidence']}），"
        f"新章节 {counts['escalated_new_sections']}"
    )
    print(
        f"交了结果 {counts['delivered']}，改判 {counts['changed']}，没交结果 {counts['incomplete']}"
        f"（其中合并或取代退成 link {counts['incomplete_l3_to_link']}，快照提交找不到 {counts['snapshot_missing']}），"
        f"证据没核对上 {counts['evidence_unverified']}"
    )
    print(
        "本次调用：{} 次，token 输入 {}（命中缓存 {}），输出 {}".format(
            len(own),
            sum(r.input_tokens for r in own),
            sum(r.cached_input_tokens for r in own),
            sum(r.output_tokens for r in own),
        )
    )
    unpriced = (
        f"，未定价的调用 {total_cost['unpriced_call_count']} 次" if total_cost["unpriced_call_count"] else ""
    )
    print(
        f"费用：本次 {own_cost['total_cost']:.4f} {currency}；"
        f"含抄来的 B+ 账本（{len(copied)} 行）共 {total_cost['total_cost']:.4f} {currency}{unpriced}"
    )
    print(f"因模型服务不可用没交结果：{unavailable} 对（送去的 {counts['escalated_pairs']} 对里）")
    if invalid_reason is not None:
        print(invalid_reason)
        print(invalid_reason, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
