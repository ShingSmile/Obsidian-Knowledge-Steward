"""M4d: on the author's Mac, check that the live scorer gives the scores the evaluation was made with.

    backend/.venv/bin/python eval/small_model/check_scorer.py --model-dir <run>/model \\
        [--predictions <run>/predictions-labeled.jsonl] [--bundle data/private/m4/train_bundle.tar.gz] [--n 64]

Runs in the backend's environment after ``bash scripts/install_backend.sh --small-model``, with ``routing.json``
already copied into the model directory. Takes the first ``--n`` pairs of the training bundle's labelled set
(``predict-labeled.jsonl``: the texts the model was evaluated on, already in the shared text template), scores them
with the live scorer (``app.relations.small_model_scorer.SmallModelScorer``: the same loading, device, float32,
encoding and batches of ``SCORE_BATCH_SIZE`` as the live analysis; the token limit and the label order from
``routing.json``), and compares every pair's three raw scores with the full training run's predictions file, which
was written from the same rows in the same batches. It passes when no score differs by more than ``TOLERANCE``.
This is the evidence that the model the live analysis runs is the one that was evaluated; it also measures the
time to load the model and to score a pair.

Prints counts and seconds only (no note text, no paths): pass or fail, the largest difference, the device, the
seconds to load the model, the seconds per pair, and how long a note's most pairs would take at that speed against
the live time limit. Exit 0 pass, 1 fail, 2 an input problem or the scorer could not run (its reason is printed).
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from bundle import BundleError, predict_file_name, read_bundle  # noqa: E402

ROOT_DIR = Path(__file__).resolve().parents[2]
BACKEND_DIR = ROOT_DIR / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.relations.live_inputs import DEFAULT_K_EVAL_V2  # noqa: E402
from app.relations.small_model_scorer import (  # noqa: E402
    DEFAULT_SCORE_LIMIT_S,
    SmallModelScorer,
    SmallModelUnavailable,
    read_routing,
)
from app.writeback.analyze import DEFAULT_MAX_SECTIONS_PER_NOTE, DEFAULT_SMALL_MODEL_RULE, ENV_SMALL_MODEL_DIR  # noqa: E402

DEFAULT_BUNDLE = ROOT_DIR / "data" / "private" / "m4" / "train_bundle.tar.gz"
PREDICT_SET = "labeled"
DEFAULT_N = 64
# Largest allowed difference of one raw score (a logit; they run to about +-10). The predictions file rounds to 6
# decimals and float32 kernels differ by far less than 1e-3 between two runs of the same weights on the same rows;
# a different model, epoch, template or truncation moves scores by 0.1 and more.
TOLERANCE = 1e-3
MAX_PAIRS_PER_NOTE = DEFAULT_MAX_SECTIONS_PER_NOTE * DEFAULT_K_EVAL_V2

REASON_TEXT = {
    "missing_deps": "没装 torch / transformers：先运行 bash scripts/install_backend.sh --small-model",
    "no_model_dir": "模型目录不存在",
    "bad_routing": "模型目录里的 routing.json 缺、读不了，或没有这种接法的阈值：把开发机上的 routing.json 拷进来",
    "mismatch": "routing.json 和模型或代码对不上（三类的顺序、文字模板、每侧字符上限）：拷错了文件，或代码不是同一个提交",
    "load_failed": "模型加载失败",
    "score_failed": "打分时出错（含内存不够）",
    "timeout": "打分超时",
}


def read_predictions(path: Path) -> dict[str, list[float]]:
    scores: dict[str, list[float]] = {}
    with path.open("r", encoding="utf-8") as handle:
        for line in handle:
            if line.strip():
                row = json.loads(line)
                scores[row["pair_id"]] = [float(value) for value in row["logits"]]
    return scores


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="check_scorer.py", description="在 Mac 上核对：线上的打分器给出的分数和评测用的预测文件逐对相同。"
    )
    parser.add_argument("--model-dir", type=Path, default=None,
                        help=f"训练出的模型目录（里面要有 routing.json）；默认读环境变量 {ENV_SMALL_MODEL_DIR}")
    parser.add_argument("--predictions", type=Path, default=None,
                        help=f"全量训练写出的 predictions-{PREDICT_SET}.jsonl（默认在模型目录的上一级）")
    parser.add_argument("--bundle", type=Path, default=DEFAULT_BUNDLE, help=f"训练包（默认 {DEFAULT_BUNDLE}）")
    parser.add_argument("--n", type=int, default=DEFAULT_N, help=f"核对前几对（默认 {DEFAULT_N}；取 8 的倍数，批次和训练时一样）")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_arg_parser().parse_args(argv)
    raw_dir = args.model_dir or (Path(os.environ[ENV_SMALL_MODEL_DIR]) if os.environ.get(ENV_SMALL_MODEL_DIR) else None)
    if raw_dir is None:
        print(f"没有给模型目录：用 --model-dir，或设环境变量 {ENV_SMALL_MODEL_DIR}", file=sys.stderr)
        return 2
    model_dir = raw_dir.expanduser()
    predictions_path = args.predictions or model_dir.parent / f"predictions-{PREDICT_SET}.jsonl"
    if args.n < 1:
        print("--n 要是正整数", file=sys.stderr)
        return 2
    try:
        routing = read_routing(model_dir, DEFAULT_SMALL_MODEL_RULE)
    except SmallModelUnavailable as exc:
        print(f"没法核对：{REASON_TEXT.get(exc.reason, exc.reason)}", file=sys.stderr)
        return 2
    try:
        _, files, _ = read_bundle(args.bundle)
    except BundleError as exc:
        print(f"没法核对：{exc}", file=sys.stderr)
        return 2
    rows = files.get(predict_file_name(PREDICT_SET), [])[: args.n]
    if not predictions_path.is_file():
        print(f"没法核对：找不到 predictions-{PREDICT_SET}.jsonl（用 --predictions 指定）", file=sys.stderr)
        return 2
    expected = read_predictions(predictions_path)
    missing = [row["pair_id"] for row in rows if row["pair_id"] not in expected]
    if not rows or missing:
        print(f"没法核对：训练包的 {PREDICT_SET} 集合有 {len(rows)} 对可核，其中 {len(missing)} 对不在预测文件里"
              "（预测文件和训练包不是同一次的？）", file=sys.stderr)
        return 2

    print(f"核对训练运行 {routing.train_run_id} 的模型：{PREDICT_SET} 集合的前 {len(rows)} 对，"
          f"最长 {routing.max_length} 个 token，容差 {TOLERANCE:g}")
    scorer = SmallModelScorer(model_dir)
    try:
        scores = scorer.score([(row["text_a"], row["text_b"]) for row in rows], max_length=routing.max_length,
                              label_names=routing.label_names, limit_s=None)
        device = scorer.device
    except SmallModelUnavailable as exc:
        print(f"没法核对：{REASON_TEXT.get(exc.reason, exc.reason)}", file=sys.stderr)
        return 2
    finally:
        scorer.release()
    differences = [abs(got - want) for row, got_row in zip(rows, scores)
                   for got, want in zip(got_row, expected[row["pair_id"]])]
    worst = max(differences)
    over = sum(1 for row, got_row in zip(rows, scores)
               if any(abs(got - want) > TOLERANCE for got, want in zip(got_row, expected[row["pair_id"]])))
    per_pair = (scorer.score_seconds or 0.0) / len(rows)
    print(f"设备：{device}；加载模型 {scorer.load_seconds:.1f} 秒；打分 {scorer.score_seconds:.1f} 秒，每对 {per_pair:.3f} 秒"
          "（含第一批的预热）")
    print(f"按这个速度，一篇最多 {MAX_PAIRS_PER_NOTE} 对要约 {per_pair * MAX_PAIRS_PER_NOTE:.1f} 秒；"
          f"线上打分的时限是 {DEFAULT_SCORE_LIMIT_S:g} 秒（不含加载）")
    if over:
        print(f"不通过：{over}/{len(rows)} 对的分数差超过容差，最大差 {worst:.6g}")
        return 1
    print(f"通过：{len(rows)} 对全部在容差内，最大差 {worst:.6g}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
