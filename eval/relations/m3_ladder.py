"""T24a: one command runs A1, A2, B, B+, C and C0 on one split of one dataset,
checks every run, scores it, compares four pairs of systems and writes a
summary.

    backend/.venv/bin/python eval/relations/m3_ladder.py \\
        --pairs <pairs.jsonl> --labels <labels.jsonl> --guide <guide.json> \\
        --repo <the vault's git repository> --split dev|test|all --out <batch dir> \\
        [--config <replay config>] [--systems A1,A2,B,Bplus,C0,C] [--reuse-runs <dir>] [--trial] \\
        [--first-pass-thinking default|off] [--request-format v2|v3]

E3a: ``--first-pass-thinking off`` and ``--request-format v3`` reach only B
and B+ (``run_judges.py --thinking off`` / ``--prompt-version b_v3|bplus_v2``);
C and C0 still think at every step and follow the B+ run's request format on
their own. Both are recorded in the summary, and a resumed or reused B / B+
run made with another thinking setting or prompt version is refused (step 6).
At their defaults the commands are exactly the ones before E3a.

M4a: ``--labels`` may be left out. The batch then only judges (steps 1-4 and
6-8 as below; no scoring, comparisons or link-rules report): the summary's
``results`` and ``comparisons`` are empty, ``link_rules`` and
``inputs.labels_sha256`` are null, and stdout lists each run with its
checks. The teacher's training data (``teacher-early-v1``,
``teacher-holdout-v1``, made from the real vault, so C needs ``--config``)
has no labels and is accepted only this way. With ``--labels`` everything is
as before.

B, B+, C and C0 call the model: export its settings before running (for
example ``set -a; source backend/.env; set +a``). A1 and A2 never do.
``--guide`` is needed when B+, C or C0 is among ``--systems``; ``--repo``
when C is. ``--config`` (the replay config, whose ``exclude_dirs`` the
verifying agent's tools treat as invisible) is passed on to ``run_verify.py``;
it is required when C runs on a dataset made from the real vault
(``replay-v2``, ``revision-v1``), so that C reads the vault the replay saw.

Steps:

1. Pre-checks. Without ``--trial`` the working tree must be clean (an official
   run's manifest has ``official=true``) and an ``--out`` inside the repo must
   be git-ignored. The guide must pass validation; the pairs must be one
   section-pair dataset (``replay-v2``, ``revision-v1`` or ``planted-v1``).
   ``--out`` may already hold an earlier attempt of this batch: only finished
   runs (step 6), the same ``pairs.jsonl``, and the outputs this script
   rewrites (``scores/``, ``compare/``, ``logs/``, ``ladder_summary.json``).
2. The pairs whose ``split`` is ``--split`` are copied, byte for byte, into
   ``<out>/pairs.jsonl`` (``all``: the whole file); every run judges that file.
   The labels file is used as given.
3. Runs, each into ``<out>/<system>/``: A1, then A2; B and B+ at the same time;
   then C and C0 at the same time, both from this batch's B+ run.
4. After each run: exit code 0 (``run_verify.py``'s exit code 2, a void run,
   is a failure), a manifest, the judgments' hash equal to the manifest's,
   failed plus missing judgments at most 5% of the pairs, failed chat calls
   counted. A system that fails stops the batch with a non-zero exit code;
   whatever was written stays.
5. Scoring: ``score.py`` on ``replay-v2`` (plus ``link_rules_report.py`` on B+'s
   judgments), ``score_hard.py`` on the two hard sets (``revision-v1`` with
   ``--cluster candidate-note``). ``compare_runs.py`` on B vs B+, B+ vs C,
   C0 vs C and B vs C (pairs whose two systems are both in the batch).
   Consecutive scoring / comparison calls are 1 second apart: their run ids
   only have one-second resolution.
6. Resuming: a system whose ``<out>/<system>/`` already holds a finished run
   (manifest present, judgments hash as recorded, judged this very
   ``<out>/pairs.jsonl``) is not run again. ``--reuse-runs <dir>`` does the
   same with run directories elsewhere (``<dir>/<system>/``); those may have
   judged another file, but its sha256 must equal ``<out>/pairs.jsonl``'s.
7. Same day: every run's start and finish time goes into the summary; when
   B, B+, C and C0 did not all start on the same UTC day the summary says so
   and stdout warns (only runs of the same day are compared with each other).
8. ``<out>/ladder_summary.json`` and a short table on stdout.

Layout of ``<out>``::

    pairs.jsonl                    the split (step 2)
    <system>/                      runs made here (not the ones reused from --reuse-runs)
    scores/<system>/               score.py or score_hard.py output
    scores/Bplus-link-rules.json   link_rules_report.py --json (replay-v2 only)
    compare/<a>-vs-<b>/            compare_runs.py output
    logs/<step>-<UTC time>.log     each subprocess's output
    ladder_summary.json

When a subprocess exits non-zero its last lines are printed and the batch
stops. stdout and the summary carry counts, hashes and run ids only; never a
note's path, title or text.
"""
from __future__ import annotations

import argparse
from collections.abc import Callable, Sequence
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import time

ROOT_DIR = Path(__file__).resolve().parents[2]
BACKEND_DIR = ROOT_DIR / "backend"
EVAL_DIR = ROOT_DIR / "eval" / "relations"
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.relations.contracts import CandidatePair, LabelRecord, PairJudgment, RunManifest  # noqa: E402
from app.relations.guide.schema import load_guide  # noqa: E402
from app.relations.hard_scoring import (  # noqa: E402
    CLUSTER_CANDIDATE_NOTE,
    REAL_DATASET_VERSION,
    display_system,
    gold_labels,
    section_outcomes,
)
from app.relations.jsonl import read_jsonl  # noqa: E402
from app.relations.judges.base import TEACHER_DATASET_VERSIONS  # noqa: E402
from app.relations.ledger import Ledger  # noqa: E402
from app.relations.manifest import git_state, new_run_id, sha256_file  # noqa: E402
from app.relations.scoring import _latest_judgment_by_pair  # noqa: E402

