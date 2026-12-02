"""W6b 命令行：用真实配置对库里的一篇笔记跑一次线上分析（同步索引 → 召回 → 方案 B → 存提案）。

    set -a; source backend/.env; set +a
    backend/.venv/bin/python eval/writeback/analyze_note.py --note <库内相对路径> [--job-id ID] [--json]

库目录、产品库、线上数据目录分别来自 `KS_VAULT_DIR`、`KS_INDEX_DB_PATH`、`KS_RELATION_LIVE_DIR`；
对话和向量的配置来自 `KS_RELATION_*` / `KS_RELATION_EMBED_*`（对话可以退回 `KS_CLOUD_*`）；排除目录
`KS_RELATION_EXCLUDE_DIRS`，每篇章节上限 `KS_RELATION_MAX_SECTIONS_PER_NOTE`（默认 20）。

只打印阶段名、计数、耗时、token、费用和提案号，不打印任何笔记内容（W6b 规则 6）。退出码：0 成功；
1 分析中途失败（不出提案，账本留在 `<线上数据目录>/runs/<任务号>/ledger.jsonl`）；2 入口检查不通过
（没有任何模型调用）。
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import secrets
import sys

ROOT_DIR = Path(__file__).resolve().parents[2]
BACKEND_DIR = ROOT_DIR / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.config import Settings, get_settings  # noqa: E402
from app.writeback.analyze import (  # noqa: E402
    PHASES,
    REJECT_CHAT_NOT_CONFIGURED,
    REJECT_EMBEDDING_NOT_CONFIGURED,
    AnalysisResult,
    AnalyzeDeps,
    AnalyzeFailed,
    AnalyzeRejected,
    UsageTotals,
    analyze_note,
)

_CONFIG_HINTS = {
    REJECT_CHAT_NOT_CONFIGURED: "对话模型没有配置：设 KS_RELATION_BASE_URL / KS_RELATION_MODEL（或 KS_CLOUD_*）",
    REJECT_EMBEDDING_NOT_CONFIGURED: "向量模型没有配置：设 KS_RELATION_EMBED_BASE_URL / KS_RELATION_EMBED_MODEL",
}


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="analyze_note.py",
        description="对库里的一篇笔记跑一次线上关系分析（W6b），把提案存进产品库。只打印计数、耗时、用量和提案号。",
    )
    parser.add_argument("--note", required=True, help="笔记的库内相对路径（正斜杠，相对 KS_VAULT_DIR）。")
    parser.add_argument("--job-id", default=None, help="任务号（默认 cli-<UTC 时间>-<随机>），也是提案的 analysis_run_id。")
    parser.add_argument("--json", action="store_true", help="结果按 JSON 打印（同样不含笔记内容）。")
    return parser


def default_job_id() -> str:
    return f"cli-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(3)}"


def _usage_line(label: str, usage: UsageTotals, currency: str | None) -> str:
    unit = f" {currency}" if currency else ""
    return (
        f"{label}: 调用 {usage.calls} 次（失败 {usage.failed_calls}），输入 {usage.input_tokens} token"
        f"（缓存命中 {usage.cached_input_tokens}），输出 {usage.output_tokens} token，"
        f"费用 {usage.cost:.6f}{unit}（有价格 {usage.priced_calls} 次；没有价格 {usage.unpriced_calls} 次，未计入）"
    )


def render_result(result: AnalysisResult) -> list[str]:
    phases = "，".join(f"{phase} {result.phase_seconds.get(phase, 0.0):.2f}s" for phase in PHASES)
    usage = result.usage
    return [
        f"任务号: {result.job_id}",
        f"提案号: {result.proposal_id or '无（没有新的条目）'}",
        (
            f"章节: 共 {result.sections_total}，合格 {result.sections_eligible}，超上限没判 {result.sections_over_limit}，"
            f"召回 {result.sections_recalled}（没有候选 {result.sections_without_candidates}），判断 {result.sections_judged}"
        ),
        f"候选对: {result.candidate_pairs}（丢掉的候选 {result.candidates_dropped}）",
        (
            f"判断失败: {result.judge_failed_sections} 个章节 / {result.judge_failed_pairs} 对；"
            f"模型没给出的 {result.judge_unjudged_pairs} 对"
        ),
        (
            f"条目: 待审 {result.items_pending}，记录 {result.items_recorded}，编译失败 {result.items_failed}，"
            f"去重掉 {result.items_deduped}"
        ),
        f"耗时: {phases}；总 {result.total_seconds:.2f}s",
        _usage_line("对话", usage.chat, usage.currency),
        _usage_line("向量（建索引）", usage.embed_index, usage.currency),
        _usage_line("向量（这篇笔记）", usage.embed_note, usage.currency),
        _usage_line("合计", usage.total, usage.currency),
        f"模型: 对话 {result.chat_model}，向量 {result.embed_model}，提示词 {result.prompt_version}",
    ]


def main(
    argv: list[str] | None = None,
    *,
    settings: Settings | None = None,
    deps: AnalyzeDeps | None = None,
) -> int:
    args = _build_arg_parser().parse_args(argv)
    job_id = args.job_id or default_job_id()
    settings = settings or get_settings()
    try:
        result = analyze_note(
            note_path=args.note,
            settings=settings,
            job_id=job_id,
            deps=deps,
            on_phase=lambda phase: print(f"阶段: {phase}", file=sys.stderr, flush=True),
        )
    except AnalyzeRejected as exc:
        hint = _CONFIG_HINTS.get(exc.reason)
        message = f"拒绝: {exc.reason}（没有做任何模型调用）"
        if hint:
            message += f"。{hint}；先 `set -a; source backend/.env; set +a` 再运行。"
        print(message, file=sys.stderr)
        return 2
    except AnalyzeFailed as exc:
        print(
            f"失败: 阶段 {exc.phase}，原因 {exc.reason}；任务号 {job_id}，没有存提案。"
            f"这次的账本在线上数据目录 runs/{job_id}/ledger.jsonl。",
            file=sys.stderr,
        )
        return 1

    if args.json:
        print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2, sort_keys=True))
    else:
        for line in render_result(result):
            print(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
