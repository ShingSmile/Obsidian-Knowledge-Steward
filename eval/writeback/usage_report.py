"""W8 用量报表：从产品库算单篇处理时间（中位数、最慢 5%）、审批时间、【T_100】和每百篇费用。

    backend/.venv/bin/python eval/writeback/usage_report.py [--db 库文件]

`--db` 默认和后端一样：`KS_INDEX_DB_PATH`，没设时是 `data/knowledge_steward.sqlite3`。库只读打开（不建、不改、
不迁移）。只打印汇总数字、计数、版本和库文件路径；不打印笔记路径、标题、正文、稿子（W8 卡“不要做”）。

口径照 W8 卡“任务方案”第 3 节（数字要写进简历，口径不改）：

1. 单篇处理时间：只算 `done` 的分析任务，耗时 = `finished_at - requested_at`（含排队）。中位数和第 95 百分位
   都用最近秩：排序后取第 ceil(p × n) 个（从 1 数）。另报“不含建索引阶段”的一组：总耗时减去建索引阶段的时长
   （`recalling` 的开始时间减 `indexing` 的开始时间），并数出建索引超过 60 秒的任务。
2. 审批时间：只算有决定时间（`decided_at`）且 `decision_ms` 不为空的条目；按关系报条数、平均、中位数，按决定报条数
   （每种关系的那一行后面也带上这种关系按决定的条数，W11）。互链的审批时间是面板按清单一起计、再平摊到每条上的
   （W10），所以互链的“平均”是清单时间除以条数，不是一条一条看的时间。
3. 【T_100】= 100 × 审批毫秒数之和 ÷ 笔记篇数 ÷ 60000（分钟）；笔记篇数 = 完成的任务里不同的笔记路径数。
4. 费用：完成的任务的费用之和 ÷ 笔记篇数 × 100；有任何一次调用没有价格时写“不完整”，不把它当 0。
5. 头部：代码版本、工作区有没有未提交的改动、库文件路径、表结构版本、统计的时间范围（最早和最晚的 `requested_at`）。
6. 互链规则（W11，完成的任务）：任务计数里有 `links_already_linked` / `links_low_confidence` / `links_diary` /
   `links_same_old_note` / `links_min_confidence_pct` 五个键的任务，报四个计数的合计和每篇平均、用过的门槛；
   没有这几个键的任务（老版本的代码跑的）单独数出来，不当成 0。
7. 互链取舍（W13，完成的任务）：任务计数里有 `links_select_on` / `links_select_input` / `links_not_selected` /
   `links_select_failed` 四个键的任务，报开关开着的个数、其中取舍失败退回规则版的个数、`links_select_input` 和
   `links_not_selected` 的合计和每篇平均；没有这几个键的任务（老版本的代码跑的）单独数出来，不当成 0。互链的勾选比例
   分两组：取舍版 = `links_select_on = 1` 且 `links_select_failed = 0` 的任务；规则版 = 其余完成的任务（老版本、开关关着、
   取舍失败退回的）。每组报批准（勾了）a 条、拒绝（看过没勾）b 条、比例 a ÷ (a + b)（分母为 0 写“还没有数”），
   跳过（清单没打开过）不进分母、单独报个数；状态到决定的映射同 `DECISION_BY_STATUS`，条目属于哪个任务同第 2 条
   （完成的任务的提案里的条目）。
8. 按阶段的耗时（E0，第一节末尾，完成的任务）：一个任务里把 `phase_started_json` 的各阶段按开始时间排好，一个阶段的
   耗时 = 下一个阶段的开始时间 − 它的开始时间，最后一个阶段 = `finished_at` − 它的开始时间。每个阶段报样本数、中位数、
   第 95 百分位（同第 1 条，最近秩）。阶段的顺序固定：`indexing`、`recalling`、`judging`、`verifying`（E3b2，只有有对
   要查证的任务才有）、`compiling`，再是别的名字（按字母序）。没有任何阶段时间的任务不进这组数，报出个数。排队的时间
   （开始前）不在任何阶段里。
9. 查证（E3b2，第一节末尾，完成的任务）：任务计数里 `pairs_escalated`（送去查证的章节对）、`verify_changed`（改了关系
   的）、`verify_incomplete`（没交结果的）、`verify_retreat_blocked`（撤回没有凭据、被防线拦下的）四个数的合计，一行；
   没有这些键的任务（老版本的代码跑的、查证关着的）按 0 算，报出个数。完成的任务里一个带这些键的都没有时不出这一行
   （只有老任务的库，报表和以前一字不差）。
10. 判断缓存和重启后接着做（E4b1，第七节）：完成的任务里带 `chat_cache_hits` 计数的（判断缓存开着时跑的）报命中的对话
   行数（这个计数，即账本里带 `cache_hit` 的对话行）、真的发出去的对话行数（任务的 `chat_calls`：账本里不带 `cache_hit`
   的对话行，含失败重试的每一次）、命中率 = 命中 ÷（命中 + 发出去的），合计一行、按任务的提交日期每天一行；分母为 0 写
   “没有数”。没有这个键的完成任务（老版本的代码跑的、缓存关着的）单独数出来，不算进来，也不当成 0。另报全部任务里自动
   接着做过的（计数 `resumes` 大于 0，按现在的状态分完成 / 失败 / 未结束）和“重新分析、不用上次的结果”的（计数 `fresh`
   是 1）任务数。全部任务里一个带这几个键的都没有时不出这一节（只有老任务的库，报表和以前一字不差）。
11. 小模型分流（M4d，第八节，完成的任务）：任务计数里带 `small_model_sections` / `small_model_taken` /
   `small_model_ms` / `small_model_fallback` 四个键的（开关开着时跑的），报任务数和笔记篇数；小模型看过的新章节、接走的
   新章节（没发初判的）的合计，接走的占看过的、占这些任务判断过的全部新章节（`sections_judged`）的比例；每个任务本地这一步
   的秒数（含需要时的加载）的中位数、第 95 百分位（同第 1 条，最近秩）、最大、合计；退回强模型的任务数和按原因的个数
   （`small_model_fallback` 的编号按 `app.relations.small_model_scorer.FALLBACK_REASONS` 认）。没有这几个键的完成任务
   （开关关着、老版本的代码跑的）单独数出来，不当成 0。完成的任务里一个带这几个键的都没有时不出这一节（报表和以前一字不差）。

卡里没写、这里补定的（都选不会把数字算得更好看的做法）：
- “样本”= 完成的任务；审批时间和【T_100】只算这些任务的提案里的条目（`analysis_job.proposal_id`），分子分母来自
  同一批样本。不是由完成的任务产生的提案（命令行分析、演示数据）里的已决定条目单独报个数，不算进来。
- 第 2 节的中位数卡里没定取法：取中间两个的平均（偶数个时不小于最近秩的取法）。
- 样本里还没决定的条目不计时（卡的规定），但会让【T_100】偏低：报出个数并提示。
- 完成的任务缺 `indexing` 或 `recalling` 的开始时间时，按建索引 0 秒算（不含建索引的耗时就等于总耗时），并报出个数。
- 有任务的费用为空（账本没读出来）或币种不一致时，费用也写“不完整”。失败的任务花的钱单独报，不算进每百篇费用。
- 每种关系按决定的计数只列批准、拒绝、跳过；有“其他”（条目状态认不出）时才在后面加“其他 N”。
- 互链取舍的“每篇平均”和互链规则的算法相同：合计 ÷ 有取舍计数的完成任务里不同的笔记数。四个键缺任何一个都算
  “没有取舍计数”。分组只看任务计数里的开关和失败两个键：有键的任务按它们分；没有键的任务一律进规则版。
- 勾选比例按条目状态算（批准 / 拒绝 / 跳过），要有决定时间（`decided_at`）、不要求有计时（`decision_ms`）：一条互链
  只要决定过就进来。还在 `pending` 的条目单独报个数；没有决定时间的（生成时就编译失败的条目状态也是 `failed`，
  但用户没决定过）和状态认不出的合在一起单独报个数。这两类都不进 a、b 和跳过，不当成任何一种决定。
- 一份提案同时属于取舍版和规则版的任务时（正常不会有），按规则版算。
- 完成的任务一个都没有时，这一节只写“没有完成的任务”；有完成的任务但没有一个带新键时，仍然报规则版的勾选比例
  （那时全部完成的任务都是规则版），取舍版的任务数是 0、比例写“还没有数”。
- 渲染出来的节号是“六”（报表里的节从一数起，口径 6 对应“五”，口径 7 对应“六”）。
- 互链规则的“每篇平均” = 合计 ÷ 有规则计数的完成任务里不同的笔记数（和“每篇平均待审条目”同一种算法：
  同一篇分析几次，计数都加进分子，篇数只算一次）。五个键缺任何一个都算“没有规则计数”。
- 口径 8（E0）：两个阶段的开始时间相同时按口径 8 的阶段顺序排（前一个的耗时是 0）；某个阶段的样本少于 20 个时，
  第 95 百分位后面注明“就是最大值”（同第 1 条）。完成的任务一个都没有时不出按阶段的几行。
- 口径 10（E4b1）：“按天”的日期是提交时间的 UTC 日期（和头部的统计范围一样用 UTC）。“重新分析”的任务照样算进命中率
  （它故意不用旧结果，命中率会被拉低，这就是平时使用的样子）。接着做的任务的命中和发出去的行数含打断之前的（账本是接着写的）。
  第一节的单篇耗时里，接着做的任务从第一次提交算起（含后端停着的时间），各阶段的时间只有最后一次的。
"""

