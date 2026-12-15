"""M4c: calibrate the small model's scores, choose its working point on the dev split, report test and held-out numbers.

    backend/.venv/bin/python eval/small_model/report.py \\
        --train-log <run>/train_log.json \\
        --labeled-predictions <run>/predictions-<NAME>.jsonl [--labeled-predictions ...] \\
        --heldout-predictions <run>/predictions-<NAME>.jsonl \\
        [--heldout-dir data/private/m4/heldout] [--run-dir data/private/latency/after] \\
        [--pairs data/private/replay/v2/pairs.jsonl] [--labels data/private/replay/v2/labels.primary.jsonl] \\
        [--dev-run data/private/e3/dev/final-v3/real-dev/C] [--test-run data/private/e3/test/real-test/C] \\
        [--prices eval/relations/prices.json] [--out data/private/m4/report/<UTC time>]

Inputs. ``--train-log`` is the Mac run's ``train_log.json``: ``label_names`` gives
the order of the three scores; every predictions file must be listed in its
``outputs`` with the same sha256. ``--labeled-predictions`` (one file or
several) must hold exactly the pairs of ``--pairs``; ``--heldout-predictions``
exactly those of ``<heldout-dir>/pairs.jsonl`` (``heldout_pairs.py``). Each line
is ``{"pair_id": ..., "logits": [three numbers]}``; a missing, extra or
repeated pair, or anything but three finite numbers, stops the script. The
strong model is the production setup (first pass without reasoning, plus
checking): ``--dev-run`` / ``--test-run`` are its official ``C`` runs on the two
splits (``judgments.jsonl``, ``ledger.jsonl``, ``manifest.json``; the manifests
must be official, record the files' sha256 and agree on model and prompts).

Classes: the author's none and link are themselves; merge and supersede both
count as the third class, "hand over to the strong model". Gold labels are read
as ``app.relations.scoring`` reads them (latest ``primary`` label per pair).

Calibration: one temperature, fitted on the dev pairs' labels by minimising the
mean negative log-likelihood (golden-section search on log T in [0.05, 20];
the fit is never worse than T = 1). Calibration error: top-label confidence in
10 equal-width bins, ``sum(n_b / N * |accuracy_b - confidence_b|)``, for dev
and test, before (T = 1) and after.

Two ways to accept (calibrated probabilities ``p_none, p_link, p_handover``):

- ``none_only``: a pair is accepted when ``p_none >= t``; its conclusion is none.
- ``none_link``: with ``m = max(p_none, p_link)``, a pair is accepted when
  ``m >= t`` and ``m > p_handover``; its conclusion is link when
  ``p_link > p_none``, else none.

Whole calls only: a new section is skipped (no first-pass call) only when all of
its candidates are accepted; then the small model's conclusions stand for its
pairs, every other section keeps the strong model's conclusions for all of its
pairs. A section's score is the lowest score of its pairs (``-inf`` when a pair
can never be accepted), so it is skipped exactly when ``score >= t``.

Curve: one point per distinct section score on the split, from the highest
down: sections skipped, pairs in them, the small model's disagreements with the
labels there, how many of those pairs are labelled merge or supersede (the
missed ones), and the strong model's disagreements on the same pairs.
Disagreement is in the three classes.

Working point (design doc 6.3), dev only, for each way separately: a point of
the dev curve qualifies when the small model's disagreement rate on all the
pairs of the sections skipped there is not above the strong model's on the same
pairs; of the qualifying points, take the one that accepts the most (the lowest
qualifying threshold). If no point qualifies, there is no working point. The
counts of qualifying and failing points are reported with it. The test split
and the held-out set use that threshold as it is.

Test split (labels): sections skipped, pairs accepted, disagreements and missed
merges, the strong model's disagreements on the same part; the whole system's
wrong changes (误改) and misses (漏判) with and without routing, both from
``app.relations.scoring.score_run``; first-pass calls saved, checking calls
saved with them, tokens (input + output) and money (``--prices``) saved, as a
share of all strong-model tokens of the split. A skipped section saves its
first-pass call and the checking calls of its pairs (they only ran because of
it).

Held-out set (no labels): sections skipped; first-pass and checking tokens
saved, as a share of every strong-model token those notes used in that run
(first pass, checking and link selection); money; and the pairs in skipped
sections where the small model disagrees with the strong model's first pass.
Also, against all held-out pairs: how many the first pass called merge or
supersede, and how many ended as merge or supersede in that run (its final
relation, see ``final_relations``: read from the checking records under
``--run-dir``), each in total and inside the skipped sections, plus the
skipped pairs' final relations. A skipped section's final merges and
supersedes are the ones routing would have lost.

Writes ``report.json`` and ``report.md`` into ``--out`` (refused if it exists;
must be under ``data/private/``); both carry the code version, whether the
working tree was clean, every input file's sha256 and the run time. Every
ratio carries its numerator and denominator; a ratio with denominator 0 is
written as 0. Stdout: the same summary, counts only.

M4d: also ``routing.json`` next to them (``routing_params``), the only thing the
live routing reads: each way's temperature and threshold, the training run,
the base model and its revision, the order of the three scores, the text
template version, the token limit, the per-side character cut and this
report's code version. No note text; it is derived from the labels, so it stays
under ``data/private/`` and the author copies it into the model directory. The
accepting rule itself (temperature scaling, ``pair_decision``, a section's
score, the threshold test) lives in ``backend/app/relations/small_model.py``,
shared with the live analysis, and is imported back here under its old names.
"""
from __future__ import annotations

import argparse
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import sys
import time
from typing import Any

ROOT_DIR = Path(__file__).resolve().parents[2]
BACKEND_DIR = ROOT_DIR / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

# M4d: the accepting rule, shared with the live analysis (imported back under the old names).
from app.relations import small_model  # noqa: E402
from app.relations.small_model import (  # noqa: E402
    NEG_INF,
    ROUTING_FILENAME,
    ROUTING_FORMAT,
    RULES,
    section_scores,
    skipped_sections,
    softmax,
)

PRIVATE_DIR = ROOT_DIR / "data" / "private"
DEFAULT_PAIRS = PRIVATE_DIR / "replay" / "v2" / "pairs.jsonl"
DEFAULT_LABELS = PRIVATE_DIR / "replay" / "v2" / "labels.primary.jsonl"
DEFAULT_DEV_RUN = PRIVATE_DIR / "e3" / "dev" / "final-v3" / "real-dev" / "C"
DEFAULT_TEST_RUN = PRIVATE_DIR / "e3" / "test" / "real-test" / "C"
DEFAULT_HELDOUT_DIR = PRIVATE_DIR / "m4" / "heldout"
DEFAULT_RUN_DIR = PRIVATE_DIR / "latency" / "after"
DEFAULT_PRICES = ROOT_DIR / "eval" / "relations" / "prices.json"
DEFAULT_OUT_PARENT = PRIVATE_DIR / "m4" / "report"

LABEL_NAMES: tuple[str, ...] = ("none", "link", "handover")
CLASS_OF_RELATION = {"none": "none", "link": "link", "merge": "handover", "supersede": "handover"}
RULE_TITLES = {"none_only": "只接不动", "none_link": "不动和互链都接"}
N_BINS = 10
T_BOUNDS = (0.05, 20.0)
FIRST_PASS_SYSTEM = "Bplus"
CHECK_SYSTEM = "C"
HELDOUT_CALLS_FORMAT = "m4c-heldout-calls-v1"
FINAL_RELATIONS: tuple[str, ...] = ("merge", "supersede", "link", "none")
UNKNOWN = "unknown"
CHECKS_FILENAME = "trajectories.jsonl"  # app.writeback.analyze.TRAJECTORIES_FILENAME


class ReportError(ValueError):
    """An input problem; the message carries no note text, title or path."""