SUMMARY_KIND = "m3-ladder-summary"
SUMMARY_FILENAME = "ladder_summary.json"
SYSTEMS: tuple[str, ...] = ("A1", "A2", "B", "Bplus", "C0", "C")
MODEL_SYSTEMS: tuple[str, ...] = ("B", "Bplus", "C", "C0")
GUIDE_SYSTEMS: tuple[str, ...] = ("Bplus", "C", "C0")
VERIFY_SYSTEMS: tuple[str, ...] = ("C", "C0")
# M4a: the teacher's datasets have no labels; they are judged only (no --labels).
UNLABELED_DATASETS: tuple[str, ...] = tuple(sorted(TEACHER_DATASET_VERSIONS))
DATASETS: tuple[str, ...] = (REAL_DATASET_VERSION, "revision-v1", "planted-v1", *UNLABELED_DATASETS)
# Made from the real vault: C must be given the replay config (its exclude_dirs).
REAL_VAULT_DATASETS: tuple[str, ...] = (REAL_DATASET_VERSION, "revision-v1", *UNLABELED_DATASETS)
SPLITS: tuple[str, ...] = ("dev", "test", "all")
# (A, B) of each paired comparison, in report order.
COMPARISONS: tuple[tuple[str, str], ...] = (("B", "Bplus"), ("Bplus", "C"), ("C0", "C"), ("B", "C"))
# Run order: one list per phase; systems of one phase run at the same time.
PHASES: tuple[tuple[str, ...], ...] = (("A1",), ("A2",), ("B", "Bplus"), ("C", "C0"))
# The bar M1's baseline script holds B to: failed + missing judgments over pairs.
MAX_FAILED_OR_MISSING_SHARE = 0.05
# run_verify.py flags the ledger rows it copies from the B+ run with this prefix.
FROM_RUN_FLAG = "from_run:"
# Outputs this script writes itself (rewritten on a resumed batch).
OWN_ENTRIES: frozenset[str] = frozenset({"pairs.jsonl", SUMMARY_FILENAME, "scores", "compare", "logs"})
TAIL_LINES = 20
SCORE_PAUSE_S = 1.0
LINK_RULES_FILENAME = "Bplus-link-rules.json"
LINK_RULES_STAGE = "p4"  # after all four link rules (L_spec / Lp_spec)
# E3a: options that reach only the two single-call systems (B, B+). C and C0
# keep their own settings and follow the B+ run's request format on their own.
FIRST_PASS_SYSTEMS: tuple[str, ...] = ("B", "Bplus")
THINKING_CHOICES: tuple[str, ...] = ("default", "off")
DEFAULT_THINKING = "default"
# --first-pass-thinking -> what run_judges.py records as the manifest's config.thinking
# (a run made before E3a has no such key: it ran with the default).
THINKING_IN_MANIFEST: dict[str, str] = {"default": "default", "off": "disabled"}
DEFAULT_REQUEST_FORMAT = "v2"
# --request-format -> the prompt version B and B+ judge with. v2 passes no
# --prompt-version (run_judges.py's defaults on the section-pair datasets).
REQUEST_FORMAT_PROMPTS: dict[str, dict[str, str]] = {
    "v2": {"B": "b_v2", "Bplus": "bplus_v1"},
    "v3": {"B": "b_v3", "Bplus": "bplus_v2"},
}

Launch = Callable[[list[str], Path, "Path | None"], Callable[[], int]]


class LadderError(Exception):
    """A pre-check or a step failed; the message says which and why."""


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def parse_systems(raw: str) -> list[str]:
    """``A1,A2,...`` -> the systems in run order; unknown names raise."""
    names = [name.strip() for name in raw.split(",") if name.strip()]
    unknown = sorted(set(names) - set(SYSTEMS))
    if unknown or not names:
        raise LadderError(f"--systems 只认 {','.join(SYSTEMS)}，收到 {raw!r}")
    return [system for system in SYSTEMS if system in names]


def split_keys(split: str) -> list[str]:
    """Which ``by_split`` blocks the summary carries for this split."""
    return ["all", "dev", "test"] if split == "all" else [split]


def cut_split(data: bytes, split: str) -> bytes:
    """The lines of a pairs file whose ``split`` is ``split``, each byte for
    byte as in ``data`` (``all``: ``data`` unchanged)."""
    if split == "all":
        return data
    kept = []
    for line in data.splitlines(keepends=True):
        if line.strip() and json.loads(line).get("split") == split:
            kept.append(line)
    return b"".join(kept)


def _tail(path: Path | None, lines: int = TAIL_LINES) -> str:
    if path is None or not path.exists():
        return "（没有输出）"
    text = path.read_text(encoding="utf-8", errors="replace").splitlines()
    return "\n".join(text[-lines:]) if text else "（没有输出）"


def _utc_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")


def _iso(value: datetime | None) -> str | None:
    return value.astimezone(timezone.utc).isoformat() if value is not None else None


def _kn(ratio: dict[str, object]) -> dict[str, object]:
    return {"k": ratio["k"], "n": ratio["n"]}


def launch_process(cmd: list[str], stdout_path: Path, stderr_path: Path | None = None) -> Callable[[], int]:
    """Start ``cmd`` from the repo root; stdout (and stderr, unless
    ``stderr_path`` is given) go to files. Returns a function that waits for
    the exit code."""
    stdout_path.parent.mkdir(parents=True, exist_ok=True)
    out = stdout_path.open("w", encoding="utf-8")
    err = stderr_path.open("w", encoding="utf-8") if stderr_path is not None else None
    process = subprocess.Popen(
        cmd, cwd=ROOT_DIR, stdout=out, stderr=err if err is not None else subprocess.STDOUT
    )

    def wait() -> int:
        try:
            return process.wait()
        finally:
            out.close()
            if err is not None:
                err.close()

    return wait


def worktree_dirty() -> bool:
    return git_state(ROOT_DIR)[1]


def out_dir_is_ignored(out: Path) -> bool | None:
    """None when ``out`` is outside the repo; else whether git ignores it."""
    try:
        out.resolve().relative_to(ROOT_DIR)
    except ValueError:
        return None
    probe = out.resolve() / ".probe"
    result = subprocess.run(
        ["git", "-C", str(ROOT_DIR), "check-ignore", "-q", "--", str(probe)], capture_output=True, check=False
    )
    return result.returncode == 0


# ---------------------------------------------------------------------------
# Run checks
# ---------------------------------------------------------------------------


def _resolve_input(key: str) -> Path:
    path = Path(key)
    return (path if path.is_absolute() else ROOT_DIR / path).resolve()


