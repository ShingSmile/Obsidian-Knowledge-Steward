"""W8：用量报表 `eval/writeback/usage_report.py`。

库都是临时目录里新建的产品库，数据全是编造的：任务用 W6c 的存取函数（`insert_job` / `start_job` /
`record_phase` / `finish_job`）造，提案和条目直接插行（报表只读这几列）。笔记路径、标题、正文、稿子里都放着
探针字符串，报表输出里不能出现。口径编号指 W8 卡“任务方案”第 3 节。

`build_sample_db(目录)` 造一个各种情况都有的库，给验收时手动跑命令行用：

    cd backend && .venv/bin/python -c "from pathlib import Path; from tests.test_writeback_usage_report import build_sample_db; print(build_sample_db(Path('<空目录>')))"
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
import hashlib
import importlib.util
import io
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest

from app.config import ROOT_DIR, Settings, get_settings
from app.contracts.writeback import AnalysisJobStatus, AnalysisUsage
from app.indexing.store import SCHEMA_VERSION, connect_sqlite, initialize_index_db
from app.relations.contracts import UsageRecord
from app.writeback.analyze import PHASES, count_cache_hits, usage_from_ledger
from app.writeback.jobs import finish_job, insert_job, job_usage, new_job_id, record_phase, start_job


def _load_report_module():
    name = "w8_usage_report_under_test"
    spec = importlib.util.spec_from_file_location(name, ROOT_DIR / "eval" / "writeback" / "usage_report.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module  # dataclass 要在 sys.modules 里找得到它的模块
    spec.loader.exec_module(module)
    return module


ur = _load_report_module()

T0 = datetime(2026, 12, 1, 8, 0, tzinfo=timezone.utc)
CODE_VERSION = "abc1234"
CHAT_MODEL = "fake-chat-model"
# 笔记内容探针：路径、标题、正文、稿子、理由、错误信息里都带着它们，报表输出里一个都不能有。
SECRET_PATHS = ("收件箱/春天播种的秘密.md", "读书/秋天收获的秘密.md", "项目/冬天储藏的秘密.md")
SECRET_TEXT = "这是一段不能出现在报表里的正文 mango-7781"
SECRET_HEADING = "秘密标题 kiwi-4410"
SECRET_DRAFT = "秘密合并稿 papaya-0093"
PROBES = (*SECRET_PATHS, "春天播种", "mango-7781", "kiwi-4410", "papaya-0093", "秘密")

PRICED = AnalysisUsage(
    chat_calls=2, embedding_calls=3, input_tokens=3000, cached_input_tokens=1000, output_tokens=500,
    cost=0.05, cost_currency="CNY", unpriced_calls=0,
)


def usage(**changes) -> AnalysisUsage:
    return PRICED.model_copy(update=changes)


def make_settings(root: Path) -> Settings:
    data = root / "data"
    return replace(
        get_settings(),
        data_dir=data,
        index_db_path=data / "knowledge_steward.sqlite3",
        ask_runtime_trace_path=data / "traces" / "ask_runtime.jsonl",
        relation_live_dir=data / "runtime" / "relation",
        vault_dir=root / "vault",
        sample_vault_dir=root / "vault",
    )


def item(relation: str, status: str = "approved", ms: int | None = 1000, *, decided: bool = True) -> dict:
    return {"relation": relation, "status": status, "ms": ms, "decided": decided}


def link_counts(already_linked: int, low_confidence: int, diary: int, same_old_note: int, pct: int = 60) -> dict:
    """W11 的互链规则计数（四个计数和门槛 × 100）。"""
    return {
        "links_already_linked": already_linked,
        "links_low_confidence": low_confidence,
        "links_diary": diary,
        "links_same_old_note": same_old_note,
        "links_min_confidence_pct": pct,
    }


def select_counts(on: int, input_pairs: int, not_selected: int, failed: int = 0) -> dict:
    """W13 的互链取舍四个计数。"""
    return {
        "links_select_on": on,
        "links_select_input": input_pairs,
        "links_not_selected": not_selected,
        "links_select_failed": failed,
    }


class ReportDb:
    """临时目录里的产品库，加几个造数据的方法。"""

    def __init__(self, root: Path) -> None:
        self.settings = make_settings(root)
        self.path = initialize_index_db(self.settings.index_db_path, settings=self.settings)
        self._jobs = 0
        self._proposals = 0

    def _connect(self) -> sqlite3.Connection:
        return connect_sqlite(self.path)

    def job(
        self,
        *,
        note: str = SECRET_PATHS[0],
        status: AnalysisJobStatus | None = AnalysisJobStatus.DONE,
        seconds: float = 50.0,
        queued: float = 0.0,
        indexing: float | None = 5.0,
        requested_at: datetime | None = None,
        job_usage: AnalysisUsage = PRICED,
        proposal_id: str | None = None,
        items_pending: int | None = 0,
        error_code: str | None = None,
        model: str | None = CHAT_MODEL,
        code_version: str | None = CODE_VERSION,
        extra_counts: dict[str, int] | None = None,
    ) -> str:
        """造一个任务。`status=None` 是还在排队的任务；`indexing=None` 时不记任何阶段时间。
        提交 → 开始隔 `queued` 秒；阶段：开始时进 indexing，`indexing` 秒后进 recalling，再各 1 秒进后两个阶段。
        `extra_counts` 加进任务计数（W11 的互链规则计数）。"""
        job_id = new_job_id()
        requested = requested_at or T0 + timedelta(minutes=self._jobs)
        self._jobs += 1
        connection = self._connect()
        try:
            insert_job(connection, job_id=job_id, note_path=note, requested_at=requested)
            if status is not None:
                started = requested + timedelta(seconds=queued)
                start_job(connection, job_id, started_at=started)
                if indexing is not None:
                    offsets = (0.0, indexing, indexing + 1, indexing + 2)
                    for phase, offset in zip(PHASES, offsets):
                        record_phase(connection, job_id, phase, at=started + timedelta(seconds=offset))
                counts = {} if items_pending is None else {"items_pending": items_pending, "sections_total": 3}
                counts.update(extra_counts or {})
                finish_job(
                    connection,
                    job_id,
                    status=status,
                    finished_at=requested + timedelta(seconds=seconds),
                    usage=job_usage,
                    error_code=error_code,
                    error=f"{SECRET_TEXT} {SECRET_PATHS[0]}" if error_code else None,
                    proposal_id=proposal_id,
                    counts=counts,
                    model=model,
                    prompt_version="b_v2",
                    code_version=code_version,
                )
            connection.commit()
        finally:
            connection.close()
        return job_id

    def proposal(self, items: list[dict], *, note: str = SECRET_PATHS[0]) -> str:
        """造一份提案和它的条目（正文、标题、稿子、理由都是探针）。返回提案号。"""
        self._proposals += 1
        proposal_id = f"prop_w8_{self._proposals:03d}"
        decided_at = (T0 + timedelta(hours=1)).isoformat(timespec="microseconds")
        connection = self._connect()
        try:
            connection.execute(
                "INSERT INTO proposal (proposal_id, thread_id, action_type, target_note_path, summary, risk_level, "
                "status, analysis_run_id) VALUES (?, ?, 'relation_steward', ?, ?, 'medium', 'pending', NULL);",
                (proposal_id, f"thread_{proposal_id}", note, f"{SECRET_TEXT} 摘要"),
            )
            for ordinal, spec in enumerate(items):
                connection.execute(
                    """
                    INSERT INTO proposal_item (
                        item_id, proposal_id, ordinal, relation, confidence, risk_level, status, reason,
                        new_note_path, new_heading_path, new_start_line, new_end_line, new_text,
                        old_note_path, old_heading_path, old_start_line, old_end_line, old_text,
                        draft, draft_edited, dedup_key, decided_at, decision_ms
                    ) VALUES (?, ?, ?, ?, 0.8, 'medium', ?, ?, ?, ?, 1, 3, ?, ?, ?, 1, 3, ?, ?, ?, ?, ?, ?);
                    """,
                    (
                        f"{proposal_id}_item_{ordinal}", proposal_id, ordinal, spec["relation"], spec["status"],
                        f"判断依据 {SECRET_TEXT}",
                        note, SECRET_HEADING, SECRET_TEXT,
                        SECRET_PATHS[1], SECRET_HEADING, SECRET_TEXT,
                        SECRET_DRAFT, SECRET_DRAFT, f"dedup_{proposal_id}_{ordinal}",
                        decided_at if spec["decided"] else None, spec["ms"],
                    ),
                )
            connection.commit()
        finally:
            connection.close()
        return proposal_id

    def analysed(self, items: list[dict], **job_args) -> str:
        """一个完成的任务和它的提案。"""
        note = job_args.pop("note", SECRET_PATHS[0])
        proposal_id = self.proposal(items, note=note)
        pending = job_args.pop("items_pending", len(items))
        return self.job(note=note, proposal_id=proposal_id, items_pending=pending, **job_args)


def build_sample_db(root: Path) -> Path:
    """验收用的编造库：21 个完成的任务（18 篇笔记，第一个要给全库建索引）、2 个失败、1 个排队；
    提案里有三种关系、三种决定、没决定的、没计时的、编译失败和“不动”的条目，还有一份不属于任何任务的提案。
    后 12 个完成的任务带 W11 的互链规则计数（其中 3 个用门槛 0.8），前 9 个是老版本跑的。"""
    db = ReportDb(Path(root))
    notes = [f"收件箱/编造笔记{index:02d}.md" for index in range(18)]
    db.analysed(
        [item("merge", "applied", 95_000), item("link", "rejected", 21_000), item("none", "recorded", None, decided=False)],
        note=notes[0], seconds=760.0, queued=2.0, indexing=700.0, items_pending=2,
        job_usage=usage(embedding_calls=40, input_tokens=180_000, cost=0.12),
    )
    plans = [
        [item("supersede", "applied", 40_000), item("link", "applied", 18_000)],
        [item("link", "skipped", 9_000)],
        [item("merge", "stale", 120_000)],
        [item("link", "applied", 12_500), item("link", "rejected", 7_000)],
        [item("supersede", "rejected", 33_000)],
        [item("link", "pending", None, decided=False), item("merge", "pending", None, decided=False)],
        [item("link", "applied", None)],
        [item("merge", "failed", None, decided=False)],
    ]
    durations = [41.0, 55.5, 48.2, 63.0, 39.9, 72.4, 45.0, 51.3, 58.8, 36.7, 44.1, 67.2, 49.5, 53.0, 47.7, 88.0, 42.6, 60.1, 46.3, 50.9]
    for index, seconds in enumerate(durations):
        note = notes[index + 1] if index < 17 else notes[(index * 5) % len(notes)]  # 17 篇新的，3 次重新分析
        if index < len(plans):
            pending = sum(1 for spec in plans[index] if spec["relation"] != "none" and spec["status"] != "failed")
            db.analysed(plans[index], note=note, seconds=seconds, queued=0.5, indexing=3.0 + index % 4, items_pending=pending)
        else:
            db.job(note=note, seconds=seconds, queued=0.5, indexing=3.0 + index % 4, items_pending=0,
                   job_usage=usage(chat_calls=1 + index % 3, cost=0.02 + 0.01 * (index % 3)),
                   extra_counts=link_counts(index % 2, 1 + index % 3, int(index % 4 == 0), 2 * (index % 2),
                                            pct=80 if index % 4 == 1 else 60))
    db.job(note=notes[3], status=AnalysisJobStatus.FAILED, seconds=12.0, indexing=None, error_code="chat_unavailable",
           job_usage=usage(chat_calls=3, cost=0.004))
    db.job(note=notes[4], status=AnalysisJobStatus.FAILED, seconds=30.0, error_code="interrupted",
           job_usage=usage(chat_calls=1, cost=0.01))
    db.job(note=notes[5], status=None)
    db.proposal([item("merge", "applied", 300_000)])  # 命令行分析出来的提案：不在样本里
    return db.path


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = ReportDb(self.root)

    def report(self, *, code_version: str | None = CODE_VERSION, dirty: bool | None = False):
        return ur.build_report(self.db.path, code_version=lambda: code_version, worktree_dirty=lambda: dirty)

    def text(self, **kwargs) -> str:
        return "\n".join(ur.render_report(self.report(**kwargs)))

    def run_cli(self, *argv: str) -> tuple[int, str, str]:
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = ur.main(list(argv), code_version=lambda: CODE_VERSION, worktree_dirty=lambda: True)
        return code, stdout.getvalue(), stderr.getvalue()


# ---------------------------------------------------------------- 口径 1：单篇处理时间


class NearestRankTests(unittest.TestCase):
    def test_nearest_rank_picks_ceil_p_times_n(self) -> None:
        cases = {
            1: (1, 1),  # n=1：中位数和 P95 都是唯一那个
            2: (1, 2),  # ceil(0.5×2)=1，ceil(0.95×2)=2
            20: (10, 19),  # ceil(10)=10，ceil(19)=19：P95 不是最大值
            21: (11, 20),  # ceil(10.5)=11，ceil(19.95)=20
        }
        for n, (p50_rank, p95_rank) in cases.items():
            values = [float(rank) for rank in range(1, n + 1)]
            with self.subTest(n=n):
                self.assertEqual(ur.nearest_rank(values, 50), p50_rank)
                self.assertEqual(ur.nearest_rank(values, 95), p95_rank)

    def test_nearest_rank_rejects_empty(self) -> None:
        with self.assertRaises(ValueError):
            ur.nearest_rank([], 50)


class ProcessingTimeTests(_Base):
    def test_quantiles_with_1_2_20_21_jobs(self) -> None:
        expected = {1: (10, 10), 2: (10, 20), 20: (100, 190), 21: (110, 200)}
        for n, (p50, p95) in expected.items():
            with self.subTest(n=n):
                self.setUp()
                for rank in reversed(range(1, n + 1)):  # 倒着插，报表自己排序
                    self.db.job(seconds=10.0 * rank, indexing=1.0)
                stats = self.report().duration
                self.assertEqual((stats.count, stats.p50, stats.p95), (n, p50, p95))
                self.assertEqual((stats.minimum, stats.maximum), (10.0, 10.0 * n))

    def test_p95_flagged_only_below_20_samples(self) -> None:
        for _ in range(19):
            self.db.job(seconds=30.0)
        self.assertIn("样本不足，取的是最大的几个之一", self.text())
        self.db.job(seconds=31.0)
        self.assertNotIn("样本不足", self.text())

    def test_only_done_jobs_count_and_queue_time_is_included(self) -> None:
        self.db.job(seconds=50.0, queued=30.0)  # 排队 30 秒、执行 20 秒：耗时按 50 秒算
        self.db.job(status=AnalysisJobStatus.FAILED, seconds=5.0, error_code="chat_unavailable")
        self.db.job(status=AnalysisJobStatus.FAILED, seconds=7.0, error_code="interrupted")
        self.db.job(status=None)
        report = self.report()
        self.assertEqual(report.duration.count, 1)
        self.assertEqual(report.duration.p50, 50.0)
        self.assertEqual((report.jobs_done, report.jobs_failed, report.jobs_unfinished), (1, 2, 1))
        self.assertEqual(report.failed_by_code, {"chat_unavailable": 1, "interrupted": 1})
        self.assertIn("失败的任务 2 个（chat_unavailable ×1、interrupted ×1）", self.text())

    def test_without_indexing_phase_and_slow_indexing_count(self) -> None:
        self.db.job(seconds=700.0, indexing=650.0)  # 第一次：建索引 650 秒
        self.db.job(seconds=40.0, indexing=1.0)
        self.db.job(seconds=75.0, indexing=60.0)  # 正好 60 秒不算“超过”
        report = self.report()
        self.assertEqual(report.duration.p95, 700.0)
        stats = report.duration_without_indexing
        self.assertEqual((stats.minimum, stats.p50, stats.maximum), (15.0, 39.0, 50.0))
        self.assertEqual(report.indexing_over_60s, 1)
        self.assertEqual(report.jobs_missing_phase, 0)
        self.assertIn("建索引超过 60 秒的任务 1 个", self.text())

    def test_missing_phase_times_count_as_zero_indexing(self) -> None:
        self.db.job(seconds=80.0, indexing=None)
        report = self.report()
        self.assertEqual(report.duration_without_indexing.p50, 80.0)
        self.assertEqual(report.jobs_missing_phase, 1)
        self.assertIn("缺建索引阶段时间的任务 1 个", self.text())

    def test_only_failed_jobs(self) -> None:
        self.db.job(status=AnalysisJobStatus.FAILED, seconds=5.0, error_code="embedding_unavailable",
                    job_usage=usage(cost=0.003))
        report = self.report()
        self.assertIsNone(report.duration)
        self.assertEqual(report.notes, 0)
        self.assertIsNone(report.t100_minutes)
        self.assertIsNone(report.cost)
        text = self.text()
        self.assertIn("样本数 0：没有完成的任务", text)
        self.assertIn("【T_100】：无", text)
        self.assertIn("每百篇费用：无", text)
        self.assertIn("失败的任务另外花了 0.0030 CNY", text)


# ---------------------------------------------------------------- 口径 8：按阶段的耗时（E0）


class PhaseTimeTests(_Base):
    def setUp(self) -> None:
        super().setUp()
        self.phased_jobs = 0

    def phased_job(
        self,
        phases: dict[str, float],
        finished: float,
        *,
        queued: float = 0.0,
        status: AnalysisJobStatus = AnalysisJobStatus.DONE,
    ) -> str:
        """一个任务：`phases` 是 阶段名 → 开始执行后第几秒进这个阶段，`finished` 是开始执行后第几秒结束；
        提交到开始执行隔 `queued` 秒（排队不在任何阶段里）。"""
        job_id = new_job_id()
        requested = T0 + timedelta(hours=1, minutes=self.phased_jobs)
        self.phased_jobs += 1
        started = requested + timedelta(seconds=queued)
        connection = connect_sqlite(self.db.path)
        try:
            insert_job(connection, job_id=job_id, note_path=SECRET_PATHS[self.phased_jobs % 3], requested_at=requested)
            start_job(connection, job_id, started_at=started)
            for phase, offset in phases.items():
                record_phase(connection, job_id, phase, at=started + timedelta(seconds=offset))
            finish_job(
                connection, job_id, status=status, finished_at=started + timedelta(seconds=finished), usage=PRICED,
                error_code="chat_unavailable" if status == AnalysisJobStatus.FAILED else None,
                counts={"items_pending": 0}, model=CHAT_MODEL, prompt_version="b_v2", code_version=CODE_VERSION,
            )
            connection.commit()
        finally:
            connection.close()
        return job_id

    def build_four_jobs(self) -> None:
        """手算用的四个完成的任务（另加一个没有阶段时间的、一个失败的）：

        任务 | indexing | recalling | judging | verifying | compiling
        1    | 0→2 = 2  | 2→5 = 3   | 5→15 = 10 |         | 15→18 = 3
        2    | 0→1 = 1  | 1→3 = 2   | 3→23 = 20 |         | 23→24 = 1
        3    | 0→4 = 4  | 4→5 = 1   | 5→9 = 4   |         | 9→14 = 5
        4    | 0→30 = 30| 30→31 = 1 | 31→40 = 9 | 40→45 = 5 | 45→47 = 2
        """
        self.phased_job({"indexing": 0, "recalling": 2, "judging": 5, "compiling": 15}, 18, queued=7.0)
        self.phased_job({"indexing": 0, "recalling": 1, "judging": 3, "compiling": 23}, 24)
        self.phased_job({"indexing": 0, "recalling": 4, "judging": 5, "compiling": 9}, 14)
        # 多出查证阶段（E3b2 的 verifying），写进库的顺序也故意打乱：按开始时间排，不按写入顺序。
        self.phased_job({"compiling": 45, "indexing": 0, "verifying": 40, "recalling": 30, "judging": 31}, 47)
        self.phased_job({}, 50)  # 完成了，但没有任何阶段时间
        self.phased_job({"indexing": 0, "recalling": 100}, 300, status=AnalysisJobStatus.FAILED)  # 失败的不算

    def test_hand_computed_median_and_p95_per_phase(self) -> None:
        self.build_four_jobs()
        report = self.report()
        # 最近秩：n = 4 时中位数是第 2 个，第 95 百分位是第 4 个；n = 1 时都是那一个。
        # E3b2：verifying 排在 judging 和 compiling 之间（原来作为没见过的名字排在最后）。
        expected = {
            "indexing": (4, 2.0, 30.0),  # 1, 2, 4, 30
            "recalling": (4, 1.0, 3.0),  # 1, 1, 2, 3
            "judging": (4, 9.0, 20.0),  # 4, 9, 10, 20
            "verifying": (1, 5.0, 5.0),
            "compiling": (4, 2.0, 5.0),  # 1, 2, 3, 5
        }
        self.assertEqual(list(report.phase_durations), list(expected))
        for phase, (count, p50, p95) in expected.items():
            with self.subTest(phase=phase):
                stats = report.phase_durations[phase]
                self.assertEqual((stats.count, stats.p50, stats.p95), (count, p50, p95))
        self.assertEqual((report.jobs_done, report.jobs_without_phases), (5, 1))

    def test_rendered_lines_close_section_one(self) -> None:
        self.build_four_jobs()
        lines = ur.render_report(self.report())
        start = next(index for index, line in enumerate(lines) if line.startswith("  按阶段（"))
        end = lines.index("二、审批时间（样本里有决定时间且计时不为空的条目；中位数取中间两个的平均）")
        self.assertEqual(lines[start:end], [
            "  按阶段（阶段耗时 = 下一个阶段的开始时间 − 这个阶段的开始时间，最后一个阶段算到结束时间；"
            "有阶段时间的任务 4 个，没有任何阶段时间的 1 个不算进来）",
            "    indexing：样本数 4；中位数 2.0 秒；第 95 百分位 30.0 秒（样本不足 20 个，就是最大值）",
            "    recalling：样本数 4；中位数 1.0 秒；第 95 百分位 3.0 秒（样本不足 20 个，就是最大值）",
            "    judging：样本数 4；中位数 9.0 秒；第 95 百分位 20.0 秒（样本不足 20 个，就是最大值）",
            "    verifying：样本数 1；中位数 5.0 秒；第 95 百分位 5.0 秒（样本不足 20 个，就是最大值）",
            "    compiling：样本数 4；中位数 2.0 秒；第 95 百分位 5.0 秒（样本不足 20 个，就是最大值）",
            "",
        ])
        # 按阶段的几行接在第一节原有的行后面（原有的行由已有用例逐条核对）。
        self.assertEqual(
            lines[start - 1], "  缺建索引阶段时间的任务 1 个：按建索引 0 秒算，不含建索引的耗时等于总耗时"
        )

    def test_unknown_phase_names_follow_the_four_in_alphabetical_order(self) -> None:
        # 两个别的名字的开始时间顺序和字母序相反；报表按字母序，不按开始时间。
        self.phased_job({"indexing": 0, "zeta": 1, "recalling": 2, "alpha": 3, "judging": 4, "compiling": 5}, 6)
        report = self.report()
        self.assertEqual(list(report.phase_durations), ["indexing", "recalling", "judging", "compiling", "alpha", "zeta"])
        self.assertEqual({phase: stats.p50 for phase, stats in report.phase_durations.items()},
                         {"indexing": 1.0, "zeta": 1.0, "recalling": 1.0, "alpha": 1.0, "judging": 1.0, "compiling": 1.0})

    def test_twenty_samples_drop_the_small_sample_note(self) -> None:
        for index in range(20):
            self.phased_job({"indexing": 0, "recalling": 1, "judging": 2, "compiling": 3}, 4 + index)
        report = self.report()
        compiling = report.phase_durations["compiling"]
        self.assertEqual((compiling.count, compiling.p50, compiling.p95), (20, 10.0, 19.0))  # 1..20：第 10、19 个
        self.assertIn("    compiling：样本数 20；中位数 10.0 秒；第 95 百分位 19.0 秒", self.text())
        self.assertNotIn("样本不足", self.text())

    def test_no_done_jobs_means_no_phase_block(self) -> None:
        self.phased_job({"indexing": 0}, 5, status=AnalysisJobStatus.FAILED)
        report = self.report()
        self.assertEqual((report.phase_durations, report.jobs_without_phases), ({}, 0))
        self.assertNotIn("按阶段", self.text())

    def test_sample_db_phases_match_its_offsets(self) -> None:
        # `build_sample_db` 的任务：阶段从开始执行时进 indexing，recalling、judging 各 1 秒，compiling 到结束。
        build_sample_db(self.root / "sample")
        report = ur.build_report(self.root / "sample" / "data" / "knowledge_steward.sqlite3",
                                 code_version=lambda: CODE_VERSION, worktree_dirty=lambda: False)
        self.assertEqual(list(report.phase_durations), ["indexing", "recalling", "judging", "compiling"])
        self.assertEqual(report.phase_durations["recalling"].count, 21)
        self.assertEqual((report.phase_durations["judging"].p50, report.phase_durations["judging"].p95), (1.0, 1.0))
        self.assertEqual(report.jobs_without_phases, 0)


# ---------------------------------------------------------------- 口径 9：查证（E3b2）


def verify_counts(escalated: int, changed: int, incomplete: int, blocked: int) -> dict:
    """E3b2 的查证计数（交了结果的 = 送去的 − 没交结果的）。"""
    return {
        "pairs_escalated": escalated,
        "verify_delivered": escalated - incomplete,
        "verify_changed": changed,
        "verify_incomplete": incomplete,
        "verify_retreat_blocked": blocked,
    }


class VerifyCountTests(_Base):
    LINE = "  查证：送去查证的章节对合计 5；其中改了关系的 1，没交结果的 1，撤回没有凭据、被防线拦下的 1"

    def test_totals_with_jobs_without_the_counts_taken_as_zero(self) -> None:
        self.db.job(note=SECRET_PATHS[0], extra_counts=verify_counts(3, 1, 1, 0))
        self.db.job(note=SECRET_PATHS[1], extra_counts=verify_counts(2, 0, 0, 1))
        self.db.job(note=SECRET_PATHS[2], extra_counts=verify_counts(0, 0, 0, 0))  # 查证开着，没有要查的对
        self.db.job(note=SECRET_PATHS[2])  # 老版本或查证关着：没有这几个键，按 0 算
        self.db.job(note=SECRET_PATHS[0], status=AnalysisJobStatus.FAILED, error_code="chat_unavailable",
                    extra_counts=verify_counts(9, 9, 9, 9))  # 失败的任务不算
        summary = self.report().verify
        self.assertEqual((summary.jobs_with_counts, summary.jobs_without_counts), (3, 1))
        self.assertEqual(summary.totals, {"pairs_escalated": 5, "verify_changed": 1, "verify_incomplete": 1,
                                          "verify_retreat_blocked": 1})
        lines = ur.render_report(self.report())
        line = self.LINE + "（没有查证计数的任务 1 个，老版本的代码跑的或查证关着，按 0 算）"
        self.assertIn(line, lines)
        # 第一节末尾：接在按阶段的几行后面。
        position = lines.index(line)
        self.assertTrue(lines[position - 1].startswith("    compiling："), lines[position - 1])
        self.assertEqual(lines[position + 1:position + 3], ["", "二、审批时间（样本里有决定时间且计时不为空的条目；中位数取中间两个的平均）"])

    def test_every_job_with_the_counts_needs_no_note(self) -> None:
        self.db.job(note=SECRET_PATHS[0], extra_counts=verify_counts(3, 1, 1, 0))
        self.db.job(note=SECRET_PATHS[1], extra_counts=verify_counts(2, 0, 0, 1))
        self.assertIn(self.LINE + "\n", self.text() + "\n")  # 行尾没有“按 0 算”的说明

    def test_old_jobs_only_leave_the_report_as_it_was(self) -> None:
        """【测】只有旧任务（没有查证计数、没有 verifying 阶段）时报表输出不变：没有查证的一行，阶段顺序照旧。"""
        build_sample_db(self.root / "sample")
        report = ur.build_report(self.root / "sample" / "data" / "knowledge_steward.sqlite3",
                                 code_version=lambda: CODE_VERSION, worktree_dirty=lambda: False)
        self.assertIsNone(report.verify)
        self.assertEqual(list(report.phase_durations), ["indexing", "recalling", "judging", "compiling"])
        self.assertNotIn("查证", "\n".join(ur.render_report(report)))


# ---------------------------------------------------------------- 口径 10（E4b1）：判断缓存和重启后接着做


LEDGER_PRICES = {
    "currency": "CNY",
    "models": {CHAT_MODEL: {"input_per_mtok": 2.0, "cached_input_per_mtok": 0.5, "output_per_mtok": 8.0}},
}


def ledger_rows(sent: int, hits: int, *, failed: int = 0) -> list[UsageRecord]:
    """一个任务的账本：真的发出去的对话行 `sent` 条（其中 `failed` 条失败重试）、判断缓存命中的 `hits` 条（零 token，
    带 `cache_hit`），再加一条向量行。"""
    started = T0
    rows = [
        UsageRecord(call_id=f"real-{index}", run_id="r", system="B", kind="chat", provider="fake", model=CHAT_MODEL,
                    input_tokens=1000, output_tokens=100, status="failed" if index < failed else "ok",
                    latency_ms=20_000, started_at=started)
        for index in range(sent)
    ]
    rows += [
        UsageRecord(call_id=f"hit-{index}", run_id="r", system="B", kind="chat", provider="fake", model=CHAT_MODEL,
                    status="ok", latency_ms=2, flags=["cache_hit"], cached_from=f"real-{index}", started_at=started)
        for index in range(hits)
    ]
    rows.append(UsageRecord(call_id="emb", run_id="r", system="index", kind="embedding", provider="fake",
                            model="fake-embed", input_tokens=50, status="ok", started_at=started))
    return rows


def from_ledger(rows: list[UsageRecord], **extra: int) -> dict:
    """这份账本记成任务时的用量列和计数（和执行器同一套函数：`usage_from_ledger` 不数命中的行，命中数另记）。"""
    return {
        "job_usage": job_usage(usage_from_ledger(rows, prices=LEDGER_PRICES)),
        "extra_counts": {"chat_cache_hits": count_cache_hits(rows), **extra},
    }


class CacheSectionTests(_Base):
    SECTION = (
        "七、判断缓存和重启后接着做（E4；命中率 = 命中的对话行 ÷（命中的 + 真的发出去的对话行），发出去的含失败重试的每一次）"
    )

    def test_hit_rate_from_ledgers_with_hit_rows_in_total_and_per_day(self) -> None:
        """【测】造几份有命中行的账本：报表里的命中行数、真的发出去的行数和命中率对（合计、按提交日期）；自动接着做过的
        和 `fresh` 的任务数对；命中的行不算进任务的对话次数和费用。"""
        day1, day2 = T0, T0 + timedelta(days=1)
        first = ledger_rows(sent=3, hits=2, failed=1)
        second = ledger_rows(sent=1, hits=4)
        self.db.job(requested_at=day1, **from_ledger(first))
        resumed_fresh = self.db.job(requested_at=day2, note=SECRET_PATHS[1], **from_ledger(second, resumes=1, fresh=1))
        self.db.job(requested_at=day2 + timedelta(hours=1), job_usage=usage(chat_calls=5))  # 缓存关着：没有命中计数
        self.db.job(requested_at=day2, status=AnalysisJobStatus.FAILED, error_code="interrupted",
                    extra_counts={"resumes": 2})
        report = self.report()
        summary = report.cache
        self.assertEqual((summary.jobs_with_counts, summary.jobs_without_counts), (2, 1))
        self.assertEqual((summary.total.hits, summary.total.sent), (6, 4))
        self.assertAlmostEqual(summary.total.ratio, 0.6)
        self.assertEqual(summary.resumed, {"done": 1, "failed": 1, "unfinished": 0})
        self.assertEqual(summary.fresh_jobs, 1)
        connection = connect_sqlite(self.db.path)
        try:
            row = connection.execute(
                "SELECT chat_calls, cost FROM analysis_job WHERE job_id = ?;", (resumed_fresh,)
            ).fetchone()
        finally:
            connection.close()
        self.assertEqual((row["chat_calls"], row["cost"]), (1, 0.0028))  # 4 条命中的行不算次数、不花钱

        lines = ur.render_report(report)
        start = lines.index(self.SECTION)
        self.assertEqual(lines[start - 1], "")
        self.assertEqual(
            lines[start + 1:],
            [
                "  带命中计数的完成任务 2 个；没有的 1 个（老版本的代码跑的或缓存关着，不算进来，也不当成 0）",
                "  合计：命中 6 行，真的发出去 4 行，命中率 60.0%",
                "  按天（任务的提交日期，UTC）：",
                "    2026-12-01：1 个任务，命中 2 行，真的发出去 3 行，命中率 40.0%",
                "    2026-12-02：1 个任务，命中 4 行，真的发出去 1 行，命中率 80.0%",
                "  后端重启后自动接着做过的任务 2 个（现在完成 1，失败 1，未结束 0）；“重新分析（不用上次的结果）”的任务 1 个",
            ],
        )

    def test_zero_denominator_says_no_number(self) -> None:
        self.db.job(**from_ledger(ledger_rows(sent=0, hits=0)))
        self.assertIn("  合计：命中 0 行，真的发出去 0 行，命中率 没有数", self.text())

    def test_only_resumed_or_fresh_jobs_without_hit_counts(self) -> None:
        self.db.job(extra_counts={"resumes": 1})
        lines = ur.render_report(self.report())
        start = lines.index(self.SECTION)
        self.assertEqual(
            lines[start + 1:],
            [
                "  带命中计数的完成任务 0 个；没有的 1 个（老版本的代码跑的或缓存关着，不算进来，也不当成 0）",
                "  后端重启后自动接着做过的任务 1 个（现在完成 1，失败 0，未结束 0）；“重新分析（不用上次的结果）”的任务 0 个",
            ],
        )

    def test_without_any_of_the_keys_the_report_is_as_before(self) -> None:
        """【测】没有命中计数、没有接着做过的、没有 `fresh` 的库：没有第七节，报表最后仍是第六节（其余各节的用例不变）。"""
        build_sample_db(self.root / "sample")
        report = ur.build_report(self.root / "sample" / "data" / "knowledge_steward.sqlite3",
                                 code_version=lambda: CODE_VERSION, worktree_dirty=lambda: False)
        self.assertIsNone(report.cache)
        lines = ur.render_report(report)
        self.assertNotIn("七、", "\n".join(lines))
        self.assertNotIn("判断缓存", "\n".join(lines))
        self.assertTrue(lines[-1].startswith("    规则版（"), lines[-1])


# ---------------------------------------------------------------- 口径 11：小模型分流（M4d）


def small_model_counts(sections: int, taken: int, ms: int, fallback: int = 0, judged: int | None = None) -> dict:
    return {"small_model_sections": sections, "small_model_taken": taken, "small_model_ms": ms,
            "small_model_fallback": fallback, "sections_judged": sections if judged is None else judged}


class SmallModelSectionTests(_Base):
    SECTION = "八、小模型分流（M4d；完成的任务里开关开着时跑的；接走一个新章节就少发一次初判，小模型不花钱）"

    def test_taken_sections_seconds_and_fallbacks(self) -> None:
        self.db.job(extra_counts=small_model_counts(4, 3, 2500))
        self.db.job(note=SECRET_PATHS[1], extra_counts=small_model_counts(6, 2, 1500))
        self.db.job(note=SECRET_PATHS[1], extra_counts=small_model_counts(0, 0, 31_000, fallback=7, judged=5))
        self.db.job(note=SECRET_PATHS[2], extra_counts=small_model_counts(0, 0, 20, fallback=1, judged=2))
        self.db.job(note=SECRET_PATHS[2], extra_counts=small_model_counts(0, 0, 10, fallback=99, judged=1))
        self.db.job(extra_counts={"sections_judged": 3})  # 开关关着：没有这几个键
        self.db.job(status=AnalysisJobStatus.FAILED, error_code="interrupted",
                    extra_counts=small_model_counts(9, 9, 100))  # 失败的任务不算
        report = self.report()
        summary = report.small_model
        self.assertEqual((summary.jobs_with_counts, summary.jobs_without_counts, summary.notes), (5, 1, 3))
        self.assertEqual((summary.sections, summary.taken, summary.judged), (10, 5, 18))
        lines = ur.render_report(report)
        start = lines.index(self.SECTION)
        self.assertEqual(lines[start - 1], "")
        self.assertEqual(
            lines[start + 1:],
            [
                "  带小模型计数的任务 5 个（3 篇笔记）；没有的 1 个（开关关着或老版本的代码跑的，不算进来，也不当成 0）",
                "  新章节：小模型看过 10 个，接走 5 个，占看过的 5/10（50.0%）、占这些任务判断过的全部新章节的 5/18（27.8%）",
                "  本地这一步的用时（每个任务，含需要时的加载）：中位数 1.5 秒；第 95 百分位 31.0 秒（样本不足 20 个，就是最大值）；"
                "最大 31.0 秒；合计 35.0 秒",
                "  退回强模型的任务 3 个（打分超时 ×1、没装依赖 ×1、编号 99（认不出） ×1）",
            ],
        )

    def test_without_the_keys_the_report_is_as_before(self) -> None:
        build_sample_db(self.root / "sample")
        report = ur.build_report(self.root / "sample" / "data" / "knowledge_steward.sqlite3",
                                 code_version=lambda: CODE_VERSION, worktree_dirty=lambda: False)
        self.assertIsNone(report.small_model)
        self.assertNotIn("八、", "\n".join(ur.render_report(report)))


# ---------------------------------------------------------------- 口径 2：审批时间


class ApprovalTimeTests(_Base):
    def test_by_relation_count_mean_median(self) -> None:
        self.db.analysed([item("merge", "applied", 60_000), item("merge", "rejected", 20_000),
                          item("supersede", "applied", 30_000), item("link", "skipped", 5_000)])
        self.db.analysed([item("merge", "approved", 10_000), item("link", "applied", 7_000)])
        report = self.report()
        merge = report.by_relation["merge"]
        self.assertEqual((merge.count, merge.total_ms, merge.mean_ms, merge.median_ms), (3, 90_000, 30_000, 20_000))
        link = report.by_relation["link"]
        self.assertEqual((link.count, link.mean_ms, link.median_ms), (2, 6_000, 6_000))  # 偶数个：中间两个的平均
        self.assertEqual(report.by_relation["supersede"].count, 1)
        self.assertIn("合并：3 条，平均 30.0 秒，中位数 20.0 秒", self.text())

    def test_decision_counts(self) -> None:
        self.db.analysed([item("merge", "applied"), item("link", "stale"), item("link", "failed"),
                          item("supersede", "partial"), item("link", "approved"),
                          item("merge", "rejected"), item("link", "rejected"), item("link", "skipped")])
        report = self.report()
        self.assertEqual(report.by_decision, {"approve": 5, "reject": 2, "skip": 1})
        self.assertIn("按决定：批准 5，拒绝 2，跳过 1，其他 0", self.text())

    def test_undecided_and_untimed_items_are_not_timed(self) -> None:
        self.db.analysed([
            item("merge", "applied", 30_000),
            item("link", "pending", None, decided=False),  # 没决定
            item("link", "applied", None),  # 决定了但没有计时
            item("link", "pending", 9_000, decided=False),  # 有计时没有决定时间
            item("none", "recorded", None, decided=False),
            item("merge", "failed", None, decided=False),  # 编译失败
        ], items_pending=4)
        report = self.report()
        self.assertEqual(report.all_items.count, 1)
        self.assertEqual(report.all_items.total_ms, 30_000)
        self.assertEqual(report.undecided_items, 1)
        self.assertEqual(report.incomplete_items, 2)
        self.assertIn("样本里还没决定的 1 条；缺决定时间或计时的 2 条", self.text())

    def test_items_outside_the_sample_are_left_out(self) -> None:
        self.db.analysed([item("link", "applied", 10_000)])
        self.db.proposal([item("merge", "applied", 500_000)])  # 没有任务指向它
        failed_proposal = self.db.proposal([item("merge", "applied", 400_000)])
        self.db.job(status=AnalysisJobStatus.FAILED, proposal_id=failed_proposal, error_code="exception")
        report = self.report()
        self.assertEqual(report.all_items.total_ms, 10_000)
        self.assertEqual(report.timed_items_outside_sample, 2)


class DecisionByRelationTests(_Base):
    """W11：每种关系的那一行后面带上按决定的计数。"""

    def test_each_relation_line_ends_with_its_decision_counts(self) -> None:
        self.db.analysed([
            item("link", "applied", 10_000), item("link", "rejected", 6_000), item("link", "skipped", 2_000),
            item("link", "stale", 4_000), item("merge", "approved", 30_000),
            item("link", "pending", None, decided=False),  # 没决定的不计
        ])
        report = self.report()
        self.assertEqual(report.by_relation_decision["link"], {"approve": 2, "reject": 1, "skip": 1})
        self.assertEqual(report.by_relation_decision["merge"], {"approve": 1})
        self.assertEqual(report.by_relation_decision["supersede"], {})
        text = self.text()
        self.assertIn("  互链：4 条，平均 5.5 秒，中位数 5.0 秒；批准 2，拒绝 1，跳过 1\n", text + "\n")
        self.assertIn("  合并：1 条，平均 30.0 秒，中位数 30.0 秒；批准 1，拒绝 0，跳过 0\n", text + "\n")
        self.assertIn("  取代：0 条，平均 无，中位数 无；批准 0，拒绝 0，跳过 0\n", text + "\n")
        # 合计的“按决定”一行照旧。
        self.assertIn("  按决定：批准 3，拒绝 1，跳过 1，其他 0", text)

    def test_unknown_statuses_show_up_as_other_only_when_there_are_some(self) -> None:
        self.db.analysed([item("link", "applied", 1_000), item("link", "recorded", 3_000)])
        text = self.text()
        self.assertIn("  互链：2 条，平均 2.0 秒，中位数 2.0 秒；批准 1，拒绝 0，跳过 0，其他 1", text)
        self.assertIn("  合并：0 条，平均 无，中位数 无；批准 0，拒绝 0，跳过 0\n", text + "\n")


# ---------------------------------------------------------------- 口径 6：互链规则（W11）


class LinkRuleCountTests(_Base):
    def test_totals_per_note_averages_and_thresholds(self) -> None:
        self.db.job(note=SECRET_PATHS[0], extra_counts=link_counts(1, 2, 0, 3))
        self.db.job(note=SECRET_PATHS[1], extra_counts=link_counts(0, 1, 1, 0))
        self.db.job(note=SECRET_PATHS[0], extra_counts=link_counts(0, 0, 0, 1, pct=80))  # 同一篇再分析一次
        self.db.job(note=SECRET_PATHS[2])  # 老版本：没有这几个键
        self.db.job(note=SECRET_PATHS[2], status=AnalysisJobStatus.FAILED, error_code="chat_unavailable",
                    extra_counts=link_counts(9, 9, 9, 9))  # 失败的任务不算
        summary = self.report().link_rules
        self.assertEqual((summary.jobs_with_counts, summary.jobs_without_counts, summary.notes), (3, 1, 2))
        self.assertEqual(summary.totals, {"links_already_linked": 1, "links_low_confidence": 3, "links_diary": 1,
                                          "links_same_old_note": 4})
        self.assertEqual(summary.thresholds, {60: 2, 80: 1})
        text = self.text()
        self.assertIn("五、互链规则（完成的任务；被规则去掉的互链不建条目，这里是去掉的对数）", text)
        self.assertIn("  有规则计数的任务 3 个（2 篇笔记）；没有的 1 个（老版本的代码跑的，不算进下面的数，也不当成 0）", text)
        self.assertIn(
            "  已有链接（P1）：合计 1，每篇 0.50；把握低于门槛（P2）：合计 3，每篇 1.50；流水账之间（P3）：合计 1，每篇 0.50；"
            "同一篇旧笔记只留一条（P4）：合计 4，每篇 2.00（每篇 = 合计 ÷ 2 篇）",
            text,
        )
        self.assertIn("  用过的门槛：0.60 ×2、0.80 ×1", text)

    def test_old_jobs_are_not_counted_as_zero(self) -> None:
        self.db.job(note=SECRET_PATHS[0], extra_counts=link_counts(0, 2, 0, 0))
        self.db.job(note=SECRET_PATHS[1])  # 老版本
        self.db.job(note=SECRET_PATHS[2], extra_counts={"links_low_confidence": 5})  # 缺键：也算没有
        text = self.text()
        self.assertIn("有规则计数的任务 1 个（1 篇笔记）；没有的 2 个", text)
        self.assertIn("把握低于门槛（P2）：合计 2，每篇 2.00", text)  # 不是 2 ÷ 3 篇
        self.assertIn("用过的门槛：0.60 ×1", text)

    def test_only_old_jobs(self) -> None:
        self.db.job(note=SECRET_PATHS[0])
        self.db.job(note=SECRET_PATHS[1], items_pending=None)
        summary = self.report().link_rules
        self.assertEqual((summary.jobs_with_counts, summary.jobs_without_counts), (0, 2))
        text = self.text()
        self.assertIn("  有规则计数的任务 0 个；没有的 2 个（老版本的代码跑的，不算进下面的数，也不当成 0）；没有可报的数字", text)
        self.assertNotIn("合计 0", text)

    def test_no_done_jobs(self) -> None:
        self.db.job(status=AnalysisJobStatus.FAILED, error_code="interrupted")
        lines = ur.render_report(self.report())
        start = lines.index("五、互链规则（完成的任务；被规则去掉的互链不建条目，这里是去掉的对数）")
        self.assertEqual(lines[start:start + 2], [
            "五、互链规则（完成的任务；被规则去掉的互链不建条目，这里是去掉的对数）", "  没有完成的任务",
        ])  # W13 在后面加了第六节，所以不再是最后两行


# ---------------------------------------------------------------- 口径 7：互链取舍（W13）


def link(status: str, ms: int | None = 1000, *, decided: bool = True) -> dict:
    return item("link", status, ms, decided=decided)


class LinkSelectTests(_Base):
    def test_mixed_old_and_new_jobs_counts_and_averages(self) -> None:
        self.db.job(note=SECRET_PATHS[0], extra_counts=select_counts(1, 5, 2))
        self.db.job(note=SECRET_PATHS[1], extra_counts=select_counts(1, 3, 1, failed=1))
        self.db.job(note=SECRET_PATHS[0], extra_counts=select_counts(0, 0, 0))  # 同一篇再分析一次，开关关着
        self.db.job(note=SECRET_PATHS[2])  # 老版本
        self.db.job(note=SECRET_PATHS[2], extra_counts={"links_select_on": 1, "links_select_input": 9})  # 缺键：也算没有
        self.db.job(note=SECRET_PATHS[2], status=AnalysisJobStatus.FAILED, error_code="chat_unavailable",
                    extra_counts=select_counts(1, 9, 9))  # 失败的任务不算
        summary = self.report().link_select
        self.assertEqual((summary.jobs_with_counts, summary.jobs_without_counts, summary.notes), (3, 2, 2))
        self.assertEqual((summary.switch_on, summary.failed), (2, 1))
        self.assertEqual((summary.input_total, summary.not_selected_total), (8, 3))
        text = self.text()
        self.assertIn("六、互链取舍（W13；完成的任务；没留的互链不建条目，这里是没留的对数）", text)
        self.assertIn("  有取舍计数的任务 3 个（2 篇笔记）；没有的 2 个（老版本的代码跑的，不算进下面的合计，也不当成 0）", text)
        self.assertIn("  开关开着的任务 2 个；其中取舍失败、退回规则版的 1 个", text)
        self.assertIn(
            "  送去取舍的互链对数：合计 8，每篇 4.00；取舍后没留的：合计 3，每篇 1.50（每篇 = 合计 ÷ 2 篇）", text
        )

    def test_switch_off_and_failed_jobs_are_the_rule_group(self) -> None:
        on = self.db.analysed([link("applied"), link("rejected")], note=SECRET_PATHS[0], extra_counts=select_counts(1, 4, 2))
        self.db.analysed([link("applied")], note=SECRET_PATHS[1], extra_counts=select_counts(0, 0, 0))  # 开关关着
        self.db.analysed([link("rejected")], note=SECRET_PATHS[2], extra_counts=select_counts(1, 2, 0, failed=1))  # 失败退回
        self.assertTrue(on)
        summary = self.report().link_select
        self.assertEqual((summary.select_group.jobs, summary.select_group.approve, summary.select_group.reject), (1, 1, 1))
        self.assertEqual((summary.rule_group.jobs, summary.rule_group.approve, summary.rule_group.reject), (2, 1, 1))

    def test_old_jobs_are_the_rule_group(self) -> None:
        self.db.analysed([link("applied"), link("skipped", 500)], note=SECRET_PATHS[0])  # 老版本
        self.db.analysed([link("approved")], note=SECRET_PATHS[1], extra_counts={"links_select_on": 1})  # 缺键
        summary = self.report().link_select
        self.assertEqual(summary.select_group, ur.TickRatio(jobs=0))
        self.assertEqual((summary.rule_group.jobs, summary.rule_group.approve, summary.rule_group.skip), (2, 2, 1))

    def test_tick_ratio_and_skips_per_group(self) -> None:
        self.db.analysed(
            [link("applied"), link("approved"), link("stale"), link("rejected"), link("skipped", 300), link("skipped", 300)],
            note=SECRET_PATHS[0], extra_counts=select_counts(1, 6, 1),
        )
        self.db.analysed(
            [link("applied"), link("rejected"), link("rejected"), link("rejected"), link("skipped", 300)],
            note=SECRET_PATHS[1], extra_counts=select_counts(0, 0, 0),
        )
        # 不是互链的条目、没决定的互链、状态认不出的互链：不进 a、b、跳过
        self.db.analysed(
            [item("merge", "applied"), item("supersede", "rejected"), link("pending", None, decided=False), link("recorded", None, decided=False)],
            note=SECRET_PATHS[2], extra_counts=select_counts(1, 1, 0),
        )
        summary = self.report().link_select
        self.assertEqual(
            (summary.select_group.approve, summary.select_group.reject, summary.select_group.skip,
             summary.select_group.pending, summary.select_group.other),
            (3, 1, 2, 1, 1),
        )
        self.assertEqual((summary.rule_group.approve, summary.rule_group.reject, summary.rule_group.skip), (1, 3, 1))
        text = self.text()
        self.assertIn(
            "    取舍版（2 个任务）：勾了 3 条，清单看过没勾 1 条，比例 75.0%（勾了 ÷ (勾了 + 看过没勾)）；"
            "清单没打开过（跳过）2 条；还没决定 1 条、没有决定记录（生成时就没法自动改）或状态认不出 1 条，都不算进上面的数", text,
        )
        self.assertIn(
            "    规则版（1 个任务）：勾了 1 条，清单看过没勾 3 条，比例 25.0%（勾了 ÷ (勾了 + 看过没勾)）；"
            "清单没打开过（跳过）1 条", text,
        )

    def test_items_never_decided_are_not_ticks(self) -> None:
        """主控审查补的：生成时就编译失败的互链状态是 failed，但没有决定时间，不能算“勾了”；
        批准后才失败或过期的（有决定时间）照旧算勾了。"""
        self.db.analysed(
            [link("failed", None, decided=False), link("stale", None, decided=False), link("failed"), link("stale"),
             link("rejected")],
            note=SECRET_PATHS[0], extra_counts=select_counts(1, 5, 0),
        )
        group = self.report().link_select.select_group
        self.assertEqual((group.approve, group.reject, group.skip, group.pending, group.other), (2, 1, 0, 0, 2))
        self.assertIn("比例 66.7%", self.text())

    def test_zero_denominator_says_no_data_yet(self) -> None:
        self.db.analysed([link("skipped", 300), link("skipped", 300)], note=SECRET_PATHS[0], extra_counts=select_counts(1, 2, 0))
        self.db.analysed([], note=SECRET_PATHS[1], extra_counts=select_counts(0, 0, 0))
        text = self.text()
        self.assertIn("    取舍版（1 个任务）：勾了 0 条，清单看过没勾 0 条，比例 还没有数（勾了 ÷ (勾了 + 看过没勾)）；"
                      "清单没打开过（跳过）2 条", text)
        self.assertIn("    规则版（1 个任务）：勾了 0 条，清单看过没勾 0 条，比例 还没有数", text)
        self.assertNotIn("0.0%", text)

    def test_without_any_job_that_has_the_keys(self) -> None:
        self.db.analysed([link("applied"), link("rejected"), link("rejected")], note=SECRET_PATHS[0])
        self.db.job(note=SECRET_PATHS[1])
        text = self.text()
        self.assertIn("  有取舍计数的任务 0 个；没有的 2 个（老版本的代码跑的，不算进下面的合计，也不当成 0）；没有可报的取舍数字", text)
        self.assertNotIn("开关开着的任务", text)
        self.assertIn("    取舍版（0 个任务）：勾了 0 条，清单看过没勾 0 条，比例 还没有数", text)
        self.assertIn("    规则版（2 个任务）：勾了 1 条，清单看过没勾 2 条，比例 33.3%", text)

    def test_no_done_jobs(self) -> None:
        self.db.job(status=AnalysisJobStatus.FAILED, error_code="interrupted", extra_counts=select_counts(1, 1, 1))
        lines = ur.render_report(self.report())
        self.assertEqual(lines[-2:], ["六、互链取舍（W13；完成的任务；没留的互链不建条目，这里是没留的对数）", "  没有完成的任务"])

    def test_items_of_failed_jobs_and_orphan_proposals_are_left_out(self) -> None:
        self.db.proposal([link("applied")])  # 不属于任何任务
        self.db.analysed([link("rejected")], note=SECRET_PATHS[0], extra_counts=select_counts(1, 1, 0))
        self.db.analysed([link("applied")], note=SECRET_PATHS[1], status=AnalysisJobStatus.FAILED, error_code="exception",
                         extra_counts=select_counts(1, 1, 0))
        summary = self.report().link_select
        self.assertEqual((summary.select_group.approve, summary.select_group.reject), (0, 1))
        self.assertEqual(summary.rule_group, ur.TickRatio(jobs=0))


# ---------------------------------------------------------------- 口径 3：【T_100】


class T100Tests(_Base):
    def test_formula_and_breakdown(self) -> None:
        self.db.analysed([item("merge", "applied", 90_000), item("link", "applied", 30_000)],
                         note=SECRET_PATHS[0], items_pending=2)
        self.db.analysed([item("supersede", "rejected", 60_000)], note=SECRET_PATHS[1], items_pending=1)
        self.db.job(note=SECRET_PATHS[2], items_pending=0)  # 没有可提的内容
        self.db.job(note=SECRET_PATHS[2], items_pending=0)  # 同一篇再分析一次：篇数还是 3
        report = self.report()
        self.assertEqual(report.notes, 3)
        self.assertEqual(report.duration.count, 4)
        self.assertAlmostEqual(report.t100_minutes, 100 * 180_000 / 3 / 60000)  # 100 分钟
        self.assertEqual(report.generated_pending_items, 3)
        text = self.text()
        self.assertIn("= 100 × 180,000 ÷ 3 ÷ 60000 = 100.00 分钟", text)
        self.assertIn("每篇平均待审条目：1.00 条（分析时生成的待审条目 3 条 ÷ 3 篇）", text)
        self.assertIn("合并 每篇 0.33 条 × 平均 90.0 秒；取代 每篇 0.33 条 × 平均 60.0 秒；互链 每篇 0.33 条 × 平均 30.0 秒", text)
        self.assertNotIn("偏低", text)

    def test_undecided_items_flag_t100_as_low(self) -> None:
        self.db.analysed([item("merge", "applied", 60_000), item("link", "pending", None, decided=False)])
        text = self.text()
        self.assertIn("= 100.00 分钟", text)
        self.assertIn("还有 1 条待审条目没有决定（不计时），【T_100】偏低", text)

    def test_missing_pending_count_is_reported(self) -> None:
        self.db.job(items_pending=None)
        self.assertIn("1 个任务没有这个计数", self.text())


# ---------------------------------------------------------------- 口径 4：费用


class CostTests(_Base):
    def test_cost_per_100_notes(self) -> None:
        self.db.job(note=SECRET_PATHS[0], job_usage=usage(cost=0.08))
        self.db.job(note=SECRET_PATHS[0], job_usage=usage(cost=0.04))
        self.db.job(note=SECRET_PATHS[1], job_usage=usage(cost=0.06))
        report = self.report()
        self.assertTrue(report.cost.complete)
        self.assertAlmostEqual(report.cost.total, 0.18)
        self.assertIn("每百篇费用：9.0000 CNY（完成的任务费用之和 0.1800 CNY ÷ 2 篇 × 100）", self.text())

    def test_unpriced_calls_make_cost_incomplete_not_zero(self) -> None:
        self.db.job(note=SECRET_PATHS[0], job_usage=usage(cost=0.05, unpriced_calls=0))
        self.db.job(note=SECRET_PATHS[1], job_usage=usage(cost=0.0, unpriced_calls=4))
        report = self.report()
        self.assertFalse(report.cost.complete)
        self.assertEqual(report.cost.unpriced_calls, 4)
        text = self.text()
        self.assertIn("每百篇费用：不完整（4 次调用没有价格，没有按 0 算）", text)
        self.assertIn("只是下限，不能当作每百篇费用", text)
        self.assertNotIn("每百篇费用：2.5000", text)

    def test_missing_cost_or_mixed_currency_is_incomplete(self) -> None:
        self.db.job(note=SECRET_PATHS[0], job_usage=usage(cost=None))
        self.assertIn("每百篇费用：不完整（1 个任务没有费用记录）", self.text())
        self.db.job(note=SECRET_PATHS[1], job_usage=usage(cost_currency="USD"))
        text = self.text()
        self.assertIn("任务之间币种不一致，不能相加", text)
        self.assertNotIn("只是下限", text)

    def test_failed_job_cost_is_reported_separately(self) -> None:
        self.db.job(job_usage=usage(cost=0.10))
        self.db.job(status=AnalysisJobStatus.FAILED, error_code="chat_unavailable",
                    job_usage=usage(cost=0.02, unpriced_calls=2))
        report = self.report()
        self.assertAlmostEqual(report.cost.total, 0.10)
        self.assertIn("失败的任务另外花了 0.0200 CNY（另有 2 次调用没有价格），没有算进每百篇费用", self.text())

    def test_calls_and_tokens_per_note(self) -> None:
        self.db.job(note=SECRET_PATHS[0], job_usage=usage(chat_calls=2, embedding_calls=10, input_tokens=4000,
                                                         cached_input_tokens=1000, output_tokens=600))
        self.db.job(note=SECRET_PATHS[1], job_usage=usage(chat_calls=3, embedding_calls=0, input_tokens=2000,
                                                         cached_input_tokens=0, output_tokens=400))
        self.assertIn(
            "每篇平均：对话 2.5 次，向量 5.0 次；输入 3,000 token（其中缓存命中 500），输出 500 token",
            self.text(),
        )


# ---------------------------------------------------------------- 口径 5：头部、空库、只读、不泄露内容


class HeaderTests(_Base):
    def test_header_fields(self) -> None:
        self.db.job(requested_at=T0 + timedelta(hours=2))
        self.db.job(requested_at=T0, note=SECRET_PATHS[1])
        self.db.job(requested_at=T0 + timedelta(hours=5), status=AnalysisJobStatus.FAILED, error_code="interrupted")
        lines = ur.render_report(self.report(dirty=True))
        self.assertEqual(lines[1], f"代码版本：{CODE_VERSION}；工作区有没有未提交的改动：有")
        self.assertEqual(lines[2], f"库文件：{self.db.path}")
        self.assertEqual(lines[3], f"表结构版本：{SCHEMA_VERSION}")
        self.assertEqual(lines[4], "统计范围（任务的提交时间）：2026-12-01 08:00:00 UTC 至 2026-12-01 13:00:00 UTC")
        self.assertTrue(lines[5].startswith("样本数：分析任务 3 个（完成 2，失败 1，未结束 0）；完成分析的笔记 2 篇；"))
        self.assertIn(f"模型 {CHAT_MODEL} ×2；提示词 b_v2 ×2；代码 {CODE_VERSION} ×2", lines[6])

    def test_unknown_code_version_and_worktree(self) -> None:
        text = self.text(code_version=None, dirty=None)
        self.assertIn("代码版本：未知；工作区有没有未提交的改动：未知", text)

    def test_git_worktree_dirty_outside_a_repository_is_unknown(self) -> None:
        self.assertIsNone(ur.git_worktree_dirty(self.root))

    def test_empty_database(self) -> None:
        report = self.report()
        self.assertEqual((report.jobs_total, report.notes, report.all_items.count), (0, 0, 0))
        text = self.text()
        self.assertIn("统计范围（任务的提交时间）：无 至 无", text)
        self.assertIn("样本数：分析任务 0 个（完成 0，失败 0，未结束 0）；完成分析的笔记 0 篇；已决定并计时的条目 0 条", text)
        self.assertIn("【T_100】：无", text)
        self.assertIn("每百篇费用：无", text)

    def test_database_without_job_table(self) -> None:
        path = self.root / "old.sqlite3"
        sqlite3.connect(path).close()
        report = ur.build_report(path, code_version=lambda: None, worktree_dirty=lambda: None)
        self.assertFalse(report.has_job_table)
        self.assertIn("库里没有分析任务表 analysis_job", "\n".join(ur.render_report(report)))


class SafetyTests(_Base):
    def test_output_has_no_note_paths_or_text(self) -> None:
        build_sample_db(self.root / "sample")
        for path in SECRET_PATHS:
            self.db.analysed([item("merge", "applied", 1000), item("link", "pending", None, decided=False)], note=path)
        self.db.job(status=AnalysisJobStatus.FAILED, error_code="exception", note=SECRET_PATHS[2])
        outputs = ["\n".join(ur.render_report(self.report()))]
        code, stdout, stderr = self.run_cli("--db", str(self.root / "sample" / "data" / "knowledge_steward.sqlite3"))
        self.assertEqual(code, 0)
        outputs += [stdout, stderr]
        for output in outputs:
            for probe in PROBES:
                self.assertNotIn(probe, output)
            self.assertNotIn("编造笔记", output)

    def test_database_is_opened_read_only(self) -> None:
        self.db.analysed([item("merge", "applied", 1000)])
        before = hashlib.sha256(self.db.path.read_bytes()).hexdigest()
        siblings = sorted(p.name for p in self.db.path.parent.iterdir())
        self.report()
        self.assertEqual(hashlib.sha256(self.db.path.read_bytes()).hexdigest(), before)
        self.assertEqual(sorted(p.name for p in self.db.path.parent.iterdir()), siblings)

    def test_missing_database_exits_2_and_is_not_created(self) -> None:
        missing = self.root / "nope" / "knowledge_steward.sqlite3"
        code, stdout, stderr = self.run_cli("--db", str(missing))
        self.assertEqual((code, stdout), (2, ""))
        self.assertIn("库文件不存在", stderr)
        self.assertFalse(missing.exists())
        self.assertFalse(missing.parent.exists())

    def test_not_a_database_exits_2(self) -> None:
        junk = self.root / "junk.sqlite3"
        junk.write_text("not sqlite", encoding="utf-8")
        code, _stdout, stderr = self.run_cli("--db", str(junk))
        self.assertEqual(code, 2)
        self.assertIn("打不开库文件", stderr)


class CliTests(_Base):
    def test_cli_prints_the_report_for_the_sample_database(self) -> None:
        path = build_sample_db(self.root / "sample")
        code, stdout, stderr = self.run_cli("--db", str(path))
        self.assertEqual((code, stderr), (0, ""))
        self.assertIn(f"代码版本：{CODE_VERSION}；工作区有没有未提交的改动：有", stdout)
        self.assertIn(f"库文件：{path.resolve()}", stdout)
        self.assertIn("样本数：分析任务 24 个（完成 21，失败 2，未结束 1）；完成分析的笔记 18 篇；已决定并计时的条目 9 条", stdout)
        self.assertIn("建索引超过 60 秒的任务 1 个", stdout)
        self.assertNotIn("样本不足", stdout)  # 21 个样本
        self.assertIn("有规则计数的任务 12 个（", stdout)
        self.assertIn("没有的 9 个（老版本的代码跑的", stdout)
        self.assertIn("用过的门槛：0.60 ×9、0.80 ×3", stdout)


if __name__ == "__main__":
    unittest.main()