def ratio(k: int | float, n: int | float) -> dict[str, Any]:
    """``{"k", "n", "rate"}``; the rate is 0 when ``n`` is 0 (task card: never divide by zero)."""
    return {"k": k, "n": n, "rate": round(k / n, 4) if n else 0.0}


# ---------------------------------------------------------------------------
# Probabilities, temperature, calibration error
# ---------------------------------------------------------------------------


def mean_nll(logits: Sequence[Sequence[float]], labels: Sequence[int], temperature: float) -> float:
    """Mean negative log-likelihood of ``labels`` under ``softmax(logits / temperature)``."""
    if not logits:
        raise ReportError("拟合温度要至少一对")
    total = 0.0
    for row, label in zip(logits, labels):
        scaled = [value / temperature for value in row]
        top = max(scaled)
        log_sum = top + math.log(sum(math.exp(value - top) for value in scaled))
        total += log_sum - scaled[label]
    return total / len(logits)


def fit_temperature(
    logits: Sequence[Sequence[float]], labels: Sequence[int], *, bounds: tuple[float, float] = T_BOUNDS
) -> dict[str, Any]:
    """The temperature minimising ``mean_nll`` (golden-section search on log T; never worse than T = 1).

    The loss is convex in 1 / T, so it has one minimum along log T and the
    search finds it within the bounds. ``at_bound`` says the minimum lies on a
    bound (the loss keeps falling past it).
    """
    lo, hi = math.log(bounds[0]), math.log(bounds[1])
    golden = (math.sqrt(5) - 1) / 2
    a, b = lo, hi
    c, d = b - golden * (b - a), a + golden * (b - a)
    fc, fd = mean_nll(logits, labels, math.exp(c)), mean_nll(logits, labels, math.exp(d))
    while b - a > 1e-7:
        if fc <= fd:
            b, d, fd = d, c, fc
            c = b - golden * (b - a)
            fc = mean_nll(logits, labels, math.exp(c))
        else:
            a, c, fc = c, d, fd
            d = a + golden * (b - a)
            fd = mean_nll(logits, labels, math.exp(d))
    fitted = math.exp((a + b) / 2)
    nll_one, nll_fit = mean_nll(logits, labels, 1.0), mean_nll(logits, labels, fitted)
    if nll_fit > nll_one:
        fitted, nll_fit = 1.0, nll_one
    return {
        "temperature": round(fitted, 6),
        "nll_at_1": round(nll_one, 6),
        "nll_fitted": round(nll_fit, 6),
        "at_bound": abs(math.log(fitted) - lo) < 1e-4 or abs(math.log(fitted) - hi) < 1e-4,
        "n": len(logits),
    }


def argmax(values: Sequence[float]) -> int:
    best = 0
    for index, value in enumerate(values):
        if value > values[best]:
            best = index
    return best


def calibration_error(probs: Sequence[Sequence[float]], labels: Sequence[int], n_bins: int = N_BINS) -> dict[str, Any]:
    """Top-label expected calibration error over ``n_bins`` equal-width confidence bins.

    Bin ``i`` holds confidences in ``[i / n_bins, (i + 1) / n_bins)``; a
    confidence of 1 goes into the last bin.
    """
    bins: list[list[tuple[float, bool]]] = [[] for _ in range(n_bins)]
    for row, label in zip(probs, labels):
        predicted = argmax(row)
        confidence = row[predicted]
        index = min(int(confidence * n_bins), n_bins - 1)
        bins[index].append((confidence, predicted == label))
    total = sum(len(items) for items in bins)
    ece = 0.0
    out_bins = []
    for index, items in enumerate(bins):
        if not items:
            out_bins.append({"range": [index / n_bins, (index + 1) / n_bins], "n": 0})
            continue
        confidence = sum(c for c, _ in items) / len(items)
        accuracy = sum(1 for _, ok in items if ok) / len(items)
        ece += len(items) / total * abs(accuracy - confidence)
        out_bins.append({
            "range": [index / n_bins, (index + 1) / n_bins], "n": len(items),
            "mean_confidence": round(confidence, 4), "accuracy": round(accuracy, 4),
            "correct": sum(1 for _, ok in items if ok),
        })
    return {"ece": round(ece, 4), "n": total, "bins": out_bins}


# ---------------------------------------------------------------------------
# Accepting pairs, skipping sections, the curve and the working point
# ---------------------------------------------------------------------------


def pair_decision(probs: Sequence[float], rule: str) -> tuple[float, str]:
    """``(score, conclusion)``: the pair is accepted at threshold t when ``score >= t``
    (``small_model.pair_decision``; an unknown rule is a ``ReportError`` here)."""
    if rule not in RULES:
        raise ReportError(f"未知的接法：{rule}")
    return small_model.pair_decision(probs, rule)


def part_numbers(
    pair_ids: Iterable[str],
    small: Mapping[str, str],
    *,
    gold: Mapping[str, str] | None,
    strong: Mapping[str, str],
) -> dict[str, Any]:
    """Numbers on one part (the pairs of the skipped sections).

    ``small`` / ``strong`` / ``gold`` map a pair to a relation (``small`` none or
    link; ``strong`` and ``gold`` any of the four); disagreement is in the three
    classes. Without ``gold`` (held-out set) only the small model against the
    strong one is counted.
    """
    ids = list(pair_ids)
    n = len(ids)
    result: dict[str, Any] = {"pairs": n}
    if gold is not None:
        small_wrong = sum(1 for p in ids if CLASS_OF_RELATION[small[p]] != CLASS_OF_RELATION[gold[p]])
        strong_wrong = sum(1 for p in ids if CLASS_OF_RELATION[strong[p]] != CLASS_OF_RELATION[gold[p]])
        result["small_disagree"] = ratio(small_wrong, n)
        result["missed_merge"] = sum(1 for p in ids if gold[p] == "merge")
        result["missed_supersede"] = sum(1 for p in ids if gold[p] == "supersede")
        result["missed_l3"] = result["missed_merge"] + result["missed_supersede"]
        result["strong_disagree"] = ratio(strong_wrong, n)
        result["small_conclusions"] = dict(sorted(Counter(small[p] for p in ids).items()))
    else:
        result["small_vs_strong_disagree"] = ratio(
            sum(1 for p in ids if CLASS_OF_RELATION[small[p]] != CLASS_OF_RELATION[strong[p]]), n
        )
        result["strong_l3_in_part"] = sum(1 for p in ids if CLASS_OF_RELATION[strong[p]] == "handover")
        result["small_conclusions"] = dict(sorted(Counter(small[p] for p in ids).items()))
    return result


def curve(
    sections: Mapping[Any, Sequence[str]],
    scores: Mapping[Any, float],
    small: Mapping[str, str],
    *,
    gold: Mapping[str, str] | None,
    strong: Mapping[str, str],
) -> list[dict[str, Any]]:
    """One point per distinct finite section score, from the highest down."""
    thresholds = sorted({score for score in scores.values() if score != NEG_INF}, reverse=True)
    points = []
    for threshold in thresholds:
        skipped = skipped_sections(scores, threshold)
        pair_ids = [pair_id for key in skipped for pair_id in sections[key]]
        points.append({
            "threshold": threshold,
            "skipped_sections": ratio(len(skipped), len(sections)),
            **part_numbers(pair_ids, small, gold=gold, strong=strong),
        })
    return points


def not_worse(point: Mapping[str, Any]) -> bool:
    """The small model's disagreement rate is not above the strong model's on the same pairs."""
    small, strong = point["small_disagree"], point["strong_disagree"]
    return small["k"] * strong["n"] <= strong["k"] * small["n"]


WORKING_POINT_RULE = (
    "只在开发段上定：曲线上每个点（该阈值下跳过的全部新章节的全部对）判断“小模型与标注的不一致率不高于强模型在同一批对上的"
    "不一致率”；在满足的点里取接住最多的那个（阈值最低的那个满足的点）；一个都不满足时没有可用的工作点。"
)


