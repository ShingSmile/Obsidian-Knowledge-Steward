"""E0b 账本画像：给一份或几份账本，出单次模型调用的画像（只读，只打印计数和数字）。

    backend/.venv/bin/python eval/relations/ledger_profile.py --ledger <文件或目录>… [--prices eval/relations/prices.json]

目录就递归找里面所有的 `ledger.jsonl`；chat 行读完后按 `call_id` 去重（只留第一次出现的），所有统计在去重后的行上做；同一个文件被重复给到（比如文件和它所在的目录都给了）只读一次。只看
`kind == "chat"` 的行。不打印笔记的路径、标题、正文；失败的 `error` 原文也不打印，只打印归类后的计数。

口径（E0b 卡“任务方案”第 1 节）：

1. 调用数：成功、失败；失败按 `error` 归大类（HTTP 状态码、超时、连接断开、其他），429 另起一行；带 `truncated`
   标记的成功调用数，和它们的耗时占全部成功调用耗时的比例。
2. 耗时：成功调用的中位数、第 95 百分位、最大值，都用最近秩（排序后取第 ceil(p × n) 个，从 1 数，同
   `eval/writeback/usage_report.py::nearest_rank`）；整体一行，再按 `system/prompt_version` 各一行。
3. 耗时和输出长度：成功调用上做一元线性拟合 `耗时（秒） = a + b × 输出 token ÷ 1000`，报 a、b、R²、样本数；再按
   “缓存命中的输入 ÷ 输入”不低于 0.8 / 低于 0.8 分两组各拟合一遍。
4. 推理占输出：有 `reasoning_tokens` 的成功调用里，推理 token 之和 ÷ 输出 token 之和（分母只含这些行）；报有这个
   字段和没有的行数（老账本没有，不当 0）。
5. 钱花在哪：输出、没命中缓存的输入、命中缓存的输入各占费用的比例；没有价格的调用单列个数，不按 0 算。
6. 每秒输出 token：成功调用的 `output_tokens ÷ 耗时（秒）` 的中位数（最近秩），按开始时间落在高峰 / 空闲分两行。
7. 服务方返回的模型名和版本指纹：各出现多少次（成功调用里统计）；老账本没有的单列。

卡里没写、这里补定的：
- 失败原因归类按 `error` 文本：含 `HTTP Error <三位数>` 的归 HTTP（再按状态码分列，429 另起一行）；含 `timed out` /
  `TimeoutError` 的归超时；含 `IncompleteRead`、`RemoteDisconnected`、`Remote end closed`、`Connection reset`、
  `Connection aborted`、`BadStatusLine`、`Broken pipe` 的归连接断开；其余（含没有 error 文本的）归其他。
- 拟合不成立（样本少于 2 个，或输出长度全相同）时写“无法拟合”；耗时全相同时 R² 无定义，写“无定义”。
- “缓存命中率”的分组里，输入 token 为 0 的行没有比值，不进两组，单独报个数。
- 每秒输出 token 里，耗时不大于 0 或输出 token 不大于 0 的成功调用（比如没拿到用量的）没有速率，不进样本，报个数。
- 开始时间没带时区的按 UTC 处理。高峰规则抄自 `.handover/tools/offpeak_run.py::is_peak`，去掉那 2 分钟余量：
  北京时间周一到周五 9:00–12:00、14:00–18:00，起点含、终点不含（不看法定节假日，同 prices.json 的说明）。
- 费用的“有价格”以 `ledger.cost_of` 是否给出数为准；各部分的算法就是 `cost_of` 的三项拆开。失败的调用也进费用
  （它们一般没有 token，贡献是 0，但算有价格的调用）。
- 判断缓存命中的行（E4a 起，带 `cache_hit` 标记：没有发请求，耗时接近 0、token 是 0）不进上面任何一项（调用数、耗时、
  拟合、推理、费用、速率、模型名）——它们会把耗时的分布拉歪（E4b1）。去重之后单独报一行有多少条；没有这种行时输出和以前
  逐字节相同。
"""
from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
import re
import sys