from __future__ import annotations

import argparse
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import statistics
import subprocess
import sys

ROOT_DIR = Path(__file__).resolve().parents[2]
BACKEND_DIR = ROOT_DIR / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.relations.small_model_scorer import FALLBACK_REASONS  # noqa: E402
from app.writeback.jobs import git_code_version  # noqa: E402

DEFAULT_DB_PATH = ROOT_DIR / "data" / "knowledge_steward.sqlite3"

STATUS_DONE = "done"
STATUS_FAILED = "failed"
PHASE_INDEXING = "indexing"
PHASE_RECALLING = "recalling"
# 口径 8：按阶段报的顺序，这几个在前，别的名字按字母序排在后面。`verifying`（E3b2）在判断和整理之间。
PHASE_ORDER = (PHASE_INDEXING, PHASE_RECALLING, "judging", "verifying", "compiling")
INDEXING_SLOW_SECONDS = 60.0
SMALL_SAMPLE = 20  # 少于这个数时，第 95 百分位就是最大值

RELATIONS = (("merge", "合并"), ("supersede", "取代"), ("link", "互链"))
# 条目状态 → 决定。批准过的条目在写入后会变成 applied / partial / stale / failed（`writeback.service`
# 的 `_APPROVED_EVER_ITEM_STATUSES`），决定那一刻写入前检查不过的批准也会直接是 stale / failed。
DECISION_BY_STATUS = {
    "approved": "approve",
    "applied": "approve",
    "partial": "approve",
    "stale": "approve",
    "failed": "approve",
    "rejected": "reject",
    "skipped": "skip",
}
DECISIONS = (("approve", "批准"), ("reject", "拒绝"), ("skip", "跳过"), ("other", "其他"))
UNDECIDED_STATUS = "pending"
# W11：任务计数里互链规则的四个计数（被各条规则去掉、没有建条目的互链对数）和门槛（× 100 的整数）。
LINK_RULE_COUNTS = (
    ("links_already_linked", "已有链接（P1）"),
    ("links_low_confidence", "把握低于门槛（P2）"),
    ("links_diary", "流水账之间（P3）"),
    ("links_same_old_note", "同一篇旧笔记只留一条（P4）"),
)
LINK_RULE_THRESHOLD_KEY = "links_min_confidence_pct"
LINK_RULE_KEYS = (*(key for key, _label in LINK_RULE_COUNTS), LINK_RULE_THRESHOLD_KEY)
# W13：任务计数里互链取舍的四个键（键名和后端、面板三方共用）。
SELECT_ON = "links_select_on"
SELECT_INPUT = "links_select_input"
SELECT_NOT_SELECTED = "links_not_selected"
SELECT_FAILED = "links_select_failed"
LINK_SELECT_KEYS = (SELECT_ON, SELECT_INPUT, SELECT_NOT_SELECTED, SELECT_FAILED)
# E3b2：任务计数里查证的键（键名和后端 `AnalysisResult` 共用）；报表的一行报前四个的合计。`verify_delivered` 只用来认
# “这个任务带查证计数”。
VERIFY_ESCALATED = "pairs_escalated"
VERIFY_COUNTS = (
    ("verify_changed", "改了关系的"),
    ("verify_incomplete", "没交结果的"),
    ("verify_retreat_blocked", "撤回没有凭据、被防线拦下的"),
)
VERIFY_KEYS = (VERIFY_ESCALATED, "verify_delivered", *(key for key, _label in VERIFY_COUNTS))
# E4b1：判断缓存命中的对话行数（E4a，`AnalysisResult.chat_cache_hits`，缓存开着时才有），以及任务计数里记的自动接着做的
# 次数和“重新分析、不用上次的结果”（`app.writeback.jobs.RESUMES_KEY` / `FRESH_KEY`）。
CACHE_HITS = "chat_cache_hits"
RESUMES = "resumes"
FRESH = "fresh"
# M4d：任务计数里小模型分流的四个键（键名和后端 `AnalysisResult` 共用，开关开着时才有），退回原因的说法。
SMALL_MODEL_SECTIONS = "small_model_sections"
SMALL_MODEL_TAKEN = "small_model_taken"
SMALL_MODEL_MS = "small_model_ms"
SMALL_MODEL_FALLBACK = "small_model_fallback"
SMALL_MODEL_KEYS = (SMALL_MODEL_SECTIONS, SMALL_MODEL_TAKEN, SMALL_MODEL_MS, SMALL_MODEL_FALLBACK)
SMALL_MODEL_FALLBACK_TEXT = {
    "missing_deps": "没装依赖",
    "no_model_dir": "没有模型目录",
    "bad_routing": "参数文件缺或读不了",
    "mismatch": "参数文件和模型或代码对不上",
    "load_failed": "加载失败",
    "score_failed": "打分出错或内存不够",
    "timeout": "打分超时",
}


class ReportError(Exception):
    """库文件不存在、打不开或者不是 SQLite 库。消息里只有库文件路径和原因。"""


# ---------------------------------------------------------------- 统计小工具