def choose_working_point(points: Sequence[Mapping[str, Any]]) -> int | None:
    """Index of the working point on the dev curve, or None when no point qualifies (design doc 6.3).

    A point qualifies when ``not_worse``: the small model's disagreement rate on
    every pair of the sections skipped at that threshold is not above the
    strong model's on the same pairs. Of the qualifying points the one that
    accepts the most is taken; ``points`` run from the highest threshold down,
    so that is the last qualifying one.

    Why not "walk down from the strictest threshold and stop at the first
    failure": the condition is already cumulative (the pairs of one threshold
    include every pair of the stricter ones), so the qualifying point with the
    largest coverage can be taken directly; stopping at the first failure
    would let one disagreement among the first three pairs decide everything.
    """
    chosen = None
    for index, point in enumerate(points):
        if not_worse(point):
            chosen = index
    return chosen


def qualifying_counts(points: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    """How many dev curve points qualify and how many fail (is the working point a lone one?)."""
    qualifying = sum(1 for point in points if not_worse(point))
    return {"qualifying": qualifying, "failing": len(points) - qualifying}


# ---------------------------------------------------------------------------
# Savings and the whole system's numbers
# ---------------------------------------------------------------------------


def tokens_of(record: Any) -> int:
    return int(record.input_tokens) + int(record.output_tokens)


def savings(saved_call_ids: set[str], ledger: Sequence[Any], prices: Mapping[str, Any]) -> dict[str, Any]:
    """What the skipped sections' calls cost, against every strong-model call in ``ledger``.

    ``ledger`` holds ``UsageRecord`` chat rows. Calls are requests actually sent
    (a judge-cache hit is not one; its tokens are 0 anyway). First-pass calls are
    ``Bplus`` rows, checking calls ``C`` rows; every other system (link selection)
    is only in the total.
    """
    from app.relations.judge_cache import CACHE_HIT_FLAG
    from app.relations.ledger import cost_of

    known = {record.call_id for record in ledger}
    unknown = sorted(saved_call_ids - known)
    if unknown:
        raise ReportError(f"有 {len(unknown)} 个要省掉的调用不在账本里（例如 {unknown[0]}）")
    totals: Counter[str] = Counter()
    saved: Counter[str] = Counter()
    cost_total = cost_saved = 0.0
    unpriced = 0
    for record in ledger:
        tokens = tokens_of(record)
        cost = cost_of(record, prices)  # type: ignore[arg-type]
        if cost is None:
            unpriced += 1
            cost = 0.0
        sent = CACHE_HIT_FLAG not in (record.flags or [])
        totals["tokens"] += tokens
        totals[f"tokens:{record.system}"] += tokens
        cost_total += cost
        if record.call_id in saved_call_ids:
            saved["tokens"] += tokens
            saved[f"tokens:{record.system}"] += tokens
            saved[f"calls:{record.system}"] += sent
            cost_saved += cost
    return {
        "first_pass_calls_saved": saved[f"calls:{FIRST_PASS_SYSTEM}"],
        "check_calls_saved": saved[f"calls:{CHECK_SYSTEM}"],
        "tokens_saved": ratio(saved["tokens"], totals["tokens"]),
        "first_pass_tokens_saved": ratio(saved[f"tokens:{FIRST_PASS_SYSTEM}"], totals["tokens"]),
        "check_tokens_saved": ratio(saved[f"tokens:{CHECK_SYSTEM}"], totals["tokens"]),
        "tokens_by_system": {key.split(":", 1)[1]: value for key, value in sorted(totals.items()) if ":" in key},
        "cost_saved": {"k": round(cost_saved, 6), "n": round(cost_total, 6),
                       "rate": round(cost_saved / cost_total, 4) if cost_total else 0.0},
        "unpriced_calls": unpriced,
        "currency": prices.get("currency"),
        "price_version": prices.get("version"),
    }


def system_numbers(scored_split: Mapping[str, Any]) -> dict[str, Any]:
    """误改 and 漏判 (and the per-pair reference rows) from one split of ``score_run``'s output."""
    harmful, miss = scored_split["harmful_error"], scored_split["miss"]
    by_section = harmful["by_new_section"]

    def kn(item: Mapping[str, Any]) -> dict[str, Any]:  # score.py writes rate None for 0/0; this report writes 0
        return {"k": item["k"], "n": item["n"], "rate": item["rate"] or 0.0}

    return {
        "harmful_by_new_section": {**kn(by_section), "upper95": by_section["upper95"]},
        "miss_l3_by_new_section": kn(miss["l3_section_miss"]),
        "harmful_by_pair": kn(harmful),
        "merge_miss": kn(miss["merge_miss"]),
        "supersede_miss": kn(miss["supersede_miss"]),
        "link_miss": kn(miss["link_miss"]),
        "failed_or_missing_judgments": scored_split["failed_judgment_count"] + scored_split["missing_judgment_count"],
    }


def routed_judgments(
    pairs: Sequence[Any], strong: Mapping[str, Any], small: Mapping[str, str], skipped_pair_ids: set[str], rule: str
) -> list[Any]:
    """The routed system's judgments: the small model's on skipped sections, the strong model's elsewhere."""
    from app.relations.contracts import PairJudgment, Relation

    judgments = []
    for pair in pairs:
        if pair.pair_id in skipped_pair_ids:
            judgments.append(PairJudgment(
                run_id=f"D-{rule}", system="D", pair_id=pair.pair_id, new_note_key=pair.new_note.note_key,
                relation=Relation(small[pair.pair_id]), status="ok",
            ))
        else:
            judgments.append(strong[pair.pair_id])
    return judgments


# ---------------------------------------------------------------------------
# Reading the inputs
# ---------------------------------------------------------------------------


def read_label_order(train_log: Mapping[str, Any]) -> list[int]:
    """Index of none, link, handover in the predictions' score lists (from ``label_names``)."""
    names = list(train_log.get("label_names") or [])
    if sorted(names) != sorted(LABEL_NAMES) or len(names) != len(LABEL_NAMES):
        raise ReportError(f"train_log.json 的 label_names 是 {names}，应是 {list(LABEL_NAMES)} 的一种排列")
    return [names.index(name) for name in LABEL_NAMES]


def read_predictions(paths: Sequence[Path], order: Sequence[int], expected: set[str], *, what: str) -> dict[str, list[float]]:
    """``{pair_id: [none, link, handover] logits}`` from one or more predictions files; exactly ``expected``."""
    logits: dict[str, list[float]] = {}
    for path in paths:
        with Path(path).open("r", encoding="utf-8") as handle:
            for line_no, line in enumerate(handle, start=1):
                if not line.strip():
                    continue
                where = f"{Path(path).name} 第 {line_no} 行"
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    raise ReportError(f"{where} 不是合法的 JSON") from None
                if not isinstance(row, dict) or not isinstance(row.get("pair_id"), str):
                    raise ReportError(f"{where} 没有 pair_id")
                scores = row.get("logits")
                if (
                    not isinstance(scores, list)
                    or len(scores) != len(LABEL_NAMES)
                    or any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) for v in scores)
                ):
                    raise ReportError(f"{where}（{row['pair_id']}）的 logits 不是 3 个有限的数")
                if row["pair_id"] in logits:
                    raise ReportError(f"{what}的预测里 pair_id 重复：{row['pair_id']}")
                logits[row["pair_id"]] = [float(scores[index]) for index in order]
    missing, extra = sorted(expected - set(logits)), sorted(set(logits) - expected)
    if missing or extra:
        raise ReportError(
            f"{what}的预测和要预测的对不一致：缺 {len(missing)} 对、多 {len(extra)} 对"
            + (f"（例如缺 {missing[0]}）" if missing else "") + (f"（例如多 {extra[0]}）" if extra else "")
        )
    return logits


