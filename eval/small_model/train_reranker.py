"""M4b: fine-tune a reranker with a three-class head, then score the bundle's pairs.

Runs on the author's Mac (normally through ``scripts/small_model_train.sh``)::

    python eval/small_model/train_reranker.py smoke [--bundle <bundle.tar.gz>] [options]
    python eval/small_model/train_reranker.py train --bundle <bundle.tar.gz> [options]

Model: ``BAAI/bge-reranker-v2-m3`` (an ``XLMRobertaForSequenceClassification``
whose head outputs one score) loaded with a three-class head --
``id2label``/``label2id`` for none/link/handover plus
``ignore_mismatched_sizes=True``: the head's dense layer keeps the reranker's
weights, its output layer (1 x 1024 in the checkpoint) is re-initialised as
3 x 1024. Every weight is trained (no frozen layers), with class-weighted
cross-entropy (weight of class c = n / (3 * n_c), counted on the training part).

``train``: holds out whole new notes (``group``) for validation, chosen by the
seed; trains ``--epochs`` epochs; after each, scores the validation part and
keeps the epoch with the lowest validation loss (the same weighted loss) in
``model/``; then writes raw scores (logits, not probabilities: calibration is
done on the dev machine) for the validation part and for every
``predict-<NAME>.jsonl`` in the bundle. Output goes to
``<out-dir>/<run-id>.partial/`` and is renamed to ``<out-dir>/<run-id>/`` only
when everything is written, so a directory without ``.partial`` is always a
finished run.

``smoke``: needs no bundle. Loads the real base model (downloading it the first
time), runs ``--smoke-steps`` training steps at each of ``--max-lengths`` on
made-up pairs padded to that length, and prints the device, every step's time
and the memory in use. With ``--bundle`` it also checks the bundle, counts its
pairs' token lengths and prints how long the full run would take at that speed.
It writes ``<out-dir>/smoke-<run-id>.json`` (numbers only).

Exit codes: 0 done; 1 unexpected error; 2 a bad argument or bundle; 3 out of
memory; 4 the base model could not be loaded (download, network, disk).

The pure helpers (split, class weights, macro F1, schedule, made-up pairs,
estimates) do not import torch, so the backend's tests can run them; torch and
transformers are imported inside the functions that need them.
"""
from __future__ import annotations

import os

# Before torch is imported: run the few operators MPS lacks on the CPU instead of
# failing (transformers' Apple-silicon guide). The shell wrapper sets it too.
os.environ.setdefault("PYTORCH_ENABLE_MPS_FALLBACK", "1")
os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")

import argparse  # noqa: E402
from datetime import datetime  # noqa: E402
import gc  # noqa: E402
import json  # noqa: E402
import math  # noqa: E402
from pathlib import Path  # noqa: E402
import platform  # noqa: E402
import random  # noqa: E402
import shutil  # noqa: E402
import statistics  # noqa: E402
import sys  # noqa: E402
import time  # noqa: E402
from typing import Any  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))
from bundle import (  # noqa: E402
    LABEL_NAMES,
    TRAIN_NAME,
    BundleError,
    predict_sets_of,
    read_bundle,
    sha256_file,
)

ROOT_DIR = Path(__file__).resolve().parents[2]
DEFAULT_BASE_MODEL = "BAAI/bge-reranker-v2-m3"
DEFAULT_OUT_DIR = ROOT_DIR / "data" / "private" / "m4" / "out"
N_CLASSES = len(LABEL_NAMES)
# Pad every batch to a multiple of this: MPS keeps one compiled kernel per tensor
# shape and never evicts them, so fewer shapes means less memory (transformers'
# Apple-silicon guide, "Limit graph cache growth").
PAD_MULTIPLE = 64
# Before tokenizing, each side is cut to max_length * this many characters. When
# the tokenizer truncates a pair it also builds every combination of the two
# sides' overflow pieces, so its cost grows with (side length / max_length)^2;
# a 17,000-character section made that seconds per pair. The cut must never
# remove text that would have been kept: a side keeps at most max_length tokens,
# so it is safe while a token averages under this many characters. Chinese runs
# about one character per token and English about four with XLM-R's
# sentencepiece vocabulary; 8 leaves twice the English figure as margin.
CHARS_PER_TOKEN_CAP = 8
VAL_NAME = "val"

EXIT_ERROR, EXIT_INPUT, EXIT_OOM, EXIT_LOAD = 1, 2, 3, 4


class InputError(Exception):
    """A bad argument or input; exit 2 with this message."""


class ModelLoadError(Exception):
    """The base model could not be loaded; exit 4 with this message."""


def say(message: str = "") -> None:
    print(message, flush=True)


# ---------------------------------------------------------------- pure helpers (no torch)