def nearest_rank(sorted_values: Sequence[float], percent: int) -> float:
    """最近秩分位数：排好序的 `sorted_values` 里第 ceil(percent / 100 × n) 个（从 1 数，至少第 1 个）。
    用整数算 ceil，避免 0.95 × 20 这类浮点误差。"""
    n = len(sorted_values)
    if n == 0:
        raise ValueError("nearest_rank needs at least one value")
    if not 0 < percent <= 100:
        raise ValueError(f"percent must be in (0, 100], got {percent}")
    rank = max(1, -(-percent * n // 100))
    return sorted_values[rank - 1]


@dataclass(frozen=True)
class DurationStats:
    count: int
    p50: float
    p95: float
    minimum: float
    maximum: float


def duration_stats(values: Iterable[float]) -> DurationStats | None:
    ordered = sorted(values)
    if not ordered:
        return None
    return DurationStats(
        count=len(ordered),
        p50=nearest_rank(ordered, 50),
        p95=nearest_rank(ordered, 95),
        minimum=ordered[0],
        maximum=ordered[-1],
    )


def phase_sort_key(phase: str) -> tuple[int, str]:
    """口径 8 的阶段顺序：`PHASE_ORDER` 里的按它排在前，别的名字按字母序排在后。"""
    if phase in PHASE_ORDER:
        return (PHASE_ORDER.index(phase), "")
    return (len(PHASE_ORDER), phase)


@dataclass(frozen=True)
class TimingStats:
    """一组条目的审批时间（毫秒）。中位数取中间两个的平均。"""

    count: int
    total_ms: int
    mean_ms: float | None
    median_ms: float | None


def timing_stats(values_ms: Sequence[int]) -> TimingStats:
    if not values_ms:
        return TimingStats(count=0, total_ms=0, mean_ms=None, median_ms=None)
    return TimingStats(
        count=len(values_ms),
        total_ms=sum(values_ms),
        mean_ms=sum(values_ms) / len(values_ms),
        median_ms=float(statistics.median(values_ms)),
    )


# ---------------------------------------------------------------- 读库


@dataclass(frozen=True)
class JobRow:
    """`analysis_job` 的一行里报表用得到的列。`note_path` 只用来数不同的笔记，从不打印。"""

    note_path: str
    status: str
    error_code: str | None
    proposal_id: str | None
    requested_at: datetime
    finished_at: datetime | None
    phase_started: dict[str, datetime]
    counts: dict[str, int]
    chat_calls: int
    embedding_calls: int
    input_tokens: int
    cached_input_tokens: int
    output_tokens: int
    cost: float | None
    cost_currency: str | None
    unpriced_calls: int
    model: str | None
    prompt_version: str | None
    code_version: str | None

    @property
    def seconds(self) -> float | None:
        if self.finished_at is None:
            return None
        return (self.finished_at - self.requested_at).total_seconds()

    @property
    def indexing_seconds(self) -> float | None:
        """建索引阶段的时长：`recalling` 的开始时间减 `indexing` 的开始时间；缺一个就是 None。"""
        start = self.phase_started.get(PHASE_INDEXING)
        end = self.phase_started.get(PHASE_RECALLING)
        if start is None or end is None:
            return None
        return (end - start).total_seconds()

    def phase_seconds(self) -> dict[str, float]:
        """口径 8：阶段名 → 耗时（秒）。按开始时间排好，到下一个阶段的开始，最后一个到 `finished_at`；
        开始时间相同时按 `phase_sort_key`。没有阶段时间或没有结束时间时为空。"""
        if self.finished_at is None:
            return {}
        ordered = sorted(self.phase_started.items(), key=lambda item: (item[1], phase_sort_key(item[0])))
        ends = [start for _phase, start in ordered[1:]] + [self.finished_at]
        return {phase: (end - start).total_seconds() for (phase, start), end in zip(ordered, ends)}


@dataclass(frozen=True)
class ItemRow:
    """`proposal_item` 的一行里报表用得到的列（不取路径、正文和稿子）。"""

    proposal_id: str
    relation: str
    status: str
    decided: bool
    decision_ms: int | None

    @property
    def timed(self) -> bool:
        return self.decided and self.decision_ms is not None


def open_readonly(db_path: Path) -> sqlite3.Connection:
    if not db_path.is_file():
        raise ReportError(f"库文件不存在：{db_path}")
    try:
        connection = sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True)
        connection.row_factory = sqlite3.Row
        connection.execute("SELECT count(*) FROM sqlite_master;").fetchone()
    except sqlite3.Error as exc:
        raise ReportError(f"打不开库文件（{type(exc).__name__}）：{db_path}") from exc
    return connection


def _table_exists(connection: sqlite3.Connection, name: str) -> bool:
    row = connection.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?;", (name,)).fetchone()
    return row is not None


def _json_object(raw: str | None) -> dict:
    try:
        value = json.loads(raw or "{}")
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def _parse_time(value: str | None) -> datetime | None:
    if value is None:
        return None
    parsed = datetime.fromisoformat(value)
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def load_jobs(connection: sqlite3.Connection) -> list[JobRow]:
    rows = connection.execute(
        """
        SELECT note_path, status, error_code, proposal_id, requested_at, finished_at, phase_started_json,
               counts_json, chat_calls, embedding_calls, input_tokens, cached_input_tokens, output_tokens,
               cost, cost_currency, unpriced_calls, model, prompt_version, code_version
        FROM analysis_job;
        """
    ).fetchall()
    jobs = []
    for row in rows:
        phases = {}
        for phase, value in _json_object(row["phase_started_json"]).items():
            if isinstance(value, str):
                phases[phase] = _parse_time(value)
        counts = {key: value for key, value in _json_object(row["counts_json"]).items() if _is_int(value)}
        jobs.append(
            JobRow(
                note_path=row["note_path"],
                status=row["status"],
                error_code=row["error_code"],
                proposal_id=row["proposal_id"],
                requested_at=_parse_time(row["requested_at"]),
                finished_at=_parse_time(row["finished_at"]),
                phase_started=phases,
                counts=counts,
                chat_calls=row["chat_calls"] or 0,
                embedding_calls=row["embedding_calls"] or 0,
                input_tokens=row["input_tokens"] or 0,
                cached_input_tokens=row["cached_input_tokens"] or 0,
                output_tokens=row["output_tokens"] or 0,
                cost=row["cost"],
                cost_currency=row["cost_currency"],
                unpriced_calls=row["unpriced_calls"] or 0,
                model=row["model"],
                prompt_version=row["prompt_version"],
                code_version=row["code_version"],
            )
        )
    return jobs


def load_items(connection: sqlite3.Connection) -> list[ItemRow]:
    rows = connection.execute(
        "SELECT proposal_id, relation, status, decided_at, decision_ms FROM proposal_item;"
    ).fetchall()
    return [
        ItemRow(
            proposal_id=row["proposal_id"],
            relation=row["relation"],
            status=row["status"],
            decided=row["decided_at"] is not None,
            decision_ms=row["decision_ms"],
        )
        for row in rows
    ]


# ---------------------------------------------------------------- 算


@dataclass(frozen=True)
class CostSummary:
    total: float
    currency: str | None
    complete: bool
    unpriced_calls: int
    jobs_without_cost: int
    mixed_currency: bool


def cost_summary(jobs: Sequence[JobRow]) -> CostSummary:
    currencies = {job.cost_currency for job in jobs}
    mixed = len(currencies) > 1
    without_cost = sum(1 for job in jobs if job.cost is None)
    unpriced = sum(job.unpriced_calls for job in jobs)
    return CostSummary(
        total=sum(job.cost for job in jobs if job.cost is not None),
        currency=next(iter(currencies)) if len(currencies) == 1 else None,
        complete=not mixed and without_cost == 0 and unpriced == 0,
        unpriced_calls=unpriced,
        jobs_without_cost=without_cost,
        mixed_currency=mixed,
    )


@dataclass(frozen=True)
class LinkRuleSummary:
    """完成的任务里互链规则的计数（W11）。`notes` 是有规则计数的任务里不同的笔记数；`thresholds` 是
    门槛（× 100 的整数）→ 任务数。"""

    jobs_with_counts: int
    jobs_without_counts: int
    notes: int
    totals: dict[str, int]
    thresholds: dict[int, int]


def link_rule_summary(done: Sequence[JobRow]) -> LinkRuleSummary:
    with_counts = [job for job in done if all(key in job.counts for key in LINK_RULE_KEYS)]
    return LinkRuleSummary(
        jobs_with_counts=len(with_counts),
        jobs_without_counts=len(done) - len(with_counts),
        notes=len({job.note_path for job in with_counts}),
        totals={key: sum(job.counts[key] for job in with_counts) for key, _label in LINK_RULE_COUNTS},
        thresholds=dict(Counter(job.counts[LINK_RULE_THRESHOLD_KEY] for job in with_counts)),
    )


@dataclass(frozen=True)
class TickRatio:
    """一组互链条目的勾选情况：approve = 勾了，reject = 看过没勾，skip = 清单没打开过。"""

    jobs: int = 0
    approve: int = 0
    reject: int = 0
    skip: int = 0
    pending: int = 0
    other: int = 0

    @property
    def ratio(self) -> float | None:
        shown = self.approve + self.reject
        return self.approve / shown if shown else None


@dataclass(frozen=True)
class LinkSelectSummary:
    """完成的任务里互链取舍的计数（W13）。`notes` 是有取舍计数的任务里不同的笔记数。"""

    jobs_with_counts: int
    jobs_without_counts: int
    notes: int
    switch_on: int
    failed: int
    input_total: int
    not_selected_total: int
    select_group: TickRatio
    rule_group: TickRatio


def _is_select_job(job: JobRow) -> bool:
    return all(key in job.counts for key in LINK_SELECT_KEYS)


def _selected_version(job: JobRow) -> bool:
    return _is_select_job(job) and job.counts[SELECT_ON] == 1 and job.counts[SELECT_FAILED] == 0


def _tick_bucket(item: ItemRow) -> str:
    """一条互链算哪一类：`pending` 是还没决定；有决定时间的按 `DECISION_BY_STATUS`；其余算 `other`。

    `stale` / `failed` 只有决定过才算批准：生成时就编译失败的条目状态也是 `failed`，但它没有给用户决定过
    （没有 `decided_at`），不能算“勾了”。"""
    if item.status == UNDECIDED_STATUS:
        return "pending"
    if not item.decided:
        return "other"
    return DECISION_BY_STATUS.get(item.status, "other")


def link_select_summary(done: Sequence[JobRow], items: Sequence[ItemRow]) -> LinkSelectSummary:
    with_counts = [job for job in done if _is_select_job(job)]
    select_jobs = [job for job in done if _selected_version(job)]
    rule_jobs = [job for job in done if not _selected_version(job)]
    rule_proposals = {job.proposal_id for job in rule_jobs if job.proposal_id}
    select_proposals = {job.proposal_id for job in select_jobs if job.proposal_id} - rule_proposals

    def group(jobs: Sequence[JobRow], proposals: set[str]) -> TickRatio:
        decisions = Counter(
            _tick_bucket(item) for item in items if item.relation == "link" and item.proposal_id in proposals
        )
        return TickRatio(
            jobs=len(jobs),
            approve=decisions["approve"],
            reject=decisions["reject"],
            skip=decisions["skip"],
            pending=decisions["pending"],
            other=decisions["other"],
        )

    return LinkSelectSummary(
        jobs_with_counts=len(with_counts),
        jobs_without_counts=len(done) - len(with_counts),
        notes=len({job.note_path for job in with_counts}),
        switch_on=sum(1 for job in with_counts if job.counts[SELECT_ON] == 1),
        failed=sum(1 for job in with_counts if job.counts[SELECT_ON] == 1 and job.counts[SELECT_FAILED] == 1),
        input_total=sum(job.counts[SELECT_INPUT] for job in with_counts),
        not_selected_total=sum(job.counts[SELECT_NOT_SELECTED] for job in with_counts),
        select_group=group(select_jobs, select_proposals),
        rule_group=group(rule_jobs, rule_proposals),
    )


@dataclass(frozen=True)
class VerifySummary:
    """完成的任务里查证的计数合计（E3b2，口径 9）。没有查证计数的任务按 0 算，个数在 `jobs_without_counts`。"""

    jobs_with_counts: int
    jobs_without_counts: int
    totals: dict[str, int]


def verify_summary(done: Sequence[JobRow]) -> VerifySummary | None:
    """完成的任务里一个带查证计数（`VERIFY_KEYS` 任何一个）的都没有时为 None（不出这一行）。"""
    with_counts = [job for job in done if any(key in job.counts for key in VERIFY_KEYS)]
    if not with_counts:
        return None
    keys = (VERIFY_ESCALATED, *(key for key, _label in VERIFY_COUNTS))
    return VerifySummary(
        jobs_with_counts=len(with_counts),
        jobs_without_counts=len(done) - len(with_counts),
        totals={key: sum(job.counts.get(key, 0) for job in done) for key in keys},
    )


@dataclass(frozen=True)
class CacheTally:
    """一组任务的判断缓存命中（口径 10）：`hits` 命中的对话行，`sent` 真的发出去的对话行。"""

    jobs: int = 0
    hits: int = 0
    sent: int = 0

    @property
    def ratio(self) -> float | None:
        total = self.hits + self.sent
        return self.hits / total if total else None

    def add(self, job: JobRow) -> CacheTally:
        return CacheTally(jobs=self.jobs + 1, hits=self.hits + job.counts[CACHE_HITS], sent=self.sent + job.chat_calls)


@dataclass(frozen=True)
class CacheSummary:
    """口径 10：完成的任务里判断缓存的命中（合计、按提交日期），全部任务里自动接着做过的、`fresh` 的任务数。"""

    jobs_with_counts: int
    jobs_without_counts: int
    total: CacheTally
    by_day: dict[str, CacheTally]
    resumed: dict[str, int]
    fresh_jobs: int


def _job_state(job: JobRow) -> str:
    if job.status == STATUS_DONE and job.finished_at is not None:
        return "done"
    return "failed" if job.status == STATUS_FAILED else "unfinished"


def cache_summary(jobs: Sequence[JobRow], done: Sequence[JobRow]) -> CacheSummary | None:
    """全部任务里一个带 `chat_cache_hits` / `resumes` / `fresh` 的都没有时为 None（不出这一节）。"""
    if not any(key in job.counts for job in jobs for key in (CACHE_HITS, RESUMES, FRESH)):
        return None
    with_counts = [job for job in done if CACHE_HITS in job.counts]
    total = CacheTally()
    by_day: dict[str, CacheTally] = {}
    for job in with_counts:
        total = total.add(job)
        day = job.requested_at.astimezone(timezone.utc).date().isoformat()
        by_day[day] = by_day.get(day, CacheTally()).add(job)
    resumed = Counter(_job_state(job) for job in jobs if job.counts.get(RESUMES, 0) > 0)
    return CacheSummary(
        jobs_with_counts=len(with_counts),
        jobs_without_counts=len(done) - len(with_counts),
        total=total,
        by_day=dict(sorted(by_day.items())),
        resumed={state: resumed.get(state, 0) for state in ("done", "failed", "unfinished")},
        fresh_jobs=sum(1 for job in jobs if job.counts.get(FRESH) == 1),
    )


@dataclass(frozen=True)
class SmallModelSummary:
    """口径 11：完成的任务里小模型分流的计数（M4d）。`seconds` 是每个任务本地这一步的秒数；`fallbacks` 是退回原因的
    说法 → 任务数。"""

    jobs_with_counts: int
    jobs_without_counts: int
    notes: int
    sections: int
    taken: int
    judged: int
    seconds: DurationStats | None
    total_seconds: float
    fallbacks: dict[str, int]


def _fallback_text(code: int) -> str:
    if 1 <= code <= len(FALLBACK_REASONS):
        reason = FALLBACK_REASONS[code - 1]
        return SMALL_MODEL_FALLBACK_TEXT.get(reason, reason)
    return f"编号 {code}（认不出）"


def small_model_summary(done: Sequence[JobRow]) -> SmallModelSummary | None:
    """完成的任务里一个带小模型计数（四个键都有）的都没有时为 None（不出这一节）。"""
    with_counts = [job for job in done if all(key in job.counts for key in SMALL_MODEL_KEYS)]
    if not with_counts:
        return None
    seconds = [job.counts[SMALL_MODEL_MS] / 1000 for job in with_counts]
    return SmallModelSummary(
        jobs_with_counts=len(with_counts),
        jobs_without_counts=len(done) - len(with_counts),
        notes=len({job.note_path for job in with_counts}),
        sections=sum(job.counts[SMALL_MODEL_SECTIONS] for job in with_counts),
        taken=sum(job.counts[SMALL_MODEL_TAKEN] for job in with_counts),
        judged=sum(job.counts.get("sections_judged", 0) for job in with_counts),
        seconds=duration_stats(seconds),
        total_seconds=sum(seconds),
        fallbacks=dict(Counter(_fallback_text(job.counts[SMALL_MODEL_FALLBACK])
                               for job in with_counts if job.counts[SMALL_MODEL_FALLBACK] != 0)),
    )


@dataclass(frozen=True)
class UsageReport:
    db_path: str
    schema_version: int
    code_version: str | None
    worktree_dirty: bool | None
    has_job_table: bool
    jobs_total: int = 0
    jobs_done: int = 0
    jobs_failed: int = 0
    jobs_unfinished: int = 0
    failed_by_code: dict[str, int] = field(default_factory=dict)
    first_requested: datetime | None = None
    last_requested: datetime | None = None
    notes: int = 0
    models: dict[str, int] = field(default_factory=dict)
    prompt_versions: dict[str, int] = field(default_factory=dict)
    code_versions: dict[str, int] = field(default_factory=dict)
    duration: DurationStats | None = None
    duration_without_indexing: DurationStats | None = None
    indexing_over_60s: int = 0
    jobs_missing_phase: int = 0
    # 口径 8：阶段名 → 这个阶段的耗时统计，已按 `phase_sort_key` 排好；没有任何阶段时间的完成任务数。
    phase_durations: dict[str, DurationStats] = field(default_factory=dict)
    jobs_without_phases: int = 0
    # 口径 9：查证的计数合计；没有一个完成的任务带查证计数时为 None。
    verify: VerifySummary | None = None
    by_relation: dict[str, TimingStats] = field(default_factory=dict)
    by_relation_decision: dict[str, dict[str, int]] = field(default_factory=dict)
    other_relation: TimingStats = field(default_factory=lambda: timing_stats([]))
    other_relation_decision: dict[str, int] = field(default_factory=dict)
    all_items: TimingStats = field(default_factory=lambda: timing_stats([]))
    by_decision: dict[str, int] = field(default_factory=dict)
    undecided_items: int = 0
    incomplete_items: int = 0
    timed_items_outside_sample: int = 0
    generated_pending_items: int = 0
    jobs_missing_pending_count: int = 0
    t100_minutes: float | None = None
    cost: CostSummary | None = None
    failed_cost: CostSummary | None = None
    link_rules: LinkRuleSummary | None = None
    link_select: LinkSelectSummary | None = None
    # 口径 10：判断缓存和重启后接着做；没有一个任务带那几个键时为 None。
    cache: CacheSummary | None = None
    # 口径 11：小模型分流；没有一个完成的任务带那几个键时为 None。
    small_model: SmallModelSummary | None = None
    chat_calls: int = 0
    embedding_calls: int = 0
    input_tokens: int = 0
    cached_input_tokens: int = 0
    output_tokens: int = 0


def build_report(
    db_path: Path,
    *,
    code_version: Callable[[], str | None] | None = None,
    worktree_dirty: Callable[[], bool | None] | None = None,
) -> UsageReport:
    """只读打开 `db_path` 算报表。`code_version` / `worktree_dirty` 默认看本仓库的 git（测试里换掉）。"""
    code_version_fn = code_version if code_version is not None else (lambda: git_code_version(ROOT_DIR))
    dirty_fn = worktree_dirty if worktree_dirty is not None else (lambda: git_worktree_dirty(ROOT_DIR))
    resolved = db_path.expanduser().resolve()
    connection = open_readonly(resolved)
    try:
        try:
            schema_version = connection.execute("PRAGMA user_version;").fetchone()[0]
            has_jobs = _table_exists(connection, "analysis_job")
            jobs = load_jobs(connection) if has_jobs else []
            items = load_items(connection) if has_jobs and _table_exists(connection, "proposal_item") else []
        except sqlite3.Error as exc:
            raise ReportError(f"读不了库文件（{type(exc).__name__}）：{resolved}") from exc
    finally:
        connection.close()

    header = dict(
        db_path=str(resolved),
        schema_version=schema_version,
        code_version=code_version_fn() or None,
        worktree_dirty=dirty_fn(),
        has_job_table=has_jobs,
    )
    if not has_jobs:
        return UsageReport(**header)
    return UsageReport(**header, **_job_figures(jobs, items))


def _job_figures(jobs: Sequence[JobRow], items: Sequence[ItemRow]) -> dict:
    done = [job for job in jobs if job.status == STATUS_DONE and job.finished_at is not None]
    failed = [job for job in jobs if job.status == STATUS_FAILED]
    requested = [job.requested_at for job in jobs]
    notes = len({job.note_path for job in done})

    # 1. 单篇处理时间
    seconds = [job.seconds for job in done]
    without_indexing = []
    over_60s = missing_phase = 0
    for job in done:
        indexing = job.indexing_seconds
        if indexing is None:
            missing_phase += 1
            indexing = 0.0
        elif indexing > INDEXING_SLOW_SECONDS:
            over_60s += 1
        without_indexing.append(job.seconds - indexing)

    # 1 续（口径 8）：按阶段
    per_phase: dict[str, list[float]] = {}
    without_phases = 0
    for job in done:
        seconds_by_phase = job.phase_seconds()
        if not seconds_by_phase:
            without_phases += 1
        for phase, value in seconds_by_phase.items():
            per_phase.setdefault(phase, []).append(value)
    phase_durations = {phase: duration_stats(per_phase[phase]) for phase in sorted(per_phase, key=phase_sort_key)}

    # 2. 审批时间：样本 = 完成的任务的提案里的条目
    sample_proposals = {job.proposal_id for job in done if job.proposal_id}
    in_sample = [item for item in items if item.proposal_id in sample_proposals]
    timed = [item for item in in_sample if item.timed]
    known = {relation for relation, _label in RELATIONS}
    by_relation = {
        relation: timing_stats([item.decision_ms for item in timed if item.relation == relation])
        for relation, _label in RELATIONS
    }
    by_decision = Counter(DECISION_BY_STATUS.get(item.status, "other") for item in timed)
    by_relation_decision = {
        relation: dict(Counter(DECISION_BY_STATUS.get(item.status, "other") for item in timed if item.relation == relation))
        for relation, _label in RELATIONS
    }
    other_relation_decision = dict(
        Counter(DECISION_BY_STATUS.get(item.status, "other") for item in timed if item.relation not in known)
    )

    # 3. 【T_100】
    all_items = timing_stats([item.decision_ms for item in timed])
    t100 = 100 * all_items.total_ms / notes / 60000 if notes else None
    pending_counts = [job.counts.get("items_pending") for job in done]

    return dict(
        jobs_total=len(jobs),
        jobs_done=len(done),
        jobs_failed=len(failed),
        jobs_unfinished=len(jobs) - len(done) - len(failed),
        failed_by_code=dict(Counter(job.error_code or "unknown" for job in failed)),
        first_requested=min(requested) if requested else None,
        last_requested=max(requested) if requested else None,
        notes=notes,
        models=dict(Counter(job.model or "未知" for job in done)),
        prompt_versions=dict(Counter(job.prompt_version or "未知" for job in done)),
        code_versions=dict(Counter(job.code_version or "未知" for job in done)),
        duration=duration_stats(seconds),
        duration_without_indexing=duration_stats(without_indexing),
        indexing_over_60s=over_60s,
        jobs_missing_phase=missing_phase,
        phase_durations=phase_durations,
        jobs_without_phases=without_phases,
        verify=verify_summary(done),
        by_relation=by_relation,
        by_relation_decision=by_relation_decision,
        other_relation=timing_stats([item.decision_ms for item in timed if item.relation not in known]),
        other_relation_decision=other_relation_decision,
        all_items=all_items,
        by_decision=dict(by_decision),
        undecided_items=sum(
            1 for item in in_sample
            if not item.decided and item.decision_ms is None and item.status == UNDECIDED_STATUS
        ),
        incomplete_items=sum(1 for item in in_sample if item.decided != (item.decision_ms is not None)),
        timed_items_outside_sample=sum(1 for item in items if item.timed and item.proposal_id not in sample_proposals),
        generated_pending_items=sum(count for count in pending_counts if count is not None),
        jobs_missing_pending_count=sum(1 for count in pending_counts if count is None),
        t100_minutes=t100,
        cost=cost_summary(done) if done else None,
        failed_cost=cost_summary(failed) if failed else None,
        link_rules=link_rule_summary(done),
        link_select=link_select_summary(done, items),
        cache=cache_summary(jobs, done),
        small_model=small_model_summary(done),
        chat_calls=sum(job.chat_calls for job in done),
        embedding_calls=sum(job.embedding_calls for job in done),
        input_tokens=sum(job.input_tokens for job in done),
        cached_input_tokens=sum(job.cached_input_tokens for job in done),
        output_tokens=sum(job.output_tokens for job in done),
    )


def git_worktree_dirty(root: Path) -> bool | None:
    """工作区有没有未提交的改动（含没跟踪的文件，不含忽略的）；拿不到时为 None。"""
    try:
        completed = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0:
        return None
    return bool(completed.stdout.strip())


# ---------------------------------------------------------------- 画


def _seconds(value: float) -> str:
    text = f"{value:.1f} 秒"
    return f"{text}（{value / 60:.1f} 分钟）" if value >= 120 else text


def _ms(value: float | None) -> str:
    return "无" if value is None else f"{value / 1000:.1f} 秒"


def _time(value: datetime | None) -> str:
    return "无" if value is None else value.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def _tally(counter: dict[str, int]) -> str:
    if not counter:
        return "无"
    return "、".join(f"{key} ×{count}" for key, count in sorted(counter.items(), key=lambda kv: (-kv[1], kv[0])))


def _money(value: float, currency: str | None) -> str:
    return f"{value:.4f} {currency}" if currency else f"{value:.4f}（币种未知）"


def _per_note(total: float, notes: int, digits: int = 1) -> str:
    return f"{total / notes:,.{digits}f}"


def _render_cost(cost: CostSummary, notes: int) -> list[str]:
    per_100 = cost.total / notes * 100
    if cost.complete:
        return [
            f"  每百篇费用：{_money(per_100, cost.currency)}"
            f"（完成的任务费用之和 {_money(cost.total, cost.currency)} ÷ {notes} 篇 × 100）"
        ]
    reasons = []
    if cost.unpriced_calls:
        reasons.append(f"{cost.unpriced_calls} 次调用没有价格，没有按 0 算")
    if cost.jobs_without_cost:
        reasons.append(f"{cost.jobs_without_cost} 个任务没有费用记录")
    if cost.mixed_currency:
        reasons.append("任务之间币种不一致，不能相加")
    lines = [f"  每百篇费用：不完整（{'；'.join(reasons)}）"]
    if not cost.mixed_currency:
        lines.append(
            f"    有价格的那部分折合每百篇 {_money(per_100, cost.currency)}，只是下限，不能当作每百篇费用"
        )
    return lines


def render_report(report: UsageReport) -> list[str]:
    dirty = {True: "有", False: "没有", None: "未知"}[report.worktree_dirty]
    lines = [
        "关系提案用量报表（W8）",
        f"代码版本：{report.code_version or '未知'}；工作区有没有未提交的改动：{dirty}",
        f"库文件：{report.db_path}",
        f"表结构版本：{report.schema_version}",
    ]
    if not report.has_job_table:
        lines += [
            "样本数：0（库里没有分析任务表 analysis_job；后端还没在这个库上跑过分析）",
            "没有可报的数字。",
        ]
        return lines

    lines += [
        f"统计范围（任务的提交时间）：{_time(report.first_requested)} 至 {_time(report.last_requested)}",
        (
            f"样本数：分析任务 {report.jobs_total} 个（完成 {report.jobs_done}，失败 {report.jobs_failed}，"
            f"未结束 {report.jobs_unfinished}）；完成分析的笔记 {report.notes} 篇；"
            f"已决定并计时的条目 {report.all_items.count} 条"
        ),
        (
            f"完成的任务用的版本：模型 {_tally(report.models)}；提示词 {_tally(report.prompt_versions)}；"
            f"代码 {_tally(report.code_versions)}"
        ),
        "",
        "一、单篇处理时间（完成的任务；耗时 = 结束时间 − 提交时间，含排队；分位数取最近秩，即排序后第 ceil(p×n) 个）",
    ]
    failed = f"失败的任务 {report.jobs_failed} 个"
    if report.failed_by_code:
        failed += f"（{_tally(report.failed_by_code)}）"
    failed += f"；未结束的任务 {report.jobs_unfinished} 个；都不算进耗时"
    if report.duration is None:
        lines += ["  样本数 0：没有完成的任务，没有耗时可报", f"  {failed}"]
    else:
        lines += [_duration_line("全部", report.duration), f"  {failed}"]
        lines.append(_duration_line("不含建索引阶段", report.duration_without_indexing))
        lines.append(
            f"  建索引超过 60 秒的任务 {report.indexing_over_60s} 个"
            "（第一次分析要给全库建索引，是一次性的）"
        )
        if report.jobs_missing_phase:
            lines.append(
                f"  缺建索引阶段时间的任务 {report.jobs_missing_phase} 个：按建索引 0 秒算，不含建索引的耗时等于总耗时"
            )
        lines += _render_phases(report)
        if report.verify is not None:
            lines.append(_verify_line(report.verify))

    lines += ["", "二、审批时间（样本里有决定时间且计时不为空的条目；中位数取中间两个的平均）"]
    for relation, label in RELATIONS:
        lines.append(
            _timing_line(label, report.by_relation.get(relation, timing_stats([])))
            + _decision_suffix(report.by_relation_decision.get(relation, {}))
        )
    if report.other_relation.count:
        lines.append(_timing_line("其他关系", report.other_relation) + _decision_suffix(report.other_relation_decision))
    lines.append(_timing_line("合计", report.all_items))
    lines.append(
        "  按决定：" + "，".join(f"{label} {report.by_decision.get(key, 0)}" for key, label in DECISIONS)
    )
    lines.append(
        f"  没算进来的：样本里还没决定的 {report.undecided_items} 条；缺决定时间或计时的 {report.incomplete_items} 条；"
        f"不是由完成的分析任务产生的提案里已决定并计时的 {report.timed_items_outside_sample} 条"
    )

    lines += ["", "三、【T_100】每 100 篇新笔记的审批时间"]
    if report.t100_minutes is None:
        lines.append("  【T_100】：无（没有完成分析的笔记）")
    else:
        notes = report.notes
        lines.append(
            f"  【T_100】= 100 × 审批毫秒数之和 ÷ 笔记篇数 ÷ 60000 = 100 × {report.all_items.total_ms:,} ÷ {notes} ÷ 60000"
            f" = {report.t100_minutes:.2f} 分钟"
        )
        pending = (
            f"  每篇平均待审条目：{_per_note(report.generated_pending_items, notes, 2)} 条"
            f"（分析时生成的待审条目 {report.generated_pending_items} 条 ÷ {notes} 篇）"
        )
        if report.jobs_missing_pending_count:
            pending += f"；{report.jobs_missing_pending_count} 个任务没有这个计数，按 0 算"
        lines.append(pending)
        parts = []
        for relation, label in RELATIONS:
            stats = report.by_relation.get(relation, timing_stats([]))
            parts.append(f"{label} 每篇 {_per_note(stats.count, notes, 2)} 条 × 平均 {_ms(stats.mean_ms)}")
        lines.append("  分项（换一个提案率重新估时用）：" + "；".join(parts))
        if report.undecided_items:
            lines.append(
                f"  注意：样本里还有 {report.undecided_items} 条待审条目没有决定（不计时），【T_100】偏低；全部审完再跑一次。"
            )

    lines += ["", "四、费用和用量（完成的任务）"]
    if report.cost is None or not report.notes:
        lines.append("  每百篇费用：无（没有完成的任务）")
    else:
        notes = report.notes
        lines += _render_cost(report.cost, notes)
        lines.append(
            f"  每篇平均：对话 {_per_note(report.chat_calls, notes)} 次，向量 {_per_note(report.embedding_calls, notes)} 次；"
            f"输入 {_per_note(report.input_tokens, notes, 0)} token（其中缓存命中 {_per_note(report.cached_input_tokens, notes, 0)}），"
            f"输出 {_per_note(report.output_tokens, notes, 0)} token（token 含向量调用）"
        )
    if report.failed_cost is not None:
        spent = f"  失败的任务另外花了 {_money(report.failed_cost.total, report.failed_cost.currency)}"
        if report.failed_cost.unpriced_calls:
            spent += f"（另有 {report.failed_cost.unpriced_calls} 次调用没有价格）"
        if report.failed_cost.jobs_without_cost:
            spent += f"（{report.failed_cost.jobs_without_cost} 个任务没有费用记录）"
        lines.append(spent + "，没有算进每百篇费用")

    lines += ["", "五、互链规则（完成的任务；被规则去掉的互链不建条目，这里是去掉的对数）"]
    lines += _render_link_rules(report.link_rules)

    lines += ["", "六、互链取舍（W13；完成的任务；没留的互链不建条目，这里是没留的对数）"]
    lines += _render_link_select(report.link_select)

    if report.cache is not None:
        lines += [
            "",
            "七、判断缓存和重启后接着做（E4；命中率 = 命中的对话行 ÷（命中的 + 真的发出去的对话行），"
            "发出去的含失败重试的每一次）",
        ]
        lines += _render_cache(report.cache)
    if report.small_model is not None:
        lines += ["", "八、小模型分流（M4d；完成的任务里开关开着时跑的；接走一个新章节就少发一次初判，小模型不花钱）"]
        lines += _render_small_model(report.small_model)
    return lines


def _ratio(k: int, n: int) -> str:
    return f"{k}/{n}（{k / n * 100:.1f}%）" if n else f"{k}/0（没有数）"


def _render_small_model(summary: SmallModelSummary) -> list[str]:
    """口径 11：第八节。"""
    lines = [
        f"  带小模型计数的任务 {summary.jobs_with_counts} 个（{summary.notes} 篇笔记）；没有的 {summary.jobs_without_counts} 个"
        "（开关关着或老版本的代码跑的，不算进来，也不当成 0）",
        f"  新章节：小模型看过 {summary.sections} 个，接走 {summary.taken} 个，占看过的 {_ratio(summary.taken, summary.sections)}、"
        f"占这些任务判断过的全部新章节的 {_ratio(summary.taken, summary.judged)}",
    ]
    stats = summary.seconds
    if stats is not None:
        p95 = _seconds(stats.p95)
        if stats.count < SMALL_SAMPLE:
            p95 += "（样本不足 20 个，就是最大值）"
        lines.append(
            f"  本地这一步的用时（每个任务，含需要时的加载）：中位数 {_seconds(stats.p50)}；第 95 百分位 {p95}；"
            f"最大 {_seconds(stats.maximum)}；合计 {_seconds(summary.total_seconds)}"
        )
    fallback_jobs = sum(summary.fallbacks.values())
    line = f"  退回强模型的任务 {fallback_jobs} 个"
    if summary.fallbacks:
        line += f"（{_tally(summary.fallbacks)}）"
    lines.append(line)
    return lines


def _cache_ratio(tally: CacheTally) -> str:
    return "没有数" if tally.ratio is None else f"{tally.ratio * 100:.1f}%"


def _cache_counts(tally: CacheTally) -> str:
    return f"命中 {tally.hits} 行，真的发出去 {tally.sent} 行，命中率 {_cache_ratio(tally)}"


def _render_cache(summary: CacheSummary) -> list[str]:
    """口径 10：第七节。"""
    lines = [
        f"  带命中计数的完成任务 {summary.jobs_with_counts} 个；没有的 {summary.jobs_without_counts} 个"
        "（老版本的代码跑的或缓存关着，不算进来，也不当成 0）"
    ]
    if summary.jobs_with_counts:
        lines.append(f"  合计：{_cache_counts(summary.total)}")
        lines.append("  按天（任务的提交日期，UTC）：")
        for day, tally in summary.by_day.items():
            lines.append(f"    {day}：{tally.jobs} 个任务，{_cache_counts(tally)}")
    resumed = summary.resumed
    lines.append(
        f"  后端重启后自动接着做过的任务 {sum(resumed.values())} 个（现在完成 {resumed['done']}，失败 {resumed['failed']}，"
        f"未结束 {resumed['unfinished']}）；“重新分析（不用上次的结果）”的任务 {summary.fresh_jobs} 个"
    )
    return lines


def _render_link_rules(summary: LinkRuleSummary | None) -> list[str]:
    if summary is None or summary.jobs_with_counts + summary.jobs_without_counts == 0:
        return ["  没有完成的任务"]
    old = f"没有的 {summary.jobs_without_counts} 个（老版本的代码跑的，不算进下面的数，也不当成 0）"
    if not summary.jobs_with_counts:
        return [f"  有规则计数的任务 0 个；{old}；没有可报的数字"]
    notes = summary.notes
    lines = [f"  有规则计数的任务 {summary.jobs_with_counts} 个（{notes} 篇笔记）；{old}"]
    lines.append(
        "  "
        + "；".join(
            f"{label}：合计 {summary.totals[key]}，每篇 {_per_note(summary.totals[key], notes, 2)}"
            for key, label in LINK_RULE_COUNTS
        )
        + f"（每篇 = 合计 ÷ {notes} 篇）"
    )
    thresholds = "、".join(f"{pct / 100:.2f} ×{count}" for pct, count in sorted(summary.thresholds.items()))
    lines.append(f"  用过的门槛：{thresholds}")
    return lines


def _tick_line(label: str, group: TickRatio) -> str:
    ratio = "还没有数" if group.ratio is None else f"{group.ratio * 100:.1f}%"
    line = (
        f"    {label}（{group.jobs} 个任务）：勾了 {group.approve} 条，清单看过没勾 {group.reject} 条，"
        f"比例 {ratio}（勾了 ÷ (勾了 + 看过没勾)）；清单没打开过（跳过）{group.skip} 条"
    )
    extra = []
    if group.pending:
        extra.append(f"还没决定 {group.pending} 条")
    if group.other:
        extra.append(f"没有决定记录（生成时就没法自动改）或状态认不出 {group.other} 条")
    if extra:
        line += f"；{'、'.join(extra)}，都不算进上面的数"
    return line


def _render_link_select(summary: LinkSelectSummary | None) -> list[str]:
    if summary is None or summary.jobs_with_counts + summary.jobs_without_counts == 0:
        return ["  没有完成的任务"]
    old = f"没有的 {summary.jobs_without_counts} 个（老版本的代码跑的，不算进下面的合计，也不当成 0）"
    lines = []
    if not summary.jobs_with_counts:
        lines.append(f"  有取舍计数的任务 0 个；{old}；没有可报的取舍数字")
    else:
        notes = summary.notes
        lines.append(f"  有取舍计数的任务 {summary.jobs_with_counts} 个（{notes} 篇笔记）；{old}")
        lines.append(f"  开关开着的任务 {summary.switch_on} 个；其中取舍失败、退回规则版的 {summary.failed} 个")
        lines.append(
            f"  送去取舍的互链对数：合计 {summary.input_total}，每篇 {_per_note(summary.input_total, notes, 2)}；"
            f"取舍后没留的：合计 {summary.not_selected_total}，每篇 {_per_note(summary.not_selected_total, notes, 2)}"
            f"（每篇 = 合计 ÷ {notes} 篇）"
        )
    lines.append(
        "  互链勾选比例（批准 = 勾了，拒绝 = 看过没勾，跳过 = 清单没打开过、不进分母）："
        "取舍版 = 开关开着且取舍没失败；规则版 = 其余（老版本、开关关着、失败退回）"
    )
    lines.append(_tick_line("取舍版", summary.select_group))
    lines.append(_tick_line("规则版", summary.rule_group))
    return lines


def _render_phases(report: UsageReport) -> list[str]:
    """口径 8：第一节末尾按阶段的几行。"""
    with_phases = report.jobs_done - report.jobs_without_phases
    lines = [
        "  按阶段（阶段耗时 = 下一个阶段的开始时间 − 这个阶段的开始时间，最后一个阶段算到结束时间；"
        f"有阶段时间的任务 {with_phases} 个，没有任何阶段时间的 {report.jobs_without_phases} 个不算进来）"
    ]
    for phase, stats in report.phase_durations.items():
        p95 = _seconds(stats.p95)
        if stats.count < SMALL_SAMPLE:
            p95 += "（样本不足 20 个，就是最大值）"
        lines.append(f"    {phase}：样本数 {stats.count}；中位数 {_seconds(stats.p50)}；第 95 百分位 {p95}")
    return lines


def _verify_line(summary: VerifySummary) -> str:
    """口径 9：第一节末尾查证的一行。"""
    totals = summary.totals
    line = f"  查证：送去查证的章节对合计 {totals[VERIFY_ESCALATED]}；其中" + "，".join(
        f"{label} {totals[key]}" for key, label in VERIFY_COUNTS
    )
    if summary.jobs_without_counts:
        line += f"（没有查证计数的任务 {summary.jobs_without_counts} 个，老版本的代码跑的或查证关着，按 0 算）"
    return line


def _duration_line(label: str, stats: DurationStats) -> str:
    p95 = _seconds(stats.p95)
    if stats.count < SMALL_SAMPLE:
        p95 += "（样本不足，取的是最大的几个之一：少于 20 个时就是最大值）"
    return (
        f"  {label}：样本数 {stats.count}；中位数 {_seconds(stats.p50)}；第 95 百分位 {p95}；"
        f"最小 {_seconds(stats.minimum)}；最大 {_seconds(stats.maximum)}"
    )


def _timing_line(label: str, stats: TimingStats) -> str:
    return f"  {label}：{stats.count} 条，平均 {_ms(stats.mean_ms)}，中位数 {_ms(stats.median_ms)}"


def _decision_suffix(decisions: dict[str, int]) -> str:
    """`；批准 a，拒绝 b，跳过 c`；有认不出的状态时再加 `，其他 d`。"""
    parts = [f"{label} {decisions.get(key, 0)}" for key, label in DECISIONS if key != "other"]
    if decisions.get("other"):
        parts.append(f"其他 {decisions['other']}")
    return "；" + "，".join(parts)


# ---------------------------------------------------------------- 命令行


def default_db_path() -> Path:
    return Path(os.environ.get("KS_INDEX_DB_PATH") or DEFAULT_DB_PATH)


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="usage_report.py",
        description="从产品库算单篇处理时间、审批时间、【T_100】和每百篇费用。只打印汇总数字，不打印笔记内容。",
    )
    parser.add_argument(
        "--db",
        type=Path,
        default=None,
        help="产品库文件（默认 KS_INDEX_DB_PATH，没设时是 data/knowledge_steward.sqlite3）。只读打开。",
    )
    return parser


def main(
    argv: list[str] | None = None,
    *,
    code_version: Callable[[], str | None] | None = None,
    worktree_dirty: Callable[[], bool | None] | None = None,
) -> int:
    args = _build_arg_parser().parse_args(argv)
    db_path = args.db if args.db is not None else default_db_path()
    try:
        report = build_report(db_path, code_version=code_version, worktree_dirty=worktree_dirty)
    except ReportError as exc:
        print(f"报表没有生成：{exc}", file=sys.stderr)
        return 2
    for line in render_report(report):
        print(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