def check_listed(train_log: Mapping[str, Any], paths: Sequence[Path]) -> None:
    """Every predictions file is one this training run wrote (name and sha256 in ``outputs``)."""
    from app.relations.manifest import sha256_file

    outputs = train_log.get("outputs") or {}
    for path in paths:
        meta = outputs.get(Path(path).name)
        if not isinstance(meta, Mapping) or meta.get("sha256") != sha256_file(path):
            raise ReportError(f"{Path(path).name} 不在 train_log.json 的 outputs 里，或 sha256 对不上（不是这次训练写的）")


@dataclass
class StrongRun:
    split: str
    run_id: str
    manifest: dict[str, Any]
    judgments: dict[str, Any]  # pair_id -> PairJudgment
    ledger: list[Any]  # UsageRecord chat rows


def read_strong_run(run_dir: Path, split: str) -> StrongRun:
    from app.relations.contracts import PairJudgment, UsageRecord
    from app.relations.jsonl import read_jsonl
    from app.relations.manifest import sha256_file

    manifest_path = run_dir / "manifest.json"
    for path in (manifest_path, run_dir / "judgments.jsonl", run_dir / "ledger.jsonl"):
        if not path.is_file():
            raise ReportError(f"{split} 段强模型的运行目录缺 {path.name}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("official") is not True:
        raise ReportError(f"{split} 段强模型的运行不是正式运行（official 不是 true）")
    recorded = {Path(name).name: value for name, value in (manifest.get("outputs") or {}).items()}
    for name in ("judgments.jsonl", "ledger.jsonl"):
        if recorded.get(name) != sha256_file(run_dir / name):
            raise ReportError(f"{split} 段强模型的 {name} 和它的 manifest.json 记的 sha256 不同")
    judgments: dict[str, Any] = {}
    for judgment in read_jsonl(run_dir / "judgments.jsonl", PairJudgment):
        if judgment.pair_id in judgments:
            raise ReportError(f"{split} 段强模型的判断里 pair_id 重复：{judgment.pair_id}")
        judgments[judgment.pair_id] = judgment
    ledger = [record for record in read_jsonl(run_dir / "ledger.jsonl", UsageRecord) if record.kind == "chat"]
    return StrongRun(split, str(manifest.get("run_id")), manifest, judgments, ledger)


STRONG_CONFIG_KEYS = ("system", "provider", "model", "upstream_prompt_version", "prompt_version", "temperature",
                      "max_steps", "min_confidence")


def check_strong_runs(runs: Sequence[StrongRun]) -> dict[str, Any]:
    configs = [{key: (run.manifest.get("config") or {}).get(key) for key in STRONG_CONFIG_KEYS} for run in runs]
    if any(config != configs[0] for config in configs) or configs[0]["system"] != "C":
        raise ReportError(f"两段强模型的配置不一致或不是 C：{configs}")
    return {
        run.split: {"run_id": run.run_id, "official": run.manifest.get("official"),
                    "git_commit": run.manifest.get("git_commit"), "config": configs[0]}
        for run in runs
    }


# ---------------------------------------------------------------------------
# The report
# ---------------------------------------------------------------------------


@dataclass
class Split:
    name: str
    pairs: list[Any]  # CandidatePair
    sections: dict[tuple[str, str], list[str]]
    gold: dict[str, str]
    strong: StrongRun
    label_records: list[Any]  # the resolved primary LabelRecord of each pair (what score_run reads)


def build_split(name: str, pairs: Sequence[Any], gold_records: Mapping[str, Any], strong: StrongRun) -> Split:
    chosen = [pair for pair in pairs if pair.split == name]
    sections: dict[tuple[str, str], list[str]] = {}
    for pair in chosen:
        if pair.new_section is None:
            raise ReportError(f"{pair.pair_id} 不是章节对")
        sections.setdefault((pair.new_note.note_key, pair.new_section.section_id), []).append(pair.pair_id)
    ids = {pair.pair_id for pair in chosen}
    unlabeled = sorted(ids - set(gold_records))
    if unlabeled:
        raise ReportError(f"{name} 段有 {len(unlabeled)} 对没有作者的标注（例如 {unlabeled[0]}）")
    if set(strong.judgments) != ids:
        raise ReportError(f"{name} 段强模型判过的对和章节对文件不一致")
    gold = {pair_id: gold_records[pair_id].label.value for pair_id in ids}
    return Split(name, chosen, sections, gold, strong, [gold_records[pair_id] for pair_id in sorted(ids)])


def strong_relations(split: Split) -> dict[str, str]:
    """The strong model's relation per pair (a failed judgment reads as none, as in scoring)."""
    return {
        pair_id: ("none" if judgment.status == "failed" else judgment.relation.value)
        for pair_id, judgment in split.strong.judgments.items()
    }


def decisions_for(probs: Mapping[str, Sequence[float]], rule: str) -> tuple[dict[str, float], dict[str, str]]:
    scores, conclusions = {}, {}
    for pair_id, row in probs.items():
        scores[pair_id], conclusions[pair_id] = pair_decision(row, rule)
    return scores, conclusions


def test_report(
    split: Split, probs: Mapping[str, Sequence[float]], rule: str, threshold: float, prices: Mapping[str, Any]
) -> dict[str, Any]:
    from app.relations.scoring import score_run

    pair_scores, small = decisions_for({p: probs[p] for p in split.gold}, rule)
    scores = section_scores(split.sections, pair_scores)
    skipped = skipped_sections(scores, threshold)
    skipped_ids = {pair_id for key in skipped for pair_id in split.sections[key]}
    strong = strong_relations(split)
    routed = score_run(split.pairs, split.label_records, routed_judgments(split.pairs, split.strong.judgments, small,
                                                                           skipped_ids, rule), [], dict(prices))
    plain = score_run(split.pairs, split.label_records, list(split.strong.judgments.values()), [], dict(prices))
    saved_calls = {call for pair_id in skipped_ids for call in split.strong.judgments[pair_id].call_ids}
    return {
        "threshold": threshold,
        "skipped_sections": ratio(len(skipped), len(split.sections)),
        **part_numbers(sorted(skipped_ids), small, gold=split.gold, strong=strong),
        "system": {"routed": system_numbers(routed["by_split"][split.name]),
                   "strong_only": system_numbers(plain["by_split"][split.name])},
        "savings": savings(saved_calls, split.strong.ledger, prices),
    }


@dataclass
class Heldout:
    sections: dict[str, list[str]]  # "<job_id>/<section hash>" -> pair ids
    initial: dict[str, str]  # pair_id -> first-pass relation
    saved_calls_of: dict[str, set[str]]  # section -> first-pass + checking call ids
    ledger: list[Any]  # every chat UsageRecord of the held-out notes' jobs
    notes: int
    final: dict[str, str]  # pair_id -> the run's final relation (one of FINAL_RELATIONS, or UNKNOWN)
    final_unknown: dict[str, str]  # pair_id -> why its final relation is UNKNOWN
    check_files: list[Path]  # the checking records read (each job's trajectories.jsonl that exists)


UNKNOWN_NOT_CHECKED = "first_pass_l3_not_checked"
UNKNOWN_UNREADABLE = "unreadable_check"


def final_relations(
    sections: Sequence[Mapping[str, Any]], checks: Mapping[str, Sequence[Mapping[str, Any]]]
) -> tuple[dict[str, str], dict[str, str]]:
    """``({pair_id: final relation}, {pair_id: why unknown})`` of the held-out pairs in the recorded run.

    ``sections`` are calls.json's ``sections``; ``checks`` maps a pair id to its
    lines of its job's ``trajectories.jsonl`` in file order (only ``call_ids``
    and ``final.relation`` are read). The final relation is the pair's judgment
    after checking, the live guard and the one-merge-per-section rule: what the
    live analysis compiled its proposal from (``analyze._Run._verify``).

    - A pair the run sent to checking has a line there; its ``final.relation``
      was written after the guard (a refused retreat keeps the first pass's
      merge or supersede) and after the second one-merge-per-section pass.
      Several lines (a job resumed and checked it again) count when they all
      say the same.
    - A pair not sent to checking whose first-pass relation is none or link
      keeps it: nothing after the first pass changes such a judgment.
    - ``UNKNOWN``, reason ``UNKNOWN_NOT_CHECKED``: a pair not sent to checking
      whose first-pass relation is merge or supersede. Every such judgment is
      sent to checking unless the first pass's one-merge-per-section rule
      demoted it to link, and no record holds the pair's relation after that;
      it is in no case merge or supersede in the end.
    - ``UNKNOWN``, reason ``UNKNOWN_UNREADABLE``: checking lines that disagree,
      or a final relation that is not one of ``FINAL_RELATIONS``.

    Each section's checking call ids, read from these lines in pair order, must
    be its ``verify_call_ids`` (``heldout_pairs.py`` took them the same way);
    otherwise the records are not those calls.json was built from and the
    script stops.
    """
    final: dict[str, str] = {}
    why: dict[str, str] = {}
    for item in sections:
        call_ids: list[str] = []
        for pair_id, first in zip(item["pair_ids"], item["initial_relations"]):
            rows = checks.get(pair_id, [])
            call_ids.extend(str(call) for row in rows for call in row.get("call_ids") or [])
            if not rows:
                if first in ("none", "link"):
                    final[pair_id] = first
                else:
                    final[pair_id], why[pair_id] = UNKNOWN, UNKNOWN_NOT_CHECKED
                continue
            values = {(row.get("final") or {}).get("relation") for row in rows}
            value = next(iter(values))
            if len(values) == 1 and value in FINAL_RELATIONS:
                final[pair_id] = str(value)
            else:
                final[pair_id], why[pair_id] = UNKNOWN, UNKNOWN_UNREADABLE
        if call_ids != [str(call) for call in item["verify_call_ids"]]:
            raise ReportError(f"任务 {item['job_id']} 的查证记录和留出集 calls.json 记的查证调用对不上（--run-dir 不是那一遍？）")
    return final, why


def read_checks(runs_dir: Path, job_ids: Iterable[str]) -> tuple[dict[str, list[dict[str, Any]]], list[Path]]:
    """``({pair_id: [checking line, ...]}, [files read])`` from ``<runs_dir>/<job>/trajectories.jsonl``.

    A job that checked nothing has no such file. Only ``call_ids`` and
    ``final.relation`` of each line are kept (the lines carry note text).
    """
    checks: dict[str, list[dict[str, Any]]] = {}
    files: list[Path] = []
    for job_id in sorted(set(job_ids)):
        if not (runs_dir / job_id).is_dir():
            raise ReportError(f"--run-dir 里没有留出集任务 {job_id} 的记录目录")
        path = runs_dir / job_id / CHECKS_FILENAME
        if not path.is_file():
            continue
        files.append(path)
        with path.open("r", encoding="utf-8") as handle:
            for line in handle:
                if not line.strip():
                    continue
                row = json.loads(line)
                checks.setdefault(str(row.get("pair_id")), []).append({
                    "call_ids": [str(call) for call in row.get("call_ids") or []],
                    "final": {"relation": (row.get("final") or {}).get("relation")},
                })
    return checks, files


def read_heldout(heldout_dir: Path, run_dir: Path) -> Heldout:
    from app.relations.contracts import UsageRecord
    from app.relations.manifest import sha256_file

    pairs_path, calls_path = heldout_dir / "pairs.jsonl", heldout_dir / "calls.json"
    for path in (pairs_path, calls_path):
        if not path.is_file():
            raise ReportError(f"留出集目录缺 {path.name}")
    calls = json.loads(calls_path.read_text(encoding="utf-8"))
    if calls.get("format") != HELDOUT_CALLS_FORMAT:
        raise ReportError(f"calls.json 的格式是 {calls.get('format')}，应是 {HELDOUT_CALLS_FORMAT}")
    if calls.get("pairs_sha256") != sha256_file(pairs_path):
        raise ReportError("留出集的 pairs.jsonl 和 calls.json 记的 sha256 不同（不是同一次写的）")
    pair_ids = []
    with pairs_path.open("r", encoding="utf-8") as handle:
        for line in handle:
            if line.strip():
                pair_ids.append(json.loads(line)["pair_id"])
    sections: dict[str, list[str]] = {}
    initial: dict[str, str] = {}
    saved: dict[str, set[str]] = {}
    for item in calls["sections"]:
        key = f"{item['job_id']}/{item['section']}"
        if key in sections or len(item["pair_ids"]) != len(item["initial_relations"]):
            raise ReportError("calls.json 的章节记录重复或对数不一致")
        sections[key] = list(item["pair_ids"])
        initial.update(zip(item["pair_ids"], item["initial_relations"]))
        saved[key] = set(item["initial_call_ids"]) | set(item["verify_call_ids"])
    if sorted(initial) != sorted(pair_ids) or len(pair_ids) != len(set(pair_ids)):
        raise ReportError("留出集 calls.json 里的对和 pairs.jsonl 不一致")
    ledger = [UsageRecord.model_validate(row) for note in calls["notes"] for row in note["chat_calls"]]
    runs_dir = run_dir / "live" / "runs"
    if not runs_dir.is_dir():
        raise ReportError("--run-dir 里没有 live/runs（那一遍线上分析的记录）")
    checks, check_files = read_checks(runs_dir, (item["job_id"] for item in calls["sections"]))
    final, final_unknown = final_relations(calls["sections"], checks)
    return Heldout(sections, initial, saved, ledger, len(calls["notes"]), final, final_unknown, check_files)


def heldout_report(
    heldout: Heldout, probs: Mapping[str, Sequence[float]], rule: str, threshold: float, prices: Mapping[str, Any]
) -> dict[str, Any]:
    pair_scores, small = decisions_for(probs, rule)
    scores = section_scores(heldout.sections, pair_scores)
    skipped = skipped_sections(scores, threshold)
    pair_ids = [pair_id for key in skipped for pair_id in heldout.sections[key]]
    saved_calls = {call for key in skipped for call in heldout.saved_calls_of[key]}
    in_part = Counter(heldout.final[pair_id] for pair_id in pair_ids)
    return {
        "threshold": threshold,
        "notes": heldout.notes,
        "skipped_sections": ratio(len(skipped), len(heldout.sections)),
        **part_numbers(pair_ids, small, gold=None, strong=heldout.initial),
        # All held-out pairs (the denominators) and the run's final relations (``final_relations``).
        "strong_l3_total": sum(1 for relation in heldout.initial.values() if CLASS_OF_RELATION[relation] == "handover"),
        "final_l3_total": sum(1 for relation in heldout.final.values() if relation in ("merge", "supersede")),
        "final_l3_in_part": in_part["merge"] + in_part["supersede"],
        "final_in_part": {relation: in_part[relation] for relation in (*FINAL_RELATIONS, UNKNOWN)},
        "final_unknown_total": len(heldout.final_unknown),
        "final_unknown_by_reason": {reason: sum(1 for value in heldout.final_unknown.values() if value == reason)
                                    for reason in (UNKNOWN_NOT_CHECKED, UNKNOWN_UNREADABLE)},
        "savings": savings(saved_calls, heldout.ledger, prices),
    }


def build_report(
    *,
    dev: Split,
    test: Split,
    labeled_logits: Mapping[str, Sequence[float]],
    heldout: Heldout,
    heldout_logits: Mapping[str, Sequence[float]],
    prices: Mapping[str, Any],
) -> dict[str, Any]:
    """Everything but the provenance block (pure: no file I/O)."""
    dev_ids = sorted(dev.gold)
    dev_labels = [LABEL_NAMES.index(CLASS_OF_RELATION[dev.gold[p]]) for p in dev_ids]
    fit = fit_temperature([labeled_logits[p] for p in dev_ids], dev_labels)
    temperature = fit["temperature"]

    def probs_of(ids: Iterable[str], logits: Mapping[str, Sequence[float]], t: float) -> dict[str, list[float]]:
        return {p: softmax(logits[p], t) for p in ids}

    calibration: dict[str, Any] = {**fit, "ece": {}}
    for split in (dev, test):
        ids = sorted(split.gold)
        labels = [LABEL_NAMES.index(CLASS_OF_RELATION[split.gold[p]]) for p in ids]
        calibration["ece"][split.name] = {
            stage: calibration_error([softmax(labeled_logits[p], t) for p in ids], labels)
            for stage, t in (("before", 1.0), ("after", temperature))
        }
    dev_probs = probs_of(dev.gold, labeled_logits, temperature)
    test_probs = probs_of(test.gold, labeled_logits, temperature)
    heldout_probs = probs_of(heldout.initial, heldout_logits, temperature)

    rules: dict[str, Any] = {}
    for rule in RULES:
        curves = {}
        for split, probs in ((dev, dev_probs), (test, test_probs)):
            pair_scores, small = decisions_for(probs, rule)
            curves[split.name] = curve(split.sections, section_scores(split.sections, pair_scores), small,
                                       gold=split.gold, strong=strong_relations(split))
        index = choose_working_point(curves["dev"])
        entry: dict[str, Any] = {
            "title": RULE_TITLES[rule],
            "working_point_rule": WORKING_POINT_RULE,
            "dev_curve_points": qualifying_counts(curves["dev"]),
            "dev_curve": curves["dev"],
            "test_curve": curves["test"],
        }
        if index is None:
            entry.update(working_point=None, message="没有可用的工作点", test=None, heldout=None)
        else:
            point = curves["dev"][index]
            threshold = point["threshold"]
            entry.update(
                working_point={"threshold": threshold, "curve_index": index,
                               "dev_skipped_sections": point["skipped_sections"], "dev_pairs_accepted": point["pairs"],
                               "dev": point},
                message=None,
                test=test_report(test, test_probs, rule, threshold, prices),
                heldout=heldout_report(heldout, heldout_probs, rule, threshold, prices),
            )
        rules[rule] = entry
    return {
        "sizes": {
            "dev": {"new_sections": len(dev.sections), "pairs": len(dev.gold)},
            "test": {"new_sections": len(test.sections), "pairs": len(test.gold)},
            "heldout": {"notes": heldout.notes, "new_sections": len(heldout.sections), "pairs": len(heldout.initial)},
        },
        "calibration": calibration,
        "rules": rules,
    }


def routing_params(report: Mapping[str, Any], train_log: Mapping[str, Any], code: Mapping[str, Any]) -> dict[str, Any]:
    """``routing.json`` (M4d): what the live routing (``app.relations.small_model_scorer``) reads, and nothing else.

    Per way of accepting, the temperature and the working point's threshold (``None`` when that way has no
    working point; the live side then falls back to the strong model). The rest comes from the training run's
    ``train_log.json`` (run id, base model and revision, the order of the three scores, the bundle's text
    template, ``--max-length`` and the per-side character cut), plus this report's code version. The live side
    refuses a file whose label order or template does not match the model and the code.
    """
    temperature = report["calibration"]["temperature"]
    return {
        "format": ROUTING_FORMAT,
        "train_run_id": train_log.get("run_id"),
        "base_model": train_log.get("base_model"),
        "base_model_revision": train_log.get("base_model_revision"),
        "label_names": train_log.get("label_names"),
        "text_template": (train_log.get("bundle") or {}).get("text_template"),
        "max_length": (train_log.get("args") or {}).get("max_length"),
        "chars_per_side": (train_log.get("char_cut") or {}).get("chars_per_side"),
        "rules": {
            rule: {"temperature": temperature,
                   "threshold": None if entry["working_point"] is None else entry["working_point"]["threshold"]}
            for rule, entry in report["rules"].items()
        },
        "report_code": dict(code),
    }


# ---------------------------------------------------------------------------
# Markdown
# ---------------------------------------------------------------------------


def _kn(item: Mapping[str, Any] | None) -> str:
    if item is None:
        return "—"
    return f"{item['k']}/{item['n']}（{item['rate'] * 100:.1f}%）"


def _cost(item: Mapping[str, Any]) -> str:
    return f"{item['k']:.4f}/{item['n']:.4f}（{item['rate'] * 100:.1f}%）"


def _savings_lines(savings_: Mapping[str, Any]) -> list[str]:
    return [
        f"- 省掉的初判调用 {savings_['first_pass_calls_saved']} 次，连带省掉的查证调用 {savings_['check_calls_saved']} 次",
        f"- 省掉的 token（初判 + 连带的查证）占这部分强模型全部 token：{_kn(savings_['tokens_saved'])}；"
        f"其中初判 {_kn(savings_['first_pass_tokens_saved'])}，查证 {_kn(savings_['check_tokens_saved'])}",
        f"- 省掉的钱（{savings_['currency']}，价格表 {savings_['price_version']}，按高峰价）：{_cost(savings_['cost_saved'])}"
        + (f"；没有价格的调用 {savings_['unpriced_calls']} 次" if savings_["unpriced_calls"] else ""),
        f"- 这部分强模型全部 token 按系统分：{savings_['tokens_by_system']}",
    ]


def _final_lines(held: Mapping[str, Any], n_pairs: int) -> list[str]:
    """The held-out set's first-pass and final merges/supersedes (``final_relations``), in plain sentences."""
    final, unknown = held["final_in_part"], held["final_unknown_by_reason"]
    lines = [
        f"- 强模型初判是合并或取代的对：留出集全部 {n_pairs} 对里一共 {held['strong_l3_total']} 对，落在跳过的章节里的 "
        f"{_kn(ratio(held['strong_l3_in_part'], held['strong_l3_total']))}",
        f"- 那一遍最终定为合并或取代的对（查证之后、线上守卫之后的最终结论，也就是线上拿去编提案的那一份）：留出集一共 "
        f"{held['final_l3_total']} 对，落在跳过的章节里的 {_kn(ratio(held['final_l3_in_part'], held['final_l3_total']))}"
        "——分流会少掉的合并/取代就是落在跳过的章节里的这几对",
        f"- 跳过的章节里各对的最终结论：合并 {final['merge']}、取代 {final['supersede']}、互链 {final['link']}、"
        f"不动 {final['none']}、恢复不出来 {final[UNKNOWN]}",
    ]
    if held["final_unknown_total"]:
        text = (
            f"- 恢复不出来的：留出集一共 {held['final_unknown_total']} 对。其中 {unknown[UNKNOWN_NOT_CHECKED]} 对初判是合并或取代、"
            "但没有送查证：同一节里初判有不止一个合并或取代时，线上第一遍只留把握最高的一个，其余降成互链，这些对没有送查证"
            "（只有把握低于一半的才会送），记录里没有降级之后逐对的结论；按线上代码它们最后都不是合并或取代，"
            "所以不影响上面合并/取代的计数"
        )
        if unknown[UNKNOWN_UNREADABLE]:
            text += (
                f"；另有 {unknown[UNKNOWN_UNREADABLE]} 对的查证记录读不出唯一的结论（同一对有几条结论不同的记录，或结论不认识），"
                "它们可能是合并或取代，上面的计数没有算进去"
            )
        lines.append(text + "。")
    return lines


def render_markdown(report: Mapping[str, Any]) -> str:
    meta = report["provenance"]
    lines = ["# M4c 小模型分流：校准、工作点与出数", ""]
    if meta["code"]["git_dirty"]:
        lines += ["> 非正式：出数时工作区有未提交的改动。", ""]
    lines += [
        f"- 代码 {meta['code']['git_commit'][:10]}，工作区{'不干净' if meta['code']['git_dirty'] else '干净'}；"
        f"运行 {meta['started_at']} → {meta['finished_at']}（{meta['seconds']} 秒）",
        f"- 训练运行 {meta['train_log'].get('run_id')}，分数顺序 {meta['train_log'].get('label_names')}",
        f"- 强模型：开发段 {meta['strong_runs']['dev']['run_id']}，测试段 {meta['strong_runs']['test']['run_id']}"
        f"（都是正式运行，配置一致）",
        "",
        "| 输入 | 文件 | sha256 |",
        "| --- | --- | --- |",
    ]
    for name, item in meta["inputs"].items():
        lines.append(f"| {name} | `{item['path']}` | `{item['sha256'][:16]}` |")
    sizes = report["sizes"]
    checks = meta["heldout_trajectories"]
    lines += [
        "",
        f"留出集各对最终的结论读自那一遍的查证记录 `{checks['run_dir']}/live/runs/<任务>/{CHECKS_FILENAME}`："
        f"{len(checks['files'])} 个文件（各自的 sha256 在 report.json 的 provenance.heldout_trajectories）。",
        "",
        f"规模：开发段 {sizes['dev']['new_sections']} 个新章节、{sizes['dev']['pairs']} 对；测试段 "
        f"{sizes['test']['new_sections']} 个、{sizes['test']['pairs']} 对；留出集 {sizes['heldout']['notes']} 篇、"
        f"{sizes['heldout']['new_sections']} 个新章节、{sizes['heldout']['pairs']} 对。",
        "",
        "## 校准",
        "",
    ]
    cal = report["calibration"]
    lines.append(
        f"温度 {cal['temperature']}（开发段 {cal['n']} 对上拟合；平均负对数似然 T=1 时 {cal['nll_at_1']}，拟合后 "
        f"{cal['nll_fitted']}" + ("；落在搜索边界上" if cal["at_bound"] else "") + "）。"
    )
    lines += ["", "| 段 | 校准前 ECE | 校准后 ECE | 样本数 |", "| --- | --- | --- | --- |"]
    for split, item in cal["ece"].items():
        lines.append(f"| {split} | {item['before']['ece']} | {item['after']['ece']} | {item['after']['n']} |")
    lines += ["", "各区间（校准后）的样本数：" + "；".join(
        f"{split} " + ", ".join(f"[{b['range'][0]:.1f},{b['range'][1]:.1f}) {b['n']}" for b in item["after"]["bins"] if b["n"])
        for split, item in cal["ece"].items()), ""]
    for rule, entry in report["rules"].items():
        lines += [f"## {entry['title']}（{rule}）", ""]
        for split_name, title in (("dev", "开发段曲线（定工作点用）"), ("test", "测试段曲线（只看，不调）")):
            lines += [f"### {title}", "",
                      "| 阈值 | 跳过的新章节 | 其中的对 | 小模型与标注不一致 | 漏掉的合并/取代 | 强模型同一部分不一致 |",
                      "| --- | --- | --- | --- | --- | --- |"]
            for point in entry[f"{split_name}_curve"]:
                lines.append(
                    f"| {point['threshold']:.6g} | {_kn(point['skipped_sections'])} | {point['pairs']} | "
                    f"{_kn(point['small_disagree'])} | 合并 {point['missed_merge']}，取代 {point['missed_supersede']} | "
                    f"{_kn(point['strong_disagree'])} |"
                )
            if not entry[f"{split_name}_curve"]:
                lines.append("| （没有能跳过的新章节） | | | | | |")
            lines.append("")
        counts = entry["dev_curve_points"]
        lines += [f"工作点的规则：{entry['working_point_rule']}",
                  f"开发段曲线 {counts['qualifying'] + counts['failing']} 个点里，满足条件的 {counts['qualifying']} 个、"
                  f"不满足的 {counts['failing']} 个。", ""]
        if entry["working_point"] is None:
            lines += [f"**{entry['message']}**：开发段曲线上没有一个点满足条件。", ""]
            continue
        wp = entry["working_point"]
        lines += [f"**工作点**：阈值 {wp['threshold']:.6g}（开发段曲线第 {wp['curve_index'] + 1} 个点）；开发段在这个点上"
                  f"跳过新章节 {_kn(wp['dev_skipped_sections'])}，接住 {wp['dev_pairs_accepted']} 对。", ""]
        test = entry["test"]
        lines += [
            "### 测试段（阈值用开发段定的）",
            "",
            f"- 跳过的新章节 {_kn(test['skipped_sections'])}；接住的对 {test['pairs']}；小模型结论 {test['small_conclusions']}",
            f"- 接住的对里与标注不一致 {_kn(test['small_disagree'])}，其中漏掉的合并 {test['missed_merge']}、取代 "
            f"{test['missed_supersede']}；强模型在同一部分上不一致 {_kn(test['strong_disagree'])}",
            "",
            "| 整个系统 | 误改（按新章节） | 漏判（合并/取代，按新章节） | 误改（按对） | 合并漏判（按对） | 取代漏判（按对） | 互链判成不动 |",
            "| --- | --- | --- | --- | --- | --- | --- |",
        ]
        for name, title in (("strong_only", "不分流"), ("routed", "分流后")):
            item = test["system"][name]
            lines.append(
                f"| {title} | {_kn(item['harmful_by_new_section'])} | {_kn(item['miss_l3_by_new_section'])} | "
                f"{_kn(item['harmful_by_pair'])} | {_kn(item['merge_miss'])} | {_kn(item['supersede_miss'])} | "
                f"{_kn(item['link_miss'])} |"
            )
        lines += ["", *_savings_lines(test["savings"]), ""]
        held = entry["heldout"]
        lines += [
            "### 留出集（没有标注；强模型的数来自那一遍的账本）",
            "",
            f"- {held['notes']} 篇；跳过的新章节 {_kn(held['skipped_sections'])}；接住的对 {held['pairs']}；"
            f"小模型结论 {held['small_conclusions']}",
            f"- 跳过的章节里，小模型与强模型初判不一致 {_kn(held['small_vs_strong_disagree'])}（其中强模型初判是合并或取代的 "
            f"{held['strong_l3_in_part']} 对）",
            *_final_lines(held, sizes["heldout"]["pairs"]),
            *_savings_lines(held["savings"]),
            "",
        ]
    return "\n".join(lines)


def summary_lines(report: Mapping[str, Any]) -> list[str]:
    sizes, cal = report["sizes"], report["calibration"]
    lines = [
        f"规模：开发段 {sizes['dev']['new_sections']} 个新章节 / {sizes['dev']['pairs']} 对；测试段 "
        f"{sizes['test']['new_sections']} / {sizes['test']['pairs']}；留出集 {sizes['heldout']['notes']} 篇 / "
        f"{sizes['heldout']['new_sections']} / {sizes['heldout']['pairs']}",
        f"温度 {cal['temperature']}；ECE 开发段 {cal['ece']['dev']['before']['ece']}→{cal['ece']['dev']['after']['ece']}，"
        f"测试段 {cal['ece']['test']['before']['ece']}→{cal['ece']['test']['after']['ece']}",
    ]
    for rule, entry in report["rules"].items():
        counts = entry["dev_curve_points"]
        points = (f"开发段曲线 {counts['qualifying'] + counts['failing']} 个点（满足条件 {counts['qualifying']}、"
                  f"不满足 {counts['failing']}）")
        if entry["working_point"] is None:
            lines.append(f"{entry['title']}：{points}；{entry['message']}")
            continue
        test, held, wp = entry["test"], entry["heldout"], entry["working_point"]
        lines.append(
            f"{entry['title']}：{points}，阈值 {wp['threshold']:.6g}（开发段跳过 {_kn(wp['dev_skipped_sections'])}、"
            f"接住 {wp['dev_pairs_accepted']} 对）；"
            f"测试段跳过 {_kn(test['skipped_sections'])}，不一致 {_kn(test['small_disagree'])}（强模型 "
            f"{_kn(test['strong_disagree'])}），漏掉的合并/取代 {test['missed_l3']}，误改 "
            f"{_kn(test['system']['routed']['harmful_by_new_section'])}（不分流 "
            f"{_kn(test['system']['strong_only']['harmful_by_new_section'])}），漏判 "
            f"{_kn(test['system']['routed']['miss_l3_by_new_section'])}（不分流 "
            f"{_kn(test['system']['strong_only']['miss_l3_by_new_section'])}），省 token "
            f"{_kn(test['savings']['tokens_saved'])}；留出集跳过 {_kn(held['skipped_sections'])}，省 token "
            f"{_kn(held['savings']['tokens_saved'])}（其中初判 {_kn(held['savings']['first_pass_tokens_saved'])}）"
            f"，最终的合并/取代落在跳过的章节里 {held['final_l3_in_part']}/{held['final_l3_total']}"
            f"（恢复不出来 {held['final_unknown_total']} 对）"
        )
    return lines


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="report.py", description=__doc__.splitlines()[0])
    parser.add_argument("--train-log", type=Path, required=True, help="Mac 上训练运行的 train_log.json")
    parser.add_argument("--labeled-predictions", type=Path, action="append", required=True,
                        help="标注集（开发段 + 测试段）的预测文件，可以给多个")
    parser.add_argument("--heldout-predictions", type=Path, required=True, help="留出集的预测文件")
    parser.add_argument("--heldout-dir", type=Path, default=DEFAULT_HELDOUT_DIR, help="heldout_pairs.py 的输出目录")
    parser.add_argument("--run-dir", type=Path, default=DEFAULT_RUN_DIR,
                        help="留出集来自的那一遍线上分析的运行目录（读 live/runs/<任务>/trajectories.jsonl：各对最终的结论）")
    parser.add_argument("--pairs", type=Path, default=DEFAULT_PAIRS, help="标注集的章节对")
    parser.add_argument("--labels", type=Path, default=DEFAULT_LABELS, help="作者的标注")
    parser.add_argument("--dev-run", type=Path, default=DEFAULT_DEV_RUN, help="开发段强模型（C）的运行目录")
    parser.add_argument("--test-run", type=Path, default=DEFAULT_TEST_RUN, help="测试段强模型（C）的运行目录")
    parser.add_argument("--prices", type=Path, default=DEFAULT_PRICES, help="价格表")
    parser.add_argument("--out", type=Path, default=None, help="输出目录（默认 data/private/m4/report/<UTC 时间>）")
    return parser