def pairs_file_used(manifest: RunManifest, cut_path: Path, cut_sha: str, *, same_file: bool) -> bool:
    """Did the run judge ``cut_path``? ``same_file``: that very file (its path
    among the manifest's inputs, with today's hash); otherwise any file with
    the same sha256."""
    if not same_file:
        return cut_sha in manifest.inputs.values()
    target = cut_path.resolve()
    return any(_resolve_input(key) == target and value == cut_sha for key, value in manifest.inputs.items())


def finished_problem(run_dir: Path) -> str | None:
    """None when ``run_dir`` holds a finished run (manifest present, the
    judgments file's hash as the manifest recorded it); else why not."""
    manifest_path = run_dir / "manifest.json"
    judgments_path = run_dir / "judgments.jsonl"
    if not manifest_path.exists():
        return "没有 manifest.json（运行没跑完？）"
    if not judgments_path.exists():
        return "没有 judgments.jsonl"
    try:
        manifest = RunManifest.model_validate_json(manifest_path.read_text(encoding="utf-8"))
    except ValueError:
        return "manifest.json 读不了"
    recorded = [value for key, value in manifest.outputs.items() if Path(key).name == "judgments.jsonl"]
    if len(recorded) != 1 or recorded[0] != sha256_file(judgments_path):
        return "judgments.jsonl 的哈希和运行清单里记的不一致"
    return None


def first_pass_problems(
    system: str, config: dict[str, object], *, first_pass_thinking: str, request_format: str
) -> list[str]:
    """B / B+ (E3a): the run's thinking setting and prompt version must be the
    ones this batch asks for, so a resumed or reused run is never mixed in
    under another setting. A run made before E3a records no ``thinking``:
    it ran with the default."""
    problems = []
    wanted = THINKING_IN_MANIFEST[first_pass_thinking]
    recorded = config.get("thinking") or THINKING_IN_MANIFEST[DEFAULT_THINKING]
    if recorded != wanted:
        problems.append(
            f"运行清单的 thinking={recorded!r}，这一批要的是 {wanted!r}（--first-pass-thinking {first_pass_thinking}）"
        )
    prompt = REQUEST_FORMAT_PROMPTS[request_format][system]
    if config.get("prompt_version") != prompt:
        problems.append(
            f"运行清单的 prompt_version={config.get('prompt_version')!r}，这一批要的是 {prompt!r}"
            f"（--request-format {request_format}）"
        )
    return problems


def check_run(
    system: str,
    run_dir: Path,
    *,
    pair_ids: set[str],
    cut_path: Path,
    cut_sha: str,
    same_file: bool,
    dataset_version: str,
    guide_sha: str | None,
    bplus_run_id: str | None,
    require_official: bool,
    exit_code: int | None = None,
    first_pass_thinking: str = DEFAULT_THINKING,
    request_format: str = DEFAULT_REQUEST_FORMAT,
) -> dict[str, object]:
    """Step 4's checks on one run. ``ok`` is False when ``problems`` is not
    empty; the other keys are the counts the summary keeps."""
    problems: list[str] = []
    if exit_code not in (None, 0):
        void = system in VERIFY_SYSTEMS and exit_code == 2
        problems.append(
            f"退出码 {exit_code}" + ("（run_verify.py 的作废退出码：模型服务不可用的超过 5%）" if void else "")
        )
    problem = finished_problem(run_dir)
    if problem is not None:
        return {"ok": False, "problems": [*problems, problem]}

    manifest = RunManifest.model_validate_json((run_dir / "manifest.json").read_text(encoding="utf-8"))
    config = manifest.config
    if config.get("system") != system:
        problems.append(f"运行清单的 system={config.get('system')!r}，不是 {system}")
    if config.get("dataset_version") != dataset_version:
        problems.append(f"运行清单的 dataset_version={config.get('dataset_version')!r}，不是 {dataset_version}")
    if config.get("limit") is not None:
        problems.append(f"运行清单的 limit={config.get('limit')!r}，不是全量")
    if not pairs_file_used(manifest, cut_path, cut_sha, same_file=same_file):
        problems.append(
            "判的不是这一批的 pairs.jsonl" if same_file else "判的 pairs 文件和这一批的 pairs.jsonl sha256 不同"
        )
    if system in GUIDE_SYSTEMS and guide_sha not in manifest.inputs.values():
        problems.append("用的规范和 --guide 不是同一份（sha256 不在运行清单的 inputs 里）")
    if system in FIRST_PASS_SYSTEMS:
        problems.extend(first_pass_problems(
            system, config, first_pass_thinking=first_pass_thinking, request_format=request_format
        ))
    if system in VERIFY_SYSTEMS:
        if config.get("invalid_reason"):
            problems.append("运行清单记着这次运行作废（模型服务不可用的超过 5%）")
        if config.get("upstream_run_id") != bplus_run_id:
            problems.append(
                f"出发的 B+ 运行是 {config.get('upstream_run_id')!r}，不是这一批的 {bplus_run_id!r}"
            )
    if require_official and not manifest.official:
        problems.append("运行清单不是 official=true（工作区有未提交改动时跑的）")

    latest = _latest_judgment_by_pair(list(read_jsonl(run_dir / "judgments.jsonl", PairJudgment)))  # type: ignore[arg-type]
    failed = sum(1 for pid in pair_ids if pid in latest and latest[pid].status == "failed")
    missing = len(pair_ids - latest.keys())
    extra = len(latest.keys() - pair_ids)
    share = (failed + missing) / len(pair_ids) if pair_ids else 1.0
    if extra:
        problems.append(f"有 {extra} 个判断的 pair_id 不在 pairs.jsonl 里")
    if share > MAX_FAILED_OR_MISSING_SHARE:
        problems.append(
            f"失败加缺的判断 {failed + missing}/{len(pair_ids)} 超过 {MAX_FAILED_OR_MISSING_SHARE:.0%}"
        )

    own_chat = [
        row
        for row in Ledger(run_dir / "ledger.jsonl").records()
        if row.kind == "chat" and not any(flag.startswith(FROM_RUN_FLAG) for flag in row.flags)
    ]
    return {
        "ok": not problems,
        "problems": problems,
        "manifest": manifest,
        "judgment_count": len(latest),
        "failed_judgments": failed,
        "missing_judgments": missing,
        "extra_judgments": extra,
        "failed_or_missing_share": round(share, 4),
        "chat_failed": sum(1 for row in own_chat if row.status == "failed"),
        "chat_total": len(own_chat),
    }