ROOT_DIR = Path(__file__).resolve().parents[2]
BACKEND_DIR = ROOT_DIR / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.relations.contracts import UsageRecord  # noqa: E402
from app.relations.judge_cache import CACHE_HIT_FLAG  # noqa: E402
from app.relations.ledger import Ledger, cost_of, load_prices  # noqa: E402

DEFAULT_PRICES = ROOT_DIR / "eval" / "relations" / "prices.json"
LEDGER_NAME = "ledger.jsonl"
CACHE_SPLIT = 0.8  # 缓存命中的输入 ÷ 输入 的分组线
BEIJING = timezone(timedelta(hours=8))
PEAK = ((9, 12), (14, 18))  # 北京时间周一到周五的高峰小时段（起点含、终点不含）

_HTTP_RE = re.compile(r"HTTP Error (\d{3})")
_TIMEOUT_MARKERS = ("timed out", "TimeoutError")
_DISCONNECT_MARKERS = (
    "IncompleteRead",
    "RemoteDisconnected",
    "Remote end closed",
    "Connection reset",
    "Connection aborted",
    "BadStatusLine",
    "Broken pipe",
)


def nearest_rank(sorted_values: list[float], percent: int) -> float:
    """最近秩分位数：排好序的值里第 ceil(percent / 100 × n) 个（从 1 数，至少第 1 个）。整数算 ceil，避免浮点误差。"""
    n = len(sorted_values)
    if n == 0:
        raise ValueError("nearest_rank needs at least one value")
    rank = max(1, -(-percent * n // 100))
    return sorted_values[rank - 1]


def is_peak(moment: datetime) -> bool:
    """北京时间周一到周五 9:00–12:00、14:00–18:00 为高峰（起点含、终点不含，无余量）。"""
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    local = moment.astimezone(BEIJING)
    if local.weekday() >= 5:
        return False
    return any(start <= local.hour < end for start, end in PEAK)


def classify_failure(error: str | None) -> tuple[str, str | None]:
    """失败文本 -> (大类, 子类)。大类：http / timeout / disconnect / other；http 的子类是三位状态码。"""
    text = error or ""
    match = _HTTP_RE.search(text)
    if match:
        return "http", match.group(1)
    if any(marker in text for marker in _TIMEOUT_MARKERS):
        return "timeout", None
    if any(marker in text for marker in _DISCONNECT_MARKERS):
        return "disconnect", None
    return "other", None


@dataclass(frozen=True)
class Fit:
    a: float
    b: float
    r2: float | None  # 耗时全相同时无定义
    n: int


def fit_line(points: list[tuple[float, float]]) -> Fit | None:
    """最小二乘 y = a + b x。样本少于 2 个或 x 全相同返回 None。"""
    n = len(points)
    if n < 2:
        return None
    mean_x = sum(x for x, _ in points) / n
    mean_y = sum(y for _, y in points) / n
    sxx = sum((x - mean_x) ** 2 for x, _ in points)
    if sxx == 0:
        return None
    sxy = sum((x - mean_x) * (y - mean_y) for x, y in points)
    syy = sum((y - mean_y) ** 2 for _, y in points)
    b = sxy / sxx
    a = mean_y - b * mean_x
    r2 = None if syy == 0 else (sxy * sxy) / (sxx * syy)
    return Fit(a=a, b=b, r2=r2, n=n)


def dedupe_by_call_id(records: list[UsageRecord]) -> tuple[list[UsageRecord], int]:
    """chat 行按 call_id 去重：同一个 call_id 只留第一次出现的（按给进来的账本顺序、文件里的行序）。

    查证的运行会把上游那次判断的账本行原样抄进自己的账本，几份账本一起给进来会数重。call_id 为空串的行
    （契约里 call_id 必填，但允许空串）不参与去重、照常计入。返回 (去重后的 chat 行, 去掉的重复行数)。
    """
    seen: set[str] = set()
    kept: list[UsageRecord] = []
    for record in records:
        if record.kind != "chat":
            continue
        if record.call_id:
            if record.call_id in seen:
                continue
            seen.add(record.call_id)
        kept.append(record)
    chat_count = sum(1 for record in records if record.kind == "chat")
    return kept, chat_count - len(kept)


def find_ledgers(paths: list[Path]) -> list[Path]:
    """文件原样收下；目录递归找 ledger.jsonl。按解析后的路径去重，保持稳定顺序。"""
    found: dict[Path, None] = {}
    for path in paths:
        if path.is_dir():
            for item in sorted(path.rglob(LEDGER_NAME)):
                found[item.resolve()] = None
        elif path.is_file():
            found[path.resolve()] = None
        else:
            raise FileNotFoundError(f"找不到账本或目录: {path}")
    return list(found)


def _latency_stats(latencies_s: list[float]) -> dict[str, float] | None:
    if not latencies_s:
        return None
    ordered = sorted(latencies_s)
    return {
        "n": len(ordered),
        "median": nearest_rank(ordered, 50),
        "p95": nearest_rank(ordered, 95),
        "max": ordered[-1],
    }


def profile(records: list[UsageRecord], prices: dict[str, object]) -> dict[str, object]:
    """把 chat 行算成画像（纯函数，不读文件、不打印）。判断缓存命中的行（`cache_hit`）只数个数（`cache_hits`），
    不进任何统计；`chat_rows` 是其余的 chat 行。"""
    all_chat = [r for r in records if r.kind == "chat"]
    chat = [r for r in all_chat if CACHE_HIT_FLAG not in r.flags]
    ok = [r for r in chat if r.status == "ok"]
    failed = [r for r in chat if r.status != "ok"]

    # 1. 调用数与失败归类
    categories: Counter[str] = Counter()
    http_codes: Counter[str] = Counter()
    for r in failed:
        category, sub = classify_failure(r.error)
        categories[category] += 1
        if sub is not None:
            http_codes[sub] += 1
    truncated = [r for r in ok if "truncated" in r.flags]
    ok_latency_total = sum(r.latency_ms for r in ok)
    truncated_latency_total = sum(r.latency_ms for r in truncated)

    # 2. 耗时
    by_group: dict[str, list[float]] = {}
    for r in ok:
        by_group.setdefault(f"{r.system}/{r.prompt_version or '无'}", []).append(r.latency_ms / 1000)

    # 3. 耗时 ~ 输出长度
    points = [(r.output_tokens / 1000, r.latency_ms / 1000, r) for r in ok]
    high: list[tuple[float, float]] = []
    low: list[tuple[float, float]] = []
    no_input = 0
    for x, y, r in points:
        if r.input_tokens <= 0:
            no_input += 1
        elif r.cached_input_tokens / r.input_tokens >= CACHE_SPLIT:
            high.append((x, y))
        else:
            low.append((x, y))

    # 4. 推理占输出
    with_reasoning = [r for r in ok if r.reasoning_tokens is not None]
    reasoning_sum = sum(r.reasoning_tokens or 0 for r in with_reasoning)
    reasoning_out_sum = sum(r.output_tokens for r in with_reasoning)

    # 5. 费用构成
    prices_models = prices.get("models") if isinstance(prices.get("models"), dict) else {}
    parts = {"output": 0.0, "uncached_input": 0.0, "cached_input": 0.0}
    unpriced = 0
    for r in chat:
        if cost_of(r, prices) is None:
            unpriced += 1
            continue
        model_price = prices_models[r.model]
        parts["uncached_input"] += (r.input_tokens - r.cached_input_tokens) * model_price["input_per_mtok"]
        parts["cached_input"] += r.cached_input_tokens * model_price["cached_input_per_mtok"]
        parts["output"] += r.output_tokens * model_price["output_per_mtok"]
    parts = {key: value / 1_000_000 for key, value in parts.items()}

    # 6. 每秒输出 token
    rates = {"peak": [], "offpeak": []}
    no_rate = 0
    for r in ok:
        if r.latency_ms <= 0 or r.output_tokens <= 0:
            no_rate += 1
            continue
        rates["peak" if is_peak(r.started_at) else "offpeak"].append(r.output_tokens / (r.latency_ms / 1000))

    # 7. 服务方返回的模型名与指纹
    served = Counter(r.served_model for r in ok if r.served_model is not None)
    fingerprints = Counter(r.system_fingerprint for r in ok if r.system_fingerprint is not None)

    return {
        "chat_rows": len(chat),
        "cache_hits": len(all_chat) - len(chat),
        "ok": len(ok),
        "failed": len(failed),
        "failed_by_category": dict(categories),
        "failed_http_codes": dict(http_codes),
        "failed_429": http_codes.get("429", 0),
        "truncated_ok": len(truncated),
        "truncated_latency_share": (truncated_latency_total / ok_latency_total) if ok_latency_total else None,
        "latency_overall": _latency_stats([r.latency_ms / 1000 for r in ok]),
        "latency_by_group": {key: _latency_stats(values) for key, values in sorted(by_group.items())},
        "fit_all": fit_line([(x, y) for x, y, _ in points]),
        "fit_high_cache": fit_line(high),
        "fit_low_cache": fit_line(low),
        "n_high_cache": len(high),
        "n_low_cache": len(low),
        "n_no_input": no_input,
        "reasoning_rows_with": len(with_reasoning),
        "reasoning_rows_without": len(ok) - len(with_reasoning),
        "reasoning_share": (reasoning_sum / reasoning_out_sum) if reasoning_out_sum else None,
        "cost_parts": parts,
        "unpriced_calls": unpriced,
        "rate_peak": sorted(rates["peak"]),
        "rate_offpeak": sorted(rates["offpeak"]),
        "rate_excluded": no_rate,
        "served_models": dict(served),
        "served_models_missing": sum(1 for r in ok if r.served_model is None),
        "fingerprints": dict(fingerprints),
        "fingerprints_missing": sum(1 for r in ok if r.system_fingerprint is None),
    }


def _fmt_fit(fit: Fit | None, n: int) -> str:
    if fit is None:
        return f"无法拟合（样本 {n}）"
    r2 = "无定义" if fit.r2 is None else f"{fit.r2:.4f}"
    return f"a={fit.a:.3f} 秒，b={fit.b:.3f} 秒/千token，R²={r2}，样本 {fit.n}"


def _fmt_latency(stats: dict[str, float] | None) -> str:
    if stats is None:
        return "没有成功调用"
    return (
        f"样本 {stats['n']}，中位数 {stats['median']:.2f} 秒，第 95 百分位 {stats['p95']:.2f} 秒，"
        f"最大 {stats['max']:.2f} 秒"
    )


def _fmt_rate(rates: list[float]) -> str:
    if not rates:
        return "样本 0，没有数"
    return f"样本 {len(rates)}，中位数 {nearest_rank(rates, 50):.2f} token/秒"


def render(result: dict[str, object], ledger_count: int, total_rows: int, duplicates: int = 0) -> list[str]:
    """画像 -> 要打印的行。`result` 是去重之后的画像；读到的 chat 行数 = 去重后（含判断缓存命中的）+ 重复的。"""
    cache_hits = result.get("cache_hits", 0)
    chat_read = result["chat_rows"] + cache_hits + duplicates
    lines = [
        f"账本 {ledger_count} 份，共 {total_rows} 行，其中 chat 行 {chat_read}；"
        f"同一个 call_id 重复的 {duplicates} 行已去掉，按 {result['chat_rows']} 行统计"
    ]
    if cache_hits:
        lines.append(
            f"判断缓存命中的 {cache_hits} 行（没有发请求，耗时接近 0）不在这 {result['chat_rows']} 行里，下面的统计都不含它们"
        )
    lines.append("")
    lines.append("一、调用数")
    lines.append(f"成功 {result['ok']}，失败 {result['failed']}")
    cats = result["failed_by_category"]
    lines.append(
        "失败归类：HTTP 状态码 {h}，超时 {t}，连接断开 {d}，其他 {o}".format(
            h=cats.get("http", 0), t=cats.get("timeout", 0), d=cats.get("disconnect", 0), o=cats.get("other", 0)
        )
    )
    codes = result["failed_http_codes"]
    lines.append("HTTP 状态码分列：" + ("，".join(f"{code} × {count}" for code, count in sorted(codes.items())) or "无"))
    lines.append(f"其中 429：{result['failed_429']}")
    share = result["truncated_latency_share"]
    share_text = "没有成功调用" if share is None else f"{share * 100:.2f}%"
    lines.append(f"带 truncated 标记的成功调用 {result['truncated_ok']}，占全部成功调用耗时的 {share_text}")
    lines.append("")
    lines.append("二、成功调用的耗时（最近秩）")
    lines.append("整体：" + _fmt_latency(result["latency_overall"]))
    for key, stats in result["latency_by_group"].items():
        lines.append(f"{key}：" + _fmt_latency(stats))
    lines.append("")
    lines.append("三、耗时（秒）= a + b × 输出 token ÷ 1000")
    lines.append("整体：" + _fmt_fit(result["fit_all"], result["ok"]))
    lines.append(f"缓存命中的输入 ÷ 输入 ≥ {CACHE_SPLIT}：" + _fmt_fit(result["fit_high_cache"], result["n_high_cache"]))
    lines.append(f"缓存命中的输入 ÷ 输入 < {CACHE_SPLIT}：" + _fmt_fit(result["fit_low_cache"], result["n_low_cache"]))
    lines.append(f"输入 token 为 0、不进两组的成功调用：{result['n_no_input']}")
    lines.append("")
    lines.append("四、推理 token 占输出")
    reasoning = result["reasoning_share"]
    lines.append(
        f"有 reasoning_tokens 的成功调用 {result['reasoning_rows_with']} 行，没有的 {result['reasoning_rows_without']} 行；"
        + ("没有可算的行" if reasoning is None else f"推理 ÷ 输出 = {reasoning * 100:.2f}%（分母只含有这个字段的行）")
    )
    lines.append("")
    lines.append("五、费用构成")
    parts = result["cost_parts"]
    total = sum(parts.values())
    if total > 0:
        lines.append(
            "输出 {o:.2f}%，没命中缓存的输入 {u:.2f}%，命中缓存的输入 {c:.2f}%（费用合计 {t:.6f}）".format(
                o=parts["output"] / total * 100,
                u=parts["uncached_input"] / total * 100,
                c=parts["cached_input"] / total * 100,
                t=total,
            )
        )
    else:
        lines.append("没有可算的费用")
    lines.append(f"没有价格、未计入的调用：{result['unpriced_calls']}")
    lines.append("")
    lines.append("六、每秒输出 token（成功调用，输出 ÷ 耗时）")
    lines.append("高峰时段：" + _fmt_rate(result["rate_peak"]))
    lines.append("空闲时段：" + _fmt_rate(result["rate_offpeak"]))
    lines.append(f"没有速率（耗时或输出不大于 0）、不进样本的成功调用：{result['rate_excluded']}")
    lines.append("")
    lines.append("七、服务方返回的模型名与版本指纹（成功调用）")
    for title, values, missing in (
        ("模型名", result["served_models"], result["served_models_missing"]),
        ("版本指纹", result["fingerprints"], result["fingerprints_missing"]),
    ):
        shown = "，".join(f"{name} × {count}" for name, count in sorted(values.items())) or "无"
        lines.append(f"{title}：{shown}；老账本没有这个字段的 {missing} 行")
    return lines


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ledger_profile.py",
        description="E0b 账本画像：单次模型调用的耗时、失败、推理占比、费用构成（只打印计数和数字）。",
    )
    parser.add_argument("--ledger", type=Path, nargs="+", required=True, help="账本文件，或递归找 ledger.jsonl 的目录。")
    parser.add_argument("--prices", type=Path, default=DEFAULT_PRICES, help="价格表（默认 eval/relations/prices.json）。")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_arg_parser().parse_args(argv)
    ledgers = find_ledgers(args.ledger)
    if not ledgers:
        print("没有找到任何账本文件", file=sys.stderr)
        return 1
    records: list[UsageRecord] = []
    for path in ledgers:
        records.extend(Ledger(path).records())
    prices = load_prices(args.prices)
    unique, duplicates = dedupe_by_call_id(records)
    for line in render(profile(unique, prices), len(ledgers), len(records), duplicates):
        print(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