def _relative(path: Path) -> str:
    try:
        return str(Path(path).resolve().relative_to(ROOT_DIR))
    except ValueError:
        return str(Path(path).resolve())


def main(argv: list[str] | None = None) -> int:
    args = _build_arg_parser().parse_args(argv)
    try:
        return _run(args)
    except ReportError as exc:
        print(f"STOP: {exc}")
        return 1


def _run(args: argparse.Namespace) -> int:
    from app.relations.contracts import CandidatePair, LabelRecord
    from app.relations.jsonl import read_jsonl
    from app.relations.ledger import load_prices
    from app.relations.manifest import git_state, sha256_file
    from app.relations.scoring import _gold_map

    started_wall = datetime.now(timezone.utc)
    started = time.monotonic()
    out = args.out or (DEFAULT_OUT_PARENT / started_wall.strftime("%Y%m%dT%H%M%SZ"))
    out = out.resolve()
    if out.exists():
        raise ReportError("--out 已存在；换一个")
    try:
        out.relative_to(PRIVATE_DIR.resolve())
    except ValueError as exc:
        raise ReportError("--out 必须在 data/private/ 下") from exc
    heldout_pairs = args.heldout_dir / "pairs.jsonl"
    inputs = {
        "train_log": args.train_log,
        **{f"labeled_predictions[{i}]": path for i, path in enumerate(args.labeled_predictions)},
        "heldout_predictions": args.heldout_predictions,
        "pairs": args.pairs,
        "labels": args.labels,
        "dev_judgments": args.dev_run / "judgments.jsonl",
        "dev_ledger": args.dev_run / "ledger.jsonl",
        "dev_manifest": args.dev_run / "manifest.json",
        "test_judgments": args.test_run / "judgments.jsonl",
        "test_ledger": args.test_run / "ledger.jsonl",
        "test_manifest": args.test_run / "manifest.json",
        "heldout_pairs": heldout_pairs,
        "heldout_calls": args.heldout_dir / "calls.json",
        "prices": args.prices,
    }
    for name, path in inputs.items():
        if not Path(path).is_file():
            raise ReportError(f"找不到输入 {name}")

    train_log = json.loads(args.train_log.read_text(encoding="utf-8"))
    order = read_label_order(train_log)
    check_listed(train_log, [*args.labeled_predictions, args.heldout_predictions])
    pairs = [pair for pair in read_jsonl(args.pairs, CandidatePair)]
    gold_records = _gold_map(list(read_jsonl(args.labels, LabelRecord)))
    strong_dev, strong_test = read_strong_run(args.dev_run, "dev"), read_strong_run(args.test_run, "test")
    strong_meta = check_strong_runs([strong_dev, strong_test])
    dev = build_split("dev", pairs, gold_records, strong_dev)
    test = build_split("test", pairs, gold_records, strong_test)
    if len(dev.gold) + len(test.gold) != len(pairs):
        raise ReportError("章节对文件里有既不是 dev 也不是 test 的对")
    labeled_logits = read_predictions(args.labeled_predictions, order, {pair.pair_id for pair in pairs}, what="标注集")
    heldout = read_heldout(args.heldout_dir, args.run_dir)
    heldout_logits = read_predictions([args.heldout_predictions], order, set(heldout.initial), what="留出集")
    prices = load_prices(args.prices)

    report = build_report(dev=dev, test=test, labeled_logits=labeled_logits, heldout=heldout,
                          heldout_logits=heldout_logits, prices=prices)
    commit, dirty, diff_sha = git_state(ROOT_DIR)
    finished_wall = datetime.now(timezone.utc)
    report = {
        "kind": "m4c-small-model-report",
        "provenance": {
            "code": {"git_commit": commit, "git_dirty": dirty, "git_diff_sha256": diff_sha},
            "workspace_clean": not dirty,
            "started_at": started_wall.isoformat(timespec="seconds"),
            "finished_at": finished_wall.isoformat(timespec="seconds"),
            "seconds": round(time.monotonic() - started, 1),
            "inputs": {name: {"path": _relative(path), "sha256": sha256_file(path)} for name, path in inputs.items()},
            "heldout_trajectories": {"run_dir": _relative(args.run_dir),
                                     "files": {_relative(path): sha256_file(path) for path in heldout.check_files}},
            "train_log": {"run_id": train_log.get("run_id"), "label_names": train_log.get("label_names"),
                          "best_epoch": train_log.get("best_epoch")},
            "strong_runs": strong_meta,
        },
        **report,
    }
    out.mkdir(parents=True)
    (out / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (out / "report.md").write_text(render_markdown(report) + "\n", encoding="utf-8")
    routing = routing_params(report, train_log, report["provenance"]["code"])
    (out / ROUTING_FILENAME).write_text(json.dumps(routing, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    for line in summary_lines(report):
        print(line)
    print(f"代码 {commit[:10]}，工作区{'不干净' if dirty else '干净'}；写好 {_relative(out)}/report.json、report.md、"
          f"{ROUTING_FILENAME}（线上分流读的参数：拷到 Mac 上的模型目录里）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