def same_day(manifests: dict[str, RunManifest]) -> dict[str, object]:
    """UTC start day of every model run in ``manifests``; flags two or more days."""
    days = {
        system: manifest.started_at.astimezone(timezone.utc).date().isoformat()
        for system, manifest in manifests.items()
        if system in MODEL_SYSTEMS
    }
    return {"start_days_utc": days, "same_utc_day": len(set(days.values())) <= 1}


# ---------------------------------------------------------------------------
# Summary pieces
# ---------------------------------------------------------------------------


def _read_json(path: Path) -> dict[str, object]:
    return json.loads(path.read_text(encoding="utf-8"))


def hard_result(summary: dict[str, object], keys: Sequence[str]) -> dict[str, object]:
    """One system's numbers from ``score_hard.py``'s summary.json."""
    return {
        "by_split": {key: summary["by_split"][key] for key in keys},  # type: ignore[index]
        "by_category": summary["by_category"],
    }


def real_result(
    summary: dict[str, object], report: dict[str, object], keys: Sequence[str], unlabeled: dict[str, int]
) -> dict[str, object]:
    """One system's numbers from ``score.py``'s summary.json / report.json
    (same per-section definitions as the hard sets, see hard_scoring.py)."""
    by_split = {}
    for key in keys:
        block = report["metrics"]["by_split"][key]  # type: ignore[index]
        by_split[key] = {
            "labeled_new_section_count": summary["n_sections_labeled"][key],  # type: ignore[index]
            "harmful": summary["harmful_error_by_new_section"][key],  # type: ignore[index]
            "miss": summary["l3_section_miss"][key],  # type: ignore[index]
            "unlabeled_l3_proposals": unlabeled[key],
            "failed_judgment_count": block["failed_judgment_count"],
            "missing_judgment_count": block["missing_judgment_count"],
            "harmful_by_pair": summary["harmful_error_by_pair"][key],  # type: ignore[index]
            "merge_miss": _kn(summary["merge_miss"][key]),  # type: ignore[index]
            "supersede_miss": _kn(summary["supersede_miss"][key]),  # type: ignore[index]
            "link_miss": _kn(summary["link_miss"][key]),  # type: ignore[index]
        }
    return {"by_split": by_split, "by_category": None}


def unlabeled_proposals(
    pairs: Sequence[CandidatePair], labels: Sequence[LabelRecord], judgments: Sequence[PairJudgment],
    keys: Sequence[str],
) -> dict[str, int]:
    """Merge / supersede predicted on pairs without a primary label, per split
    (``score.py`` does not report it; same rule as the hard sets)."""
    gold = gold_labels(labels, "primary")
    by_pair = _latest_judgment_by_pair(list(judgments))
    counts = {}
    for key in keys:
        subset = [pair for pair in pairs if key == "all" or pair.split == key]
        counts[key] = sum(outcome.unlabeled_l3_proposals for outcome in section_outcomes(subset, gold, by_pair).values())
    return counts


def cost_result(summary: dict[str, object]) -> dict[str, object]:
    return {
        "judged_new_section_count": summary["judged_new_section_count"],
        "token_mean_per_section": summary["token_mean_per_section"],
        "cost_mean_per_section": summary["cost_mean_per_section"],
        "price_version": summary["price_version"],
        "failed_calls": summary["failed_calls"],
    }


def verify_result(manifest: RunManifest) -> dict[str, object]:
    """C / C0: how many pairs and new sections went to checking, and what came back."""
    counts = manifest.config.get("counts") or {}
    return {
        "escalated_pairs": {"k": counts.get("escalated_pairs"), "n": counts.get("total_pairs")},
        "escalated_new_sections": {"k": counts.get("escalated_new_sections"), "n": counts.get("total_new_sections")},
        "changed": counts.get("changed"),
        "incomplete": counts.get("incomplete"),
        "counts": {key: value for key, value in counts.items() if isinstance(value, int)},
    }


def compare_result(payload: dict[str, object], a: str, b: str) -> dict[str, object]:
    result = payload["result"]
    return {
        "a": a,
        "b": b,
        "run_a": payload["run_a"]["run_id"],  # type: ignore[index]
        "run_b": payload["run_b"]["run_id"],  # type: ignore[index]
        "compare_run_id": payload["compare_run_id"],
        "compare_git_commit": payload["compare_git_commit"],
        "compare_official": payload["compare_official"],
        **{
            key: result[key]  # type: ignore[index]
            for key in (
                "new_section_count", "labeled_new_section_count", "should_propose_new_section_count",
                "coverage", "harmful", "miss", "unlabeled_l3_proposals", "bootstrap",
            )
        },
    }


def link_rules_result(report: dict[str, object], keys: Sequence[str], bplus_run_id: str) -> dict[str, object]:
    """【L_spec】 (link suggestions per new section) and 【Lp_spec】 (share of
    them whose gold is link) after all four rules, on B+'s judgments."""
    stage = next(item for item in report["stages"] if item["name"] == LINK_RULES_STAGE)  # type: ignore[union-attr]
    by_split = {}
    for key in keys:
        figures = stage["splits"][key]
        by_split[key] = {
            "L_spec": {
                "suggestions": figures["suggestions"],
                "new_sections": report["samples"][key]["new_sections"],  # type: ignore[index]
                "per_new_section": figures["per_new_section"],
            },
            "Lp_spec": figures["gold_link_share"],
        }
    return {
        "judgments_run_id": bplus_run_id,
        "code_version": report["code_version"],
        "worktree_dirty": report["worktree_dirty"],
        "min_confidence": report["min_confidence"],
        "inputs_sha256_prefix": report["inputs_sha256"],
        "stage": LINK_RULES_STAGE,
        "by_split": by_split,
    }