def split_by_group(
    rows: list[dict[str, Any]], val_fraction: float, seed: int
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Hold out whole groups (new notes) for validation, chosen by ``seed``.

    The groups are sorted, shuffled with ``random.Random(seed)`` and the first
    ``round(n_groups * val_fraction)`` (at least 1, at most n_groups - 1) go to
    validation, so the split depends on the set of groups and the seed only,
    not on the rows' order. Rows keep their order within each part.
    """
    if not 0 < val_fraction < 1:
        raise InputError(f"--val-fraction 要在 0 和 1 之间（不含两端），收到 {val_fraction}")
    groups = sorted({row["group"] for row in rows})
    if len(groups) < 2:
        raise InputError("训练数据里少于 2 篇新笔记，没法按笔记留出验证集")
    n_val = min(max(1, round(len(groups) * val_fraction)), len(groups) - 1)
    shuffled = list(groups)
    random.Random(seed).shuffle(shuffled)
    val_groups = set(shuffled[:n_val])
    train = [row for row in rows if row["group"] not in val_groups]
    val = [row for row in rows if row["group"] in val_groups]
    return train, val


def class_counts(labels: list[int]) -> list[int]:
    counts = [0] * N_CLASSES
    for label in labels:
        counts[label] += 1
    return counts


def class_weights(labels: list[int]) -> list[float]:
    """Weight of class c = n / (n_classes * n_c) ("balanced"); every class must occur."""
    counts = class_counts(labels)
    missing = [LABEL_NAMES[index] for index, count in enumerate(counts) if count == 0]
    if missing:
        raise InputError(f"训练部分里没有这些类别的样本：{', '.join(missing)}；没法训练三类的头")
    total = len(labels)
    return [total / (N_CLASSES * count) for count in counts]


def macro_f1(y_true: list[int], y_pred: list[int]) -> float:
    """Mean F1 over the classes that occur in ``y_true`` or ``y_pred``.

    F1 of a class is 2tp / (2tp + fp + fn) (0 when it is predicted or present
    but never right). A class absent from both lists is left out of the mean.
    """
    scores = []
    for cls in range(N_CLASSES):
        tp = sum(1 for t, p in zip(y_true, y_pred) if t == cls and p == cls)
        fp = sum(1 for t, p in zip(y_true, y_pred) if t != cls and p == cls)
        fn = sum(1 for t, p in zip(y_true, y_pred) if t == cls and p != cls)
        if tp + fp + fn:
            scores.append(2 * tp / (2 * tp + fp + fn))
    return sum(scores) / len(scores) if scores else 0.0


def lr_factor(step: int, warmup_steps: int, total_steps: int) -> float:
    """Linear warmup from 0, then linear decay to 0 (the usual fine-tuning schedule)."""
    if step < warmup_steps:
        return step / max(1, warmup_steps)
    return max(0.0, (total_steps - step) / max(1, total_steps - warmup_steps))


def optimizer_steps_per_epoch(n_rows: int, batch_size: int, grad_accum: int) -> int:
    return math.ceil(math.ceil(n_rows / batch_size) / grad_accum)


_SMOKE_TOPICS = (
    "手冲咖啡的水温", "番茄育苗的光照", "自行车链条的保养", "家庭记账的分类",
    "跑步配速的记录", "旧书修补的胶水", "阳台花盆的排水", "面包发酵的时间",
)


def smoke_rows(n_groups: int = 16, pairs_per_group: int = 3, repeat: int = 60) -> list[dict[str, Any]]:
    """Made-up training rows for the smoke run (no real note anywhere).

    With the default ``repeat`` each side is long enough (about 2,000
    characters) to fill 1,024 tokens; the labels cycle none / link / handover so
    every class occurs.
    """
    rows = []
    for group in range(n_groups):
        for index in range(pairs_per_group):
            topic_a = _SMOKE_TOPICS[(group + index) % len(_SMOKE_TOPICS)]
            topic_b = _SMOKE_TOPICS[(group + 2 * index + 1) % len(_SMOKE_TOPICS)]
            body_a = "".join(f"（编造的冒烟数据）第{k}条：关于{topic_a}的一段示例记录，只用来测速度。" for k in range(repeat))
            body_b = "".join(f"（编造的冒烟数据）第{k}条：关于{topic_b}的另一段示例记录，内容是假的。" for k in range(repeat))
            rows.append({
                "pair_id": f"smoke-{group:02d}-{index}",
                "group": f"smoke-group-{group:02d}",
                "text_a": f"标题：编造的笔记{group}\n文件夹：示例\n小节：{topic_a}\n\n{body_a}",
                "text_b": f"标题：编造的笔记{group + 100}\n文件夹：示例\n小节：{topic_b}\n\n{body_b}",
                "label": (group * pairs_per_group + index) % N_CLASSES,
            })
    return rows


def estimate_seconds(
    *, n_train: int, n_val: int, n_predict: int, epochs: int, train_per_pair: float, predict_per_pair: float
) -> float:
    """Seconds for a full run at the measured per-pair speeds: every epoch trains
    on ``n_train`` pairs and scores the ``n_val`` validation pairs; at the end
    every predict set (``n_predict`` pairs in all) is scored once."""
    return epochs * (n_train * train_per_pair + n_val * predict_per_pair) + n_predict * predict_per_pair


def format_duration(seconds: float) -> str:
    if seconds < 90:
        return f"{seconds:.0f} 秒"
    if seconds < 5400:
        return f"{seconds / 60:.0f} 分钟"
    return f"{seconds / 3600:.1f} 小时"


def percentile(values: list[int], q: float) -> int:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(q * len(ordered)))]


# ---------------------------------------------------------------- torch helpers


def _torch():
    try:
        import torch
        import transformers  # noqa: F401 - fail here, with the same advice, if it is missing
    except ImportError as exc:
        raise InputError(
            f"缺依赖（{exc.name}）。请用 bash scripts/small_model_train.sh 来跑，它会建 .venv-train 并装好依赖。"
        ) from None
    return torch


def pick_device(requested: str):
    """Return ``(torch.device, one-line reason)``: MPS on Apple silicon, else CUDA, else CPU."""
    torch = _torch()
    mps_ok = torch.backends.mps.is_available()
    if requested == "mps" and not mps_ok:
        raise InputError("要求用 MPS，但这台机器上 MPS 不可用。" + _mps_hint())
    if requested == "cuda" and not torch.cuda.is_available():
        raise InputError("要求用 CUDA，但这台机器上没有可用的 CUDA 显卡")
    if requested != "auto":
        return torch.device(requested), f"按 --device {requested}"
    if mps_ok:
        return torch.device("mps"), "Apple 芯片的 MPS 可用"
    if torch.cuda.is_available():
        return torch.device("cuda"), "有 CUDA 显卡"
    reason = "没有 MPS 也没有 CUDA"
    if sys.platform == "darwin":
        reason += "。" + _mps_hint()
    return torch.device("cpu"), reason


def _mps_hint() -> str:
    torch = _torch()
    if sys.platform != "darwin":
        return "MPS 只在 Mac 上有。"
    if not torch.backends.mps.is_built():
        return "装的 PyTorch 不带 MPS（可能是用 x86 版的 Python 装的）：删掉 .venv-train，用 Apple 芯片原生的 Python 重装。"
    return f"PyTorch 带了 MPS，但用不了：macOS 版本可能太旧（现在是 {platform.mac_ver()[0] or '未知'}；PyTorch 的 MPS 说明写的是 15.0 以上）。"


def sync(device) -> None:
    torch = _torch()
    if device.type == "mps":
        torch.mps.synchronize()
    elif device.type == "cuda":
        torch.cuda.synchronize()


def memory_report(device) -> dict[str, float | None]:
    """Memory in GB: what the device has allocated now, and the limit it reports."""
    torch = _torch()
    gb = 1024 ** 3
    if device.type == "mps":
        return {
            "allocated_gb": round(torch.mps.current_allocated_memory() / gb, 2),
            "driver_allocated_gb": round(torch.mps.driver_allocated_memory() / gb, 2),
            "recommended_max_gb": round(torch.mps.recommended_max_memory() / gb, 2),
        }
    if device.type == "cuda":
        return {
            "allocated_gb": round(torch.cuda.max_memory_allocated() / gb, 2),
            "driver_allocated_gb": None,
            "recommended_max_gb": round(torch.cuda.get_device_properties(device).total_memory / gb, 2),
        }
    import resource

    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    peak_bytes = peak if sys.platform == "darwin" else peak * 1024  # bytes on macOS, KiB on Linux
    return {"allocated_gb": round(peak_bytes / gb, 2), "driver_allocated_gb": None, "recommended_max_gb": None}


def is_oom(exc: BaseException) -> bool:
    torch = _torch()
    return isinstance(exc, torch.OutOfMemoryError) or "out of memory" in str(exc).lower()


def oom_hint(command: str, batch_size: int, grad_accum: int) -> str:
    smaller = max(1, batch_size // 2)
    if command == "smoke":
        first = f"批大小减半：--batch-size {smaller}（全量时再把 --grad-accum 加倍，等效批大小不变）"
        last = "只量 512：--max-lengths 512（长的章节会被截得更多）"
    else:
        first = f"批大小减半、梯度累积加倍（等效批大小不变）：--batch-size {smaller} --grad-accum {grad_accum * 2}"
        last = "最大长度改成 512：--max-length 512（长的章节会被截得更多）"
    return (
        "内存不够。按顺序试，每次在原命令后面加：\n"
        f"  1. {first}\n"
        "  2. --activation-checkpointing（省激活值的内存，慢约三成）\n"
        f"  3. {last}\n"
        "  同时关掉其他占内存的程序。"
    )


def base_model_revision(base_model: str) -> str | None:
    """The commit of a hub model in the local cache (``None`` for a local directory or if unknown)."""
    if Path(base_model).is_dir():
        return None
    try:
        from huggingface_hub import try_to_load_from_cache

        cached = try_to_load_from_cache(base_model, "config.json")
        if isinstance(cached, str) and "/snapshots/" in cached:
            return cached.split("/snapshots/")[1].split("/")[0]
    except Exception:  # noqa: BLE001 - provenance only, never fatal
        return None
    return None


def load_model(base_model: str, device, *, activation_checkpointing: bool = False):
    """Load the tokenizer and the model with a three-class head, on ``device``, in float32."""
    torch = _torch()
    from transformers import AutoModelForSequenceClassification, AutoTokenizer

    is_local = Path(base_model).is_dir()
    if not is_local:
        endpoint = os.environ.get("HF_ENDPOINT") or "https://huggingface.co（默认）"
        say(f"加载基座 {base_model}（下载地址 {endpoint}；第一次要下载约 2.3 GB，之后用缓存）...")
    started = time.monotonic()
    try:
        tokenizer = AutoTokenizer.from_pretrained(base_model)
        model = AutoModelForSequenceClassification.from_pretrained(
            base_model,
            id2label=dict(enumerate(LABEL_NAMES)),
            label2id={name: index for index, name in enumerate(LABEL_NAMES)},
            ignore_mismatched_sizes=True,
            dtype=torch.float32,
        )
    except Exception as exc:  # noqa: BLE001 - every loading failure gets the same advice
        if is_oom(exc):
            raise
        first_line = (str(exc).strip().splitlines() or [""])[0][:300]
        raise ModelLoadError(
            f"加载基座模型失败：{type(exc).__name__}: {first_line}\n"
            "常见原因和办法：\n"
            "  - 连不上 HuggingFace：换镜像再跑，例如 HF_ENDPOINT=https://hf-mirror.com bash scripts/small_model_train.sh smoke\n"
            "  - 下载中断：直接重跑同一条命令，已下载的部分会接着用\n"
            "  - 磁盘不够：模型约 2.3 GB，放在 ~/.cache/huggingface/（可以用 HF_HOME 换位置）"
        ) from None
    if model.config.num_labels != N_CLASSES:
        raise ModelLoadError(f"模型的输出类别数是 {model.config.num_labels}，不是 {N_CLASSES}")
    if activation_checkpointing:
        model.activation_checkpointing_enable()
    model.to(device)
    n_params = sum(parameter.numel() for parameter in model.parameters())
    say(f"  模型加载好了：{type(model).__name__}，{n_params / 1e6:.1f}M 个参数，用时 {time.monotonic() - started:.0f} 秒")
    return tokenizer, model


def char_limit(max_length: int) -> int:
    return max_length * CHARS_PER_TOKEN_CAP


def encode(tokenizer, rows: list[dict[str, Any]], max_length: int, device, *, pad_to_max: bool = False):
    """Tokenize ``(text_a, text_b)`` pairs; the longer side is cut first when the pair is too long.

    Each side is first cut to ``char_limit(max_length)`` characters (see
    ``CHARS_PER_TOKEN_CAP``); that never shortens what the tokenizer keeps.
    """
    limit = char_limit(max_length)
    batch = tokenizer(
        [row["text_a"][:limit] for row in rows],
        [row["text_b"][:limit] for row in rows],
        truncation="longest_first",
        max_length=max_length,
        padding="max_length" if pad_to_max else "longest",
        pad_to_multiple_of=None if pad_to_max else PAD_MULTIPLE,
        return_tensors="pt",
    )
    return {key: value.to(device) for key, value in batch.items()}


def build_optimizer(model, lr: float, weight_decay: float):
    torch = _torch()
    decay, no_decay = [], []
    for name, parameter in model.named_parameters():
        (no_decay if name.endswith("bias") or "LayerNorm" in name else decay).append(parameter)
    return torch.optim.AdamW(
        [{"params": decay, "weight_decay": weight_decay}, {"params": no_decay, "weight_decay": 0.0}], lr=lr
    )


def score_rows(model, tokenizer, rows: list[dict[str, Any]], max_length: int, batch_size: int, device) -> list[list[float]]:
    """Raw logits (one list of 3 per row, in row order)."""
    torch = _torch()
    model.eval()
    logits: list[list[float]] = []
    with torch.no_grad():
        for start in range(0, len(rows), batch_size):
            batch = encode(tokenizer, rows[start:start + batch_size], max_length, device)
            logits.extend(model(**batch).logits.float().cpu().tolist())
    return logits


def evaluate(logits: list[list[float]], labels: list[int], weights: list[float]) -> dict[str, float]:
    torch = _torch()
    import torch.nn.functional as F

    logit_tensor = torch.tensor(logits, dtype=torch.float32)
    label_tensor = torch.tensor(labels, dtype=torch.long)
    weighted = F.cross_entropy(logit_tensor, label_tensor, weight=torch.tensor(weights, dtype=torch.float32))
    plain = F.cross_entropy(logit_tensor, label_tensor)
    predicted = logit_tensor.argmax(dim=1).tolist()
    return {
        "val_loss": round(float(weighted), 6),
        "val_loss_unweighted": round(float(plain), 6),
        "val_macro_f1": round(macro_f1(labels, predicted), 6),
    }


def write_predictions(path: Path, rows: list[dict[str, Any]], logits: list[list[float]]) -> dict[str, Any]:
    lines = [
        json.dumps({"pair_id": row["pair_id"], "logits": [round(value, 6) for value in scores]}) + "\n"
        for row, scores in zip(rows, logits)
    ]
    path.write_text("".join(lines), encoding="utf-8")
    return {"rows": len(lines), "sha256": sha256_file(path)}


def versions() -> dict[str, str]:
    torch = _torch()
    import transformers

    return {
        "python": platform.python_version(),
        "torch": torch.__version__,
        "transformers": transformers.__version__,
        "platform": platform.platform(),
        "machine": platform.machine(),
    }


# ---------------------------------------------------------------- train


def cmd_train(args: argparse.Namespace) -> int:
    started = time.monotonic()
    manifest, files, manifest_sha256 = read_bundle(args.bundle)
    predict_sets = predict_sets_of(files)
    if VAL_NAME in predict_sets:
        raise InputError(f"训练包里有一个叫 {VAL_NAME} 的预测集合，和留出验证集的输出重名")
    train_rows, val_rows = split_by_group(files[TRAIN_NAME], args.val_fraction, args.seed)
    weights = class_weights([row["label"] for row in train_rows])

    run_id = args.run_id or datetime.now().strftime("%Y%m%d-%H%M%S")
    final_dir = args.out_dir / run_id
    work_dir = args.out_dir / f"{run_id}.partial"
    for path in (final_dir, work_dir):
        if path.exists():
            raise InputError(f"输出目录已存在：{path}；换一个 --run-id，或先挪走它")

    torch = _torch()
    random.seed(args.seed)
    torch.manual_seed(args.seed)
    device, reason = pick_device(args.device)
    say(f"设备：{device.type}（{reason}）")
    if device.type == "cpu" and sys.platform == "darwin":
        say("警告：在 Mac 上用 CPU 训练会非常慢（可能要几天）。先跑 smoke 看看为什么没用上 MPS。")
    say(
        f"训练 {len(train_rows)} 对 / 验证 {len(val_rows)} 对（按新笔记留出，种子 {args.seed}）；"
        f"预测集合：{', '.join(f'{name} {len(rows)} 对' for name, rows in predict_sets.items()) or '无'}"
    )
    say(f"类别权重（none/link/handover）：{', '.join(f'{weight:.3f}' for weight in weights)}")

    tokenizer, model = load_model(args.base_model, device, activation_checkpointing=args.activation_checkpointing)
    work_dir.mkdir(parents=True)
    optimizer = build_optimizer(model, args.lr, args.weight_decay)
    steps_per_epoch = optimizer_steps_per_epoch(len(train_rows), args.batch_size, args.grad_accum)
    total_steps = steps_per_epoch * args.epochs
    warmup_steps = int(total_steps * args.warmup_ratio)
    scheduler = torch.optim.lr_scheduler.LambdaLR(
        optimizer, lambda step: lr_factor(step, warmup_steps, total_steps)
    )
    loss_fn = torch.nn.CrossEntropyLoss(weight=torch.tensor(weights, dtype=torch.float32, device=device))
    val_labels = [row["label"] for row in val_rows]
    model_dir = work_dir / "model"

    epochs_log: list[dict[str, Any]] = []
    best: dict[str, Any] | None = None
    n_batches = math.ceil(len(train_rows) / args.batch_size)
    for epoch in range(1, args.epochs + 1):
        epoch_started = time.monotonic()
        model.train()
        order = list(range(len(train_rows)))
        random.Random(args.seed * 1000 + epoch).shuffle(order)
        losses: list[float] = []
        optimizer.zero_grad(set_to_none=True)
        for batch_index in range(n_batches):
            chunk = [train_rows[i] for i in order[batch_index * args.batch_size:(batch_index + 1) * args.batch_size]]
            batch = encode(tokenizer, chunk, args.max_length, device)
            labels = torch.tensor([row["label"] for row in chunk], dtype=torch.long, device=device)
            loss = loss_fn(model(**batch).logits.float(), labels)
            (loss / args.grad_accum).backward()
            losses.append(float(loss.detach()))
            if (batch_index + 1) % args.grad_accum == 0 or batch_index + 1 == n_batches:
                torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
                optimizer.step()
                scheduler.step()
                optimizer.zero_grad(set_to_none=True)
            done = batch_index + 1
            if done % args.log_every == 0 or done == n_batches:
                elapsed = time.monotonic() - epoch_started
                left = elapsed / done * (n_batches - done)
                say(
                    f"  第 {epoch}/{args.epochs} 轮  {done}/{n_batches} 批  "
                    f"平均损失 {sum(losses) / len(losses):.4f}  已用 {format_duration(elapsed)}  本轮还要约 {format_duration(left)}"
                )
        val_logits = score_rows(model, tokenizer, val_rows, args.max_length, args.eval_batch_size, device)
        metrics = evaluate(val_logits, val_labels, weights)
        entry = {
            "epoch": epoch,
            "train_loss": round(sum(losses) / len(losses), 6),
            **metrics,
            "seconds": round(time.monotonic() - epoch_started, 1),
        }
        epochs_log.append(entry)
        improved = best is None or metrics["val_loss"] < best["val_loss"]
        say(
            f"第 {epoch} 轮完成：训练损失 {entry['train_loss']:.4f}，验证损失 {metrics['val_loss']:.4f}，"
            f"验证宏平均 F1 {metrics['val_macro_f1']:.3f}，用时 {format_duration(entry['seconds'])}"
            + ("（目前最好，保存）" if improved else "")
        )
        if improved:
            best = {"epoch": epoch, "val_loss": metrics["val_loss"], "val_logits": val_logits}
            tmp_dir = work_dir / "model.tmp"
            if tmp_dir.exists():
                shutil.rmtree(tmp_dir)
            model.save_pretrained(tmp_dir)
            tokenizer.save_pretrained(tmp_dir)
            if model_dir.exists():
                shutil.rmtree(model_dir)
            tmp_dir.rename(model_dir)
    assert best is not None

    # Score the predict sets with the chosen epoch's weights.
    del optimizer, scheduler
    if best["epoch"] != args.epochs:
        del model
        gc.collect()
        if device.type == "mps":
            torch.mps.empty_cache()
        say(f"用第 {best['epoch']} 轮的模型做预测（从 model/ 重新加载）")
        tokenizer, model = load_model(str(model_dir), device)
    outputs = {f"predictions-{VAL_NAME}.jsonl": write_predictions(
        work_dir / f"predictions-{VAL_NAME}.jsonl", val_rows, best["val_logits"])}
    for name, rows in predict_sets.items():
        say(f"预测 {name}（{len(rows)} 对）...")
        logits = score_rows(model, tokenizer, rows, args.max_length, args.eval_batch_size, device)
        outputs[f"predictions-{name}.jsonl"] = write_predictions(work_dir / f"predictions-{name}.jsonl", rows, logits)

    train_counts = class_counts([row["label"] for row in train_rows])
    val_counts = class_counts(val_labels)
    log = {
        "kind": "m4-small-model-train-log",
        "run_id": run_id,
        "args": {key: str(value) if isinstance(value, Path) else value for key, value in vars(args).items()
                 if key != "func"},
        "seed": args.seed,
        "device": device.type,
        "versions": versions(),
        "base_model": args.base_model,
        "base_model_revision": base_model_revision(args.base_model),
        "label_names": list(LABEL_NAMES),
        "bundle": {
            "sha256": sha256_file(args.bundle),
            "manifest_sha256": manifest_sha256,
            "bundle_format": manifest["bundle_format"],
            "text_template": manifest["text_template"],
        },
        "data": {
            "train_rows": len(train_rows),
            "val_rows": len(val_rows),
            "train_groups": len({row["group"] for row in train_rows}),
            "val_groups": len({row["group"] for row in val_rows}),
            "train_class_counts": dict(zip(LABEL_NAMES, train_counts)),
            "val_class_counts": dict(zip(LABEL_NAMES, val_counts)),
            "predict_rows": {name: len(rows) for name, rows in predict_sets.items()},
        },
        "class_weights": [round(weight, 6) for weight in weights],
        "optimizer_steps": total_steps,
        "warmup_steps": warmup_steps,
        "char_cut": {"chars_per_token": CHARS_PER_TOKEN_CAP, "chars_per_side": char_limit(args.max_length)},
        "epochs": epochs_log,
        "best_epoch": best["epoch"],
        "outputs": outputs,
        "seconds_total": round(time.monotonic() - started, 1),
    }
    (work_dir / "train_log.json").write_text(json.dumps(log, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    work_dir.rename(final_dir)

    say("")
    say(f"完成，用时 {format_duration(log['seconds_total'])}，选了第 {best['epoch']} 轮。")
    say("要拷回开发机的文件（都不含笔记正文），拷到开发机仓库的同一个位置：")
    say(f"  {final_dir / 'train_log.json'}")
    for name in outputs:
        say(f"  {final_dir / name}")
    say(f"模型在 {final_dir / 'model'}：只留在这台电脑上，不要上传、不要提交、不要拷走。")
    return 0


# ---------------------------------------------------------------- smoke


def _measure_length(args, model, tokenizer, optimizer, loss_fn, rows, max_length, device) -> dict[str, Any]:  # noqa: ANN001
    """Smoke: time ``args.smoke_steps`` training steps and a few scoring passes at one padded length."""
    torch = _torch()
    warmup = 2  # the first steps compile kernels; leave them out of the median
    model.train()
    step_seconds = []
    for step in range(args.smoke_steps):
        chunk = [rows[(step * args.batch_size + i) % len(rows)] for i in range(args.batch_size)]
        batch = encode(tokenizer, chunk, max_length, device, pad_to_max=True)
        if batch["input_ids"].shape[1] != max_length:
            raise InputError(f"补齐后的长度是 {batch['input_ids'].shape[1]}，不是 {max_length}")
        labels = torch.tensor([row["label"] for row in chunk], dtype=torch.long, device=device)
        sync(device)
        step_started = time.monotonic()
        loss = loss_fn(model(**batch).logits.float(), labels)
        loss.backward()
        torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
        optimizer.step()
        optimizer.zero_grad(set_to_none=True)
        sync(device)
        seconds = time.monotonic() - step_started
        step_seconds.append(seconds)
        say(f"  第 {step + 1:>3} 步  {seconds:6.2f} 秒  损失 {float(loss.detach()):.4f}")
    timed = step_seconds[warmup:] if len(step_seconds) > warmup else step_seconds
    train_per_pair = statistics.median(timed) / args.batch_size
    model.eval()
    predict_seconds = []
    with torch.no_grad():
        chunk = [rows[i % len(rows)] for i in range(args.eval_batch_size)]
        batch = encode(tokenizer, chunk, max_length, device, pad_to_max=True)
        for _ in range(3):
            sync(device)
            predict_started = time.monotonic()
            logits = model(**batch).logits
            sync(device)
            predict_seconds.append(time.monotonic() - predict_started)
        if tuple(logits.shape) != (args.eval_batch_size, N_CLASSES):
            raise InputError(f"预测输出的形状是 {tuple(logits.shape)}，不是 ({args.eval_batch_size}, {N_CLASSES})")
    predict_per_pair = min(predict_seconds) / args.eval_batch_size
    memory = memory_report(device)
    entry: dict[str, Any] = {
        "step_seconds": [round(value, 3) for value in step_seconds],
        "train_seconds_per_pair": round(train_per_pair, 4),
        "predict_seconds_per_pair": round(predict_per_pair, 4),
        "memory": memory,
    }
    say(f"  训练每对约 {train_per_pair:.2f} 秒（中位数，去掉前 {warmup} 步），预测每对约 {predict_per_pair:.3f} 秒")
    say(f"  内存（GB）：{memory}")
    return entry


def cmd_smoke(args: argparse.Namespace) -> int:
    try:
        max_lengths = sorted({int(value) for value in args.max_lengths.split(",") if value.strip()})
    except ValueError:
        raise InputError(f"--max-lengths 要写成逗号分隔的整数，例如 512,1024；收到 {args.max_lengths}") from None
    if not max_lengths or min(max_lengths) < 16:
        raise InputError(f"--max-lengths 至少给一个不小于 16 的长度；收到 {args.max_lengths}")

    bundle_info = None
    if args.bundle is not None:
        manifest, files, manifest_sha256 = read_bundle(args.bundle)
        train_rows, val_rows = split_by_group(files[TRAIN_NAME], args.val_fraction, args.seed)
        class_weights([row["label"] for row in train_rows])
        predict_sets = predict_sets_of(files)
        bundle_info = {
            "manifest_sha256": manifest_sha256,
            "train_rows": len(train_rows),
            "val_rows": len(val_rows),
            "predict_rows": sum(len(rows) for rows in predict_sets.values()),
            "train_class_counts": manifest["train_class_counts"],
        }
        say(
            f"训练包检查通过：训练 {len(train_rows)} 对 / 验证 {len(val_rows)} 对 / 要预测 {bundle_info['predict_rows']} 对；"
            f"类别 {manifest['train_class_counts']}"
        )

    torch = _torch()
    report: dict[str, Any] = {"kind": "m4-small-model-smoke", "versions": versions()}
    say(f"Python {report['versions']['python']}，PyTorch {report['versions']['torch']}，"
        f"transformers {report['versions']['transformers']}，{report['versions']['platform']}")
    random.seed(args.seed)
    torch.manual_seed(args.seed)
    device, reason = pick_device(args.device)
    say(f"设备：{device.type}（{reason}）")
    if device.type == "cpu" and sys.platform == "darwin":
        say("警告：这台 Mac 没用上 MPS，下面的速度是 CPU 的，全量训练会非常慢。")
    report["device"] = device.type
    report["device_reason"] = reason
    tokenizer, model = load_model(args.base_model, device, activation_checkpointing=args.activation_checkpointing)
    report["base_model"] = args.base_model
    report["base_model_revision"] = base_model_revision(args.base_model)

    rows = smoke_rows()
    weights = class_weights([row["label"] for row in rows])
    loss_fn = torch.nn.CrossEntropyLoss(weight=torch.tensor(weights, dtype=torch.float32, device=device))
    optimizer = build_optimizer(model, args.lr, args.weight_decay)
    report["batch_size"] = args.batch_size
    report["char_cut_chars_per_token"] = CHARS_PER_TOKEN_CAP
    report["activation_checkpointing"] = args.activation_checkpointing
    report["lengths"] = {}
    out_of_memory = False
    for max_length in max_lengths:
        say(f"\n--- 最大长度 {max_length}，批大小 {args.batch_size}，{args.smoke_steps} 步（每批都补满到 {max_length}）---")
        try:
            entry = _measure_length(args, model, tokenizer, optimizer, loss_fn, rows, max_length, device)
        except RuntimeError as exc:
            if not is_oom(exc):
                raise
            out_of_memory = True
            first_line = (str(exc).strip().splitlines() or [""])[0][:300]
            report["lengths"][str(max_length)] = {"oom": True, "error": first_line}
            say(f"  内存不够（{first_line}）；更长的不再量。")
            optimizer.zero_grad(set_to_none=True)
            if device.type == "mps":
                torch.mps.empty_cache()
            break
        report["lengths"][str(max_length)] = entry

    if bundle_info is not None:
        say("\n--- 训练包里章节对的长度（分词后，两段加起来）---")
        lengths = [
            len(ids) for ids in tokenizer(
                [row["text_a"] for row in files[TRAIN_NAME]], [row["text_b"] for row in files[TRAIN_NAME]],
                truncation=False,
            )["input_ids"]
        ]
        bundle_info["token_lengths"] = {
            "median": int(statistics.median(lengths)),
            "p90": percentile(lengths, 0.9),
            "max": max(lengths),
            **{f"share_over_{length}": round(sum(1 for n in lengths if n > length) / len(lengths), 4)
               for length in max_lengths},
        }
        say(f"  中位数 {bundle_info['token_lengths']['median']}，90% 分位 {bundle_info['token_lengths']['p90']}，"
            f"最长 {bundle_info['token_lengths']['max']}")
        bundle_info["estimates"] = {}
        for max_length in max_lengths:
            entry = report["lengths"].get(str(max_length), {"oom": True})
            if entry.get("oom"):
                continue
            upper = estimate_seconds(
                n_train=bundle_info["train_rows"], n_val=bundle_info["val_rows"],
                n_predict=bundle_info["predict_rows"], epochs=args.epochs,
                train_per_pair=entry["train_seconds_per_pair"], predict_per_pair=entry["predict_seconds_per_pair"],
            )
            # Batches are padded to their longest pair, not to max_length: scale by the
            # mean length after truncation for a rough figure (attention's quadratic part ignored).
            fill = statistics.mean(min(n, max_length) for n in lengths) / max_length
            share = bundle_info["token_lengths"][f"share_over_{max_length}"]
            bundle_info["estimates"][str(max_length)] = {"upper_seconds": round(upper), "rough_seconds": round(upper * fill)}
            say(
                f"  最大长度 {max_length}：{share:.0%} 的对会被截断；按这个速度，全量（{args.epochs} 轮）"
                f"最多约 {format_duration(upper)}，按实际长度粗估约 {format_duration(upper * fill)}"
            )
        report["bundle"] = bundle_info

    run_id = args.run_id or datetime.now().strftime("%Y%m%d-%H%M%S")
    args.out_dir.mkdir(parents=True, exist_ok=True)
    out_path = args.out_dir / f"smoke-{run_id}.json"
    if out_path.exists():
        raise InputError(f"输出文件已存在：{out_path}")
    out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if out_of_memory:
        print(f"\n{oom_hint('smoke', args.batch_size, 1)}", file=sys.stderr)
        say(f"冒烟没有全部通过（内存不够）。量到的数字在 {out_path}，连同上面的输出一起拷回开发机。")
        return EXIT_OOM
    say(f"\n冒烟通过。结果（只有数字）在 {out_path}，可以拷回开发机。")
    return 0


# ---------------------------------------------------------------- CLI


def positive_int(text: str) -> int:
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError(f"要是正整数，收到 {text}")
    return value


def _build_arg_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--base-model", default=DEFAULT_BASE_MODEL,
                        help=f"基座：HuggingFace 上的名字或本地目录（默认 {DEFAULT_BASE_MODEL}）")
    common.add_argument("--device", choices=("auto", "mps", "cuda", "cpu"), default="auto",
                        help="auto：有 MPS 用 MPS，否则 CUDA，否则 CPU（默认 auto）")
    common.add_argument("--batch-size", type=positive_int, default=2, help="每批几对（默认 2）")
    common.add_argument("--eval-batch-size", type=positive_int, default=8, help="预测时每批几对（默认 8）")
    common.add_argument("--epochs", type=positive_int, default=3, help="训练几轮（默认 3）")
    common.add_argument("--lr", type=float, default=2e-5, help="学习率（默认 2e-5）")
    common.add_argument("--weight-decay", type=float, default=0.01, help="权重衰减（默认 0.01）")
    common.add_argument("--val-fraction", type=float, default=0.1, help="按新笔记留出做验证的比例（默认 0.1）")
    common.add_argument("--seed", type=int, default=42, help="随机种子（默认 42）")
    common.add_argument("--activation-checkpointing", action="store_true",
                        help="省内存：反向传播时重算激活值（慢约三成）")
    common.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR, help=f"输出目录（默认 {DEFAULT_OUT_DIR}）")
    common.add_argument("--run-id", default=None, help="运行编号（默认当前时间，如 20261214-153000）")

    parser = argparse.ArgumentParser(description="M4 小模型：在重排模型上加三类的头整体微调，再给训练包里的章节对打分。")
    sub = parser.add_subparsers(dest="command", required=True, metavar="{smoke,train}")
    smoke = sub.add_parser("smoke", parents=[common], help="几分钟的冒烟：确认下载、设备、内存，量速度")
    smoke.add_argument("--bundle", type=Path, default=None, help="给了训练包就检查它，并估计全量要多久")
    smoke.add_argument("--max-lengths", default="512,1024", help="要量的最大长度，逗号分隔（默认 512,1024）")
    smoke.add_argument("--smoke-steps", type=positive_int, default=20, help="每个长度跑几步（默认 20）")
    smoke.set_defaults(func=cmd_smoke)
    train = sub.add_parser("train", parents=[common], help="全量训练，然后预测")
    train.add_argument("--bundle", type=Path, required=True, help="训练包（.tar.gz）")
    train.add_argument("--max-length", type=positive_int, default=1024, help="最大长度（默认 1024）")
    train.add_argument("--grad-accum", type=positive_int, default=8, help="梯度累积几批更新一次（默认 8）")
    train.add_argument("--warmup-ratio", type=float, default=0.1, help="学习率预热占总步数的比例（默认 0.1）")
    train.add_argument("--log-every", type=positive_int, default=20, help="每多少批打印一次进度（默认 20）")
    train.set_defaults(func=cmd_train)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_arg_parser().parse_args(argv)
    try:
        return args.func(args)
    except (BundleError, InputError) as exc:
        print(f"\n出错了：{exc}", file=sys.stderr)
        return EXIT_INPUT
    except ModelLoadError as exc:
        print(f"\n{exc}", file=sys.stderr)
        return EXIT_LOAD
    except KeyboardInterrupt:
        print("\n被中断了。没写完的输出目录名字以 .partial 结尾，可以删掉。", file=sys.stderr)
        return EXIT_ERROR
    except RuntimeError as exc:
        if "torch" in sys.modules and is_oom(exc):
            print(f"\n{oom_hint(args.command, args.batch_size, getattr(args, 'grad_accum', 1))}", file=sys.stderr)
            print(f"（原始报错：{str(exc).strip().splitlines()[0][:300]}）", file=sys.stderr)
            return EXIT_OOM
        raise


if __name__ == "__main__":
    sys.exit(main())