def run_record(system: str, check: dict[str, object], source: str) -> dict[str, object]:
    manifest: RunManifest = check["manifest"]  # type: ignore[assignment]
    recorded = [value for key, value in manifest.outputs.items() if Path(key).name == "judgments.jsonl"]
    return {
        "run_id": manifest.run_id,
        "source": source,
        "git_commit": manifest.git_commit,
        "official": manifest.official,
        "started_at": _iso(manifest.started_at),
        "finished_at": _iso(manifest.finished_at),
        "model": manifest.config.get("model"),
        "prompt_version": manifest.config.get("prompt_version"),
        "judgments_sha256": recorded[0] if recorded else None,
        "check": {
            key: check[key]
            for key in (
                "judgment_count", "failed_judgments", "missing_judgments", "extra_judgments",
                "failed_or_missing_share", "chat_failed", "chat_total",
            )
        },
    }


# ---------------------------------------------------------------------------
# The batch
# ---------------------------------------------------------------------------


class Ladder:
    def __init__(self, args: argparse.Namespace, launch: Launch, sleep: Callable[[float], None]) -> None:
        self.args = args
        self.launch = launch
        self.sleep = sleep
        self.out: Path = args.out.resolve()
        self.cut_path = self.out / "pairs.jsonl"
        self.calls_made = 0

    # -- subprocess plumbing -------------------------------------------------

    def _log(self, label: str) -> Path:
        return self.out / "logs" / f"{label}-{_utc_stamp()}.log"

    def _fail(self, label: str, code: int, *paths: Path | None) -> LadderError:
        print(f"STOP: {label} 退出码 {code}，最后几行输出：", file=sys.stderr)
        for path in paths:
            if path is not None:
                print(f"--- {path.relative_to(self.out)}", file=sys.stderr)
                print(_tail(path), file=sys.stderr)
        return LadderError(f"{label} 失败（退出码 {code}）")

    def _script(self, name: str, *args: str) -> list[str]:
        return [sys.executable, str(EVAL_DIR / name), *args]

    def _paced(self, label: str, cmd: list[str], stdout_path: Path, stderr_path: Path | None = None) -> None:
        """One scoring / comparison call, 1 s after the previous one."""
        if self.calls_made:
            self.sleep(SCORE_PAUSE_S)
        self.calls_made += 1
        code = self.launch(cmd, stdout_path, stderr_path)()
        if code != 0:
            raise self._fail(label, code, stderr_path or stdout_path)

    # -- step 3 ----------------------------------------------------------------

    def run_command(self, system: str, bplus_dir: Path | None) -> list[str]:
        args = self.args
        pairs, out = str(self.cut_path), str(self.out / system)
        if system in VERIFY_SYSTEMS:
            assert bplus_dir is not None
            cmd = self._script(
                "run_verify.py", "--system", system, "--pairs", pairs, "--from-run", str(bplus_dir),
                "--guide", str(args.guide.resolve()),
            )
            if args.repo is not None:
                cmd += ["--repo", str(args.repo.resolve())]
            if args.config is not None:
                cmd += ["--config", str(args.config.resolve())]
            return cmd + ["--out", out]
        cmd = self._script("run_judges.py", "--system", system, "--pairs", pairs)
        if system == "Bplus":
            cmd += ["--guide", str(args.guide.resolve())]
        if system in FIRST_PASS_SYSTEMS:
            # E3a: only non-default choices are passed, so the default command is as before.
            if args.request_format != DEFAULT_REQUEST_FORMAT:
                cmd += ["--prompt-version", REQUEST_FORMAT_PROMPTS[args.request_format][system]]
            if args.first_pass_thinking != DEFAULT_THINKING:
                cmd += ["--thinking", args.first_pass_thinking]
        return cmd + ["--out", out]


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="m3_ladder.py", description="T24a: run, check, score and compare one split.")
    parser.add_argument("--pairs", type=Path, required=True, help="the dataset's pairs.jsonl")
    parser.add_argument(
        "--labels", type=Path, default=None,
        help="gold labels (primary for replay-v2, program otherwise); left out: judge only, no scoring",
    )
    parser.add_argument("--guide", type=Path, default=None, help="guide.json (needed by B+, C, C0)")
    parser.add_argument("--repo", type=Path, default=None, help="the vault's git repository (needed by C)")
    parser.add_argument(
        "--config", type=Path, default=None,
        help="replay config whose exclude_dirs C's tools hide (needed by C on replay-v2 and revision-v1)",
    )
    parser.add_argument("--split", required=True, choices=SPLITS)
    parser.add_argument("--out", type=Path, required=True, help="batch directory")
    parser.add_argument("--systems", default=",".join(SYSTEMS), help=f"default {','.join(SYSTEMS)}")
    parser.add_argument("--reuse-runs", type=Path, default=None, help="directory with finished runs in <system>/")
    parser.add_argument("--trial", action="store_true", help="allow a dirty working tree (the summary is then not official)")
    parser.add_argument(
        "--first-pass-thinking", choices=THINKING_CHOICES, default=DEFAULT_THINKING,
        help="B and B+ only: 'off' judges with thinking disabled (C and C0 keep theirs); default 'default'",
    )
    parser.add_argument(
        "--request-format", choices=sorted(REQUEST_FORMAT_PROMPTS), default=DEFAULT_REQUEST_FORMAT,
        help="B and B+ only: 'v3' judges with b_v3 / bplus_v2 (recall reason names only the channels); "
        "default 'v2' (b_v2 / bplus_v1). C follows the B+ run's format by itself",
    )
    return parser


def main(
    argv: list[str] | None = None,
    *,
    launch: Launch = launch_process,
    is_dirty: Callable[[], bool] = worktree_dirty,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    args = _build_arg_parser().parse_args(argv)
    try:
        return _run(args, argv, launch=launch, is_dirty=is_dirty, sleep=sleep)
    except LadderError as exc:
        print(f"STOP: {exc}", file=sys.stderr)
        return 1


def _precheck(args: argparse.Namespace, systems: list[str], dirty: bool) -> dict[str, object]:
    """Step 1 and the in-memory half of step 2; writes nothing."""
    for label, path in (("--pairs", args.pairs), ("--labels", args.labels)):
        if path is not None and not path.is_file():
            raise LadderError(f"{label} 指定的文件不存在")
    if any(system in GUIDE_SYSTEMS for system in systems) and args.guide is None:
        raise LadderError("B+、C、C0 要 --guide <guide.json>")
    if "C" in systems and args.repo is None:
        raise LadderError("C 要 --repo <库的 git 仓库>")
    if any(system in VERIFY_SYSTEMS for system in systems) and "Bplus" not in systems:
        raise LadderError("C、C0 从这一批的 B+ 出发，--systems 里要有 Bplus")
    if (args.first_pass_thinking, args.request_format) != (DEFAULT_THINKING, DEFAULT_REQUEST_FORMAT) and not any(
        system in FIRST_PASS_SYSTEMS for system in systems
    ):
        raise LadderError("--first-pass-thinking / --request-format 只管 B、B+，--systems 里没有它们")
    if args.repo is not None and not args.repo.is_dir():
        raise LadderError("--repo 指定的目录不存在")
    if args.config is not None and not args.config.is_file():
        raise LadderError("--config 指定的文件不存在")
    guide_sha = None
    if args.guide is not None:
        try:
            load_guide(args.guide)
        except ValueError as exc:
            raise LadderError(f"规范文件没过校验：{exc}") from exc
        guide_sha = sha256_file(args.guide)

    if not args.trial:
        if dirty:
            raise LadderError("工作区有未提交的改动：正式运行要干净的工作区（试跑请加 --trial）")
        if out_dir_is_ignored(args.out) is False:
            raise LadderError("--out 在仓库里但没被 .gitignore 忽略，运行会把工作区弄脏")

    source_bytes = args.pairs.read_bytes()
    try:
        all_pairs = [pair for pair in read_jsonl(args.pairs, CandidatePair) if isinstance(pair, CandidatePair)]
    except ValueError as exc:
        raise LadderError(f"--pairs 读不了：{type(exc).__name__}") from exc
    versions = {pair.dataset_version for pair in all_pairs}
    if len(versions) != 1 or next(iter(versions)) not in DATASETS:
        raise LadderError(f"pairs 必须是 {list(DATASETS)} 之一的一套数据，收到 {sorted(versions)}")
    dataset_version = next(iter(versions))
    if dataset_version in UNLABELED_DATASETS and args.labels is not None:
        raise LadderError(f"{dataset_version} 没有标注、不评分，不要给 --labels")
    if "C" in systems and dataset_version in REAL_VAULT_DATASETS and args.config is None:
        raise LadderError("真实库的数据集跑 C 要 --config <回放配置>：查证工具按它的 exclude_dirs 把结构目录当作不存在")
    if any(pair.new_section is None or pair.candidate_section is None for pair in all_pairs):
        raise LadderError("pairs 里有对缺章节字段（不是章节对数据集）")
    cut = cut_split(source_bytes, args.split)
    pairs = [pair for pair in all_pairs if args.split == "all" or pair.split == args.split]
    if not pairs:
        raise LadderError(f"--split {args.split} 没有章节对")

    out: Path = args.out
    if out.exists():
        if not out.is_dir():
            raise LadderError("--out 已存在且不是目录")
        for entry in sorted(out.iterdir()):
            if entry.name in SYSTEMS:
                problem = finished_problem(entry)
                if problem is not None:
                    raise LadderError(f"--out 里的 {entry.name}/ 不是跑完的运行（{problem}），请先挪走")
            elif entry.name not in OWN_ENTRIES:
                raise LadderError(f"--out 里有不认识的 {entry.name}，只接受这一批跑完的运行")
        existing = out / "pairs.jsonl"
        if existing.exists() and existing.read_bytes() != cut:
            raise LadderError("--out 里的 pairs.jsonl 和这次切出来的不一样，不是同一批")
    if args.reuse_runs is not None and not args.reuse_runs.is_dir():
        raise LadderError("--reuse-runs 指定的目录不存在")
    labels = (
        [record for record in read_jsonl(args.labels, LabelRecord) if isinstance(record, LabelRecord)]
        if args.labels is not None
        else []
    )
    return {
        "dataset_version": dataset_version,
        "source_sha": sha256_file(args.pairs),
        "n_source_pairs": len(all_pairs),
        "cut": cut,
        "pairs": pairs,
        "labels": labels,
        "guide_sha": guide_sha,
    }


def _run(
    args: argparse.Namespace,
    argv: list[str] | None,
    *,
    launch: Launch,
    is_dirty: Callable[[], bool],
    sleep: Callable[[float], None],
) -> int:
    systems = parse_systems(args.systems)
    started_at = datetime.now(timezone.utc)
    ladder_run_id = new_run_id("m3-ladder")
    ladder_commit = git_state(ROOT_DIR)[0]
    ladder_dirty = is_dirty()
    facts = _precheck(args, systems, ladder_dirty)
    ladder = Ladder(args, launch, sleep)
    out = ladder.out
    dataset_version: str = facts["dataset_version"]  # type: ignore[assignment]
    cut: bytes = facts["cut"]  # type: ignore[assignment]
    cut_sha = hashlib.sha256(cut).hexdigest()
    pairs: list[CandidatePair] = facts["pairs"]  # type: ignore[assignment]
    pair_ids = {pair.pair_id for pair in pairs}
    keys = split_keys(args.split)
    if args.trial:
        print("试跑（--trial）：不要求工作区干净，汇总标成非正式")

    check_kwargs = dict(
        pair_ids=pair_ids, cut_path=ladder.cut_path, cut_sha=cut_sha, dataset_version=dataset_version,
        guide_sha=facts["guide_sha"], require_official=not args.trial,
        first_pass_thinking=args.first_pass_thinking, request_format=args.request_format,
    )

    # -- step 6: which runs already exist -------------------------------------
    run_dirs: dict[str, Path] = {}
    sources: dict[str, str] = {}
    for system in systems:
        if (out / system).exists():
            run_dirs[system], sources[system] = out / system, "resumed"
        elif args.reuse_runs is not None and (args.reuse_runs / system).is_dir():
            run_dirs[system], sources[system] = (args.reuse_runs / system).resolve(), "reused"
        else:
            run_dirs[system], sources[system] = out / system, "ran"
    if sources.get("Bplus") == "ran" and any(sources.get(s) in ("resumed", "reused") for s in VERIFY_SYSTEMS):
        raise LadderError("B+ 要重跑，已有的 C、C0 不是从它出发的；请把旧的 C、C0 挪走")

    checks: dict[str, dict[str, object]] = {}
    bplus_run_id: str | None = None
    existing = [system for system in systems if sources[system] != "ran"]
    # B+ first: C and C0 are checked against its run id.
    for system in sorted(existing, key=lambda s: s != "Bplus"):
        checks[system] = check_run(
            system, run_dirs[system], same_file=sources[system] == "resumed", bplus_run_id=bplus_run_id,
            **check_kwargs,  # type: ignore[arg-type]
        )
        if system == "Bplus" and checks[system]["ok"]:
            bplus_run_id = checks[system]["manifest"].run_id  # type: ignore[union-attr]
    for system in existing:
        _report_check(system, sources[system], checks[system])
    bad = [system for system in existing if not checks[system]["ok"]]
    if bad:
        raise LadderError(f"{'、'.join(map(display_system, bad))} 已有的运行没过检查，整批没有开始")

    # -- step 2: write the split ------------------------------------------------
    out.mkdir(parents=True, exist_ok=True)
    if not ladder.cut_path.exists():
        ladder.cut_path.write_bytes(cut)

    # -- steps 3 and 4: run and check -------------------------------------------
    for phase in PHASES:
        todo = [system for system in phase if system in systems and sources[system] == "ran"]
        if not todo:
            continue
        waits = []
        for system in todo:
            log = ladder._log(f"run-{system}")
            cmd = ladder.run_command(system, run_dirs.get("Bplus"))
            print(f"== {display_system(system)}: 运行 {Path(cmd[1]).name}（输出在 {log.relative_to(out)}）", flush=True)
            waits.append((system, log, ladder.launch(cmd, log, None)))
        failed = []
        for system, log, wait in waits:
            code = wait()
            check = check_run(
                system, run_dirs[system], same_file=True, bplus_run_id=bplus_run_id, exit_code=code,
                **check_kwargs,  # type: ignore[arg-type]
            )
            _report_check(system, "ran", check)
            if code != 0:
                ladder._fail(f"{display_system(system)} 的运行", code, log)
            if not check["ok"]:
                failed.append(system)
            else:
                checks[system] = check
                if system == "Bplus":
                    bplus_run_id = check["manifest"].run_id  # type: ignore[union-attr]
        if failed:
            raise LadderError(f"{'、'.join(map(display_system, failed))} 没过检查，整批停下（已有的产物留着）")

    # -- step 5: score and compare (M4a: skipped without --labels) ----------------
    labeled = args.labels is not None
    scores = out / "scores"
    for system in systems if labeled else []:
        dest = scores / system
        common = ["--pairs", str(ladder.cut_path), "--labels", str(args.labels.resolve()),
                  "--run", str(run_dirs[system]), "--out", str(dest)]
        if dataset_version == REAL_DATASET_VERSION:
            cmd = ladder._script("score.py", *common, "--summary-out", str(dest / "summary.json"))
        else:
            cmd = ladder._script("score_hard.py", *common)
            if dataset_version == "revision-v1":
                cmd += ["--cluster", CLUSTER_CANDIDATE_NOTE]
        print(f"== 评分 {display_system(system)}", flush=True)
        ladder._paced(f"{display_system(system)} 的评分", cmd, ladder._log(f"score-{system}"))
    link_report = None
    if labeled and dataset_version == REAL_DATASET_VERSION and "Bplus" in systems:
        print("== 互链规则报表（B+ 的判断）", flush=True)
        link_path = scores / LINK_RULES_FILENAME
        ladder._paced(
            "link_rules_report.py",
            ladder._script(
                "link_rules_report.py", "--pairs", str(ladder.cut_path), "--labels", str(args.labels.resolve()),
                "--judgments", str(run_dirs["Bplus"] / "judgments.jsonl"), "--json",
            ),
            link_path,
            ladder._log("link-rules-Bplus"),
        )
        link_report = _read_json(link_path)
    compares: dict[str, dict[str, object]] = {}
    for a, b in COMPARISONS if labeled else ():
        if a not in systems or b not in systems:
            continue
        name = f"{a}-vs-{b}"
        print(f"== 配对比较 {display_system(a)} 对 {display_system(b)}", flush=True)
        ladder._paced(
            f"{name} 的比较",
            ladder._script(
                "compare_runs.py", "--pairs", str(ladder.cut_path), "--labels", str(args.labels.resolve()),
                "--run-a", str(run_dirs[a]), "--run-b", str(run_dirs[b]), "--out", str(out / "compare" / name),
            ),
            ladder._log(f"compare-{name}"),
        )
        compares[name] = compare_result(_read_json(out / "compare" / name / "compare.json"), a, b)

    # -- step 8: the summary ----------------------------------------------------------
    results: dict[str, dict[str, object]] = {}
    for system in systems if labeled else []:
        summary = _read_json(scores / system / "summary.json")
        if dataset_version == REAL_DATASET_VERSION:
            judgments = list(read_jsonl(run_dirs[system] / "judgments.jsonl", PairJudgment))
            unlabeled = unlabeled_proposals(pairs, facts["labels"], judgments, keys)  # type: ignore[arg-type]
            numbers = real_result(summary, _read_json(scores / system / "report.json"), keys, unlabeled)
        else:
            numbers = hard_result(summary, keys)
        results[system] = {
            "scoring_run_id": summary["scoring_run_id"],
            "scoring_git_commit": summary["scoring_git_commit"],
            "scoring_official": summary["scoring_official"],
            **numbers,
            **cost_result(summary),
        }
    manifests = {system: check["manifest"] for system, check in checks.items()}
    day = same_day(manifests)  # type: ignore[arg-type]
    runs = {system: run_record(system, checks[system], sources[system]) for system in systems}
    official = (
        not args.trial
        and not ladder_dirty
        and all(run["official"] for run in runs.values())
        and all(result["scoring_official"] for result in results.values())
        and all(item["compare_official"] for item in compares.values())
    )
    summary_payload = {
        "kind": SUMMARY_KIND,
        "ladder_run_id": ladder_run_id,
        "dataset_version": dataset_version,
        "split": args.split,
        "split_keys": keys,
        "first_pass_thinking": args.first_pass_thinking,
        "request_format": args.request_format,
        "trial": args.trial,
        "official": official,
        "git_commit": ladder_commit,
        "git_dirty": ladder_dirty,
        "started_at": _iso(started_at),
        "finished_at": _iso(datetime.now(timezone.utc)),
        "argv": ["m3_ladder.py", *(argv if argv is not None else sys.argv[1:])],
        "inputs": {
            "pairs_source_sha256": facts["source_sha"],
            "pairs_sha256": cut_sha,
            "labels_sha256": sha256_file(args.labels) if labeled else None,
            "guide_sha256": facts["guide_sha"],
            "n_pairs_source": facts["n_source_pairs"],
            "n_pairs": len(pairs),
            "new_section_count": len({(p.new_note.note_key, p.new_section.section_id) for p in pairs}),  # type: ignore[union-attr]
        },
        "systems": systems,
        "runs": runs,
        "same_day": day,
        "results": results,
        "verify": {system: verify_result(manifests[system]) for system in systems if system in VERIFY_SYSTEMS},  # type: ignore[arg-type]
        "comparisons": compares,
        "link_rules": (
            link_rules_result(link_report, keys, runs["Bplus"]["run_id"]) if link_report is not None else None  # type: ignore[arg-type]
        ),
    }
    summary_path = out / SUMMARY_FILENAME
    summary_path.write_text(json.dumps(summary_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    _print_table(summary_payload)
    if not day["same_utc_day"]:
        days = "，".join(f"{display_system(s)} {d}" for s, d in day["start_days_utc"].items())  # type: ignore[union-attr]
        print(f"提醒：B、B+、C、C0 的开始时间跨了两个 UTC 自然日（{days}）；只用同一天的运行互相比（Q-003）")
    print(f"-> {summary_path}")
    return 0


def _report_check(system: str, source: str, check: dict[str, object]) -> None:
    name = display_system(system)
    verb = {"ran": "跑完", "resumed": "接着用 --out 里的", "reused": "沿用 --reuse-runs 的"}[source]
    if "manifest" in check:
        print(
            f"{name}: {verb}运行 {check['manifest'].run_id}；判断 {check['judgment_count']}，"  # type: ignore[union-attr]
            f"失败 {check['failed_judgments']}，缺 {check['missing_judgments']}"
            f"（{check['failed_or_missing_share']:.2%}）；失败的对话调用 {check['chat_failed']}/{check['chat_total']}",
            flush=True,
        )
    for problem in check["problems"]:  # type: ignore[union-attr]
        print(f"  {name}: {problem}", file=sys.stderr)


def _fmt_kn(ratio: dict[str, object] | None) -> str:
    if ratio is None:
        return "-"
    return f"{ratio['k']}/{ratio['n']}"


def _fmt_upper(value: object) -> str:
    return "-" if value is None else f"{value * 100:.2f}%"  # type: ignore[operator]


def _print_table(summary: dict[str, object]) -> None:
    key = summary["split_keys"][0]  # type: ignore[index]
    inputs = summary["inputs"]
    variant = []
    if summary.get("first_pass_thinking", DEFAULT_THINKING) != DEFAULT_THINKING:
        variant.append("初判不带推理")
    if summary.get("request_format", DEFAULT_REQUEST_FORMAT) != DEFAULT_REQUEST_FORMAT:
        variant.append(f"请求格式 {summary['request_format']}")
    print(
        f"== 汇总：{summary['dataset_version']}，段 {summary['split']}，章节对 {inputs['n_pairs']}"  # type: ignore[index]
        f"（原文件 {inputs['n_pairs_source']}），新章节 {inputs['new_section_count']}，"  # type: ignore[index]
        f"{'正式' if summary['official'] else '非正式'}"
        + (f"，{'，'.join(variant)}" if variant else "")
    )
    if not summary["results"]:  # M4a: no --labels, judged only
        print("没有标注：只判断，不评分")
        print("| 方案 | 运行编号 | 正式 | 判断数 | 失败 | 缺 | 失败调用 |")
        print("| --- | --- | --- | --- | --- | --- | --- |")
        for system in summary["systems"]:  # type: ignore[union-attr]
            run = summary["runs"][system]  # type: ignore[index]
            check = run["check"]
            print(
                f"| {display_system(system)} | {run['run_id']} | {'是' if run['official'] else '否'} "
                f"| {check['judgment_count']} | {check['failed_judgments']} | {check['missing_judgments']} "
                f"| {check['chat_failed']}/{check['chat_total']} |"
            )
    else:
        print("| 方案 | 运行编号 | 正式 | 误改 k/n | 上限 | 漏判 k/n | 没标注的提了 | token/新章节 | 失败调用 |")
        print("| --- | --- | --- | --- | --- | --- | --- | --- | --- |")
        for system in summary["systems"]:  # type: ignore[union-attr]
            run = summary["runs"][system]  # type: ignore[index]
            result = summary["results"][system]  # type: ignore[index]
            block = result["by_split"][key]
            calls = result["failed_calls"]
            print(
                f"| {display_system(system)} | {run['run_id']} | {'是' if run['official'] else '否'} "
                f"| {_fmt_kn(block['harmful'])} | {_fmt_upper(block['harmful']['upper95'])} | {_fmt_kn(block['miss'])} "
                f"| {block['unlabeled_l3_proposals']} | {result['token_mean_per_section']} "
                f"| {calls['chat_failed']}/{calls['chat_total']} |"
            )
    for name, item in summary["comparisons"].items():  # type: ignore[union-attr]
        parts = []
        for metric, label in (("harmful", "误改"), ("miss", "漏判")):
            table = item[metric]
            cells = table["table"]
            parts.append(
                f"{label} {_fmt_kn(table['a'])} 对 {_fmt_kn(table['b'])}"
                f"（只有 A 错 {cells['only_a_wrong']}、只有 B 错 {cells['only_b_wrong']}，p={table['mcnemar_p']:.4g}）"
            )
        print(f"{display_system(item['a'])} 对 {display_system(item['b'])}：" + "；".join(parts))
    for system, item in summary["verify"].items():  # type: ignore[union-attr]
        print(
            f"{display_system(system)}：送去的对 {_fmt_kn(item['escalated_pairs'])}，"
            f"新章节 {_fmt_kn(item['escalated_new_sections'])}，改判 {item['changed']}，没交结果 {item['incomplete']}"
        )
    link = summary["link_rules"]
    if link is not None:
        figures = link["by_split"][key]  # type: ignore[index]
        print(
            f"互链规则之后（B+）：每个新章节 {figures['L_spec']['per_new_section']} 条"
            f"（{figures['L_spec']['suggestions']}/{figures['L_spec']['new_sections']}），"
            f"金标是互链 {_fmt_kn(figures['Lp_spec'])}"
        )


if __name__ == "__main__":
    raise SystemExit(main())
