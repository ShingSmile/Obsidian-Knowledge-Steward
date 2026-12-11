"""W6c：分析任务的存取和后台执行器（`app.writeback.jobs`），以及迁移 12。

不调真实的 `analyze_note`（要联网和密钥）：执行器的分析函数换成 `FakeAnalyzer`，按测试需要回调阶段、往这个
任务自己的账本里写几行、停下来等信号、或者抛异常。数据库和线上数据目录都在临时目录里。每个执行器都在
cleanup 里停掉，并断言工作线程已经结束。规则编号指 W6c 卡“任务方案与取舍”第 3 节。
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from app.config import ROOT_DIR, Settings, get_settings
from app.contracts.writeback import AnalysisJob, AnalysisJobStatus, AnalysisUsage
from app.indexing import store as index_store
from app.indexing.store import connect_sqlite, initialize_index_db
from app.relations.contracts import UsageRecord
from app.relations.ledger import Ledger
from app.writeback import analyze
from app.writeback.analyze import (
    PHASES,
    REJECT_JOB_DIR_NOT_EMPTY,
    AnalysisResult,
    AnalyzeFailed,
    AnalyzeRejected,
    UsageTotals,
)
from app.writeback.jobs import (
    ERROR_EXCEPTION,
    ERROR_INTERRUPTED,
    MAX_RESUMES,
    AnalysisJobRunner,
    ResumeOutcome,
    counts_from_result,
    find_active_job,
    finish_job,
    git_code_version,
    insert_job,
    ledger_path,
    load_job,
    load_phase_started,
    new_job_id,
    record_phase,
    requeue_job,
    start_job,
    usage_for_job,
)
from app.writeback.store import load_relation_proposal, save_relation_proposal
from tests.test_writeback_store import build_relation_proposal

NOTE_A = "收件箱/新笔记.md"
NOTE_B = "读书/另一篇.md"
NOTE_C = "项目/第三篇.md"
CHAT_MODEL = "fake-chat-model"
EMBED_MODEL = "fake-embed-model"
PROMPT_VERSION = "b_v2"
CODE_VERSION = "abc1234"
# 对话模型有价格，向量模型没有（没有价格的调用单列，不按 0 算）。
PRICES = {
    "currency": "CNY",
    "models": {CHAT_MODEL: {"input_per_mtok": 2.0, "cached_input_per_mtok": 0.5, "output_per_mtok": 8.0}},
}
# 笔记内容探针：异常消息和 __cause__ 里带着它，库里、日志里都不能出现。
SECRET = "春天播种的秘密原文"
WAIT_SECONDS = 10.0

# 每个假任务往自己的账本里写的东西：2 次对话（有价格）、3 次建索引的向量、1 次这篇笔记的向量（都没有价格）。
# 每次对话 (1000 - 400) * 2.0 + 400 * 0.5 + 100 * 8.0 = 2200 / 1e6 = 0.0022。
EXPECTED_USAGE = AnalysisUsage(
    chat_calls=2,
    embedding_calls=4,
    input_tokens=2 * 1000 + 3 * 50 + 30,
    cached_input_tokens=2 * 400,
    output_tokens=2 * 100,
    cost=0.0044,
    cost_currency="CNY",
    unpriced_calls=4,
)
ZERO_USAGE = AnalysisUsage(cost=0.0, cost_currency="CNY")
RESULT_COUNTS = {
    "sections_total": 3,
    "sections_eligible": 2,
    "sections_over_limit": 0,
    "sections_recalled": 2,
    "sections_without_candidates": 0,
    "sections_judged": 2,
    "candidate_pairs": 4,
    "candidates_dropped": 1,
    "judge_failed_sections": 0,
    "judge_failed_pairs": 0,
    "judge_unjudged_pairs": 1,
    "judge_request_failed_sections": 0,
    "items_pending": 2,
    "items_recorded": 1,
    "items_failed": 0,
    "items_deduped": 1,
    "links_already_linked": 1,
    "links_low_confidence": 2,
    "links_diary": 0,
    "links_same_old_note": 1,
    "links_min_confidence_pct": 60,
    # W13 互链取舍的四个计数：和别的整数字段一样由 counts_from_result 带进任务的 counts。
    "links_select_on": 1,
    "links_select_input": 3,
    "links_not_selected": 2,
    "links_select_failed": 0,
}
LINK_RULE_COUNT_KEYS = (
    "links_already_linked", "links_low_confidence", "links_diary", "links_same_old_note", "links_min_confidence_pct",
)
INDEX_STATS = {"scanned_notes": 5, "created_notes": 5, "embedded_segments": 7, "cached_segments": 0}
EXPECTED_COUNTS = {**RESULT_COUNTS, **{f"index_{key}": value for key, value in INDEX_STATS.items()}}

CARD_COLUMNS = [
    "job_id", "note_path", "status", "phase", "error_code", "error", "proposal_id",
    "requested_at", "started_at", "finished_at", "phase_started_json", "counts_json",
    "chat_calls", "embedding_calls", "input_tokens", "cached_input_tokens", "output_tokens",
    "cost", "cost_currency", "unpriced_calls", "model", "prompt_version", "code_version",
]
CARD_INDEXES = {
    "idx_analysis_job_status": ["status", "requested_at"],
    "idx_analysis_job_note": ["note_path", "requested_at"],
}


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


def usage_record(job_id: str, *, kind: str, model: str, input_tokens: int, cached: int = 0, output: int = 0,
                 new_note_key: str | None = None) -> UsageRecord:
    return UsageRecord(
        call_id=uuid4().hex,
        run_id=job_id,
        system="B" if kind == "chat" else "index",
        kind=kind,
        new_note_key=new_note_key,
        provider="fake",
        model=model,
        prompt_version=PROMPT_VERSION if kind == "chat" else None,
        input_tokens=input_tokens,
        cached_input_tokens=cached,
        output_tokens=output,
        status="ok",
        started_at=datetime.now(timezone.utc),
    )


def write_standard_ledger(settings: Settings, job_id: str, note_path: str) -> None:
    ledger = Ledger(ledger_path(settings, job_id))
    for _ in range(3):
        ledger.append(usage_record(job_id, kind="embedding", model=EMBED_MODEL, input_tokens=50))
    ledger.append(usage_record(job_id, kind="embedding", model=EMBED_MODEL, input_tokens=30, new_note_key=note_path))
    for _ in range(2):
        ledger.append(usage_record(job_id, kind="chat", model=CHAT_MODEL, input_tokens=1000, cached=400, output=100))


def fake_result(job_id: str, note_path: str, *, proposal_id: str | None = "prop_fake") -> AnalysisResult:
    """计数照 `RESULT_COUNTS`；用量故意全是 0（和账本不一样），用来证明任务的用量是从账本算的（规则 7）。"""
    zero = UsageTotals()
    return AnalysisResult(
        job_id=job_id,
        note_path=note_path,
        proposal_id=proposal_id,
        **RESULT_COUNTS,
        phase_seconds={phase: 0.01 for phase in PHASES},
        total_seconds=0.04,
        usage=analyze.AnalysisUsage(chat=zero, embed_index=zero, embed_note=zero, currency=None),
        chat_model=CHAT_MODEL,
        embed_model=EMBED_MODEL,
        prompt_version=PROMPT_VERSION,
        index_stats=dict(INDEX_STATS),
        run_dir="",
    )


class FakeAnalyzer:
    """假的 `analyze_note`：同样的关键字参数。默认依次回调四个阶段、写标准账本、返回 `fake_result`。

    按笔记路径配置：`reject[路径] = 原因`（一开始就拒绝，什么都不写）；`fail[路径] = (阶段, 异常)`（进入这个
    阶段后抛）；`hold_note(路径)`（进入 indexing、写完账本后停下，等测试放行）；`return_none` / `corrupt_ledger`。
    E4b1：执行器只在需要时才传的关键字参数（`resume`、`cache_not_before`）原样记在 `options[任务号]` 里（没传就是空的）。
    """

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.lock = threading.Lock()
        self.calls: list[tuple[str, str]] = []
        self.options: dict[str, dict] = {}
        self.intervals: list[tuple[float, float]] = []
        self.active = 0
        self.max_active = 0
        self.sleep = 0.0
        self.reject: dict[str, str] = {}
        self.fail: dict[str, tuple[str, BaseException]] = {}
        self.release: dict[str, threading.Event] = {}
        self.entered: dict[str, threading.Event] = {}
        self.return_none: set[str] = set()
        self.corrupt_ledger: set[str] = set()

    def hold_note(self, note_path: str) -> threading.Event:
        self.release[note_path] = threading.Event()
        self.entered[note_path] = threading.Event()
        return self.release[note_path]

    def release_all(self) -> None:
        for event in self.release.values():
            event.set()

    def __call__(self, *, note_path: str, settings: Settings, job_id: str, on_phase=None, **options) -> AnalysisResult:
        if settings is not self.settings:
            raise AssertionError("runner passed different settings")
        if set(options) - {"resume", "cache_not_before"}:
            raise AssertionError(f"unexpected keyword arguments: {sorted(options)}")
        started = time.monotonic()
        with self.lock:
            self.calls.append((job_id, note_path))
            self.options[job_id] = dict(options)
            self.active += 1
            self.max_active = max(self.max_active, self.active)
        try:
            return self._run(note_path, job_id, on_phase or (lambda _phase: None))
        finally:
            with self.lock:
                self.active -= 1
                self.intervals.append((started, time.monotonic()))

    def _run(self, note_path: str, job_id: str, on_phase) -> AnalysisResult:
        if note_path in self.reject:
            raise AnalyzeRejected(self.reject[note_path])
        fail_phase, error = self.fail.get(note_path, (None, None))
        for phase in PHASES:
            on_phase(phase)
            if phase == "indexing":
                write_standard_ledger(self.settings, job_id, note_path)
                if note_path in self.corrupt_ledger:
                    with ledger_path(self.settings, job_id).open("a", encoding="utf-8") as handle:
                        handle.write(f'{{"broken": "{SECRET}"\n')
                if note_path in self.entered:
                    self.entered[note_path].set()
                    if not self.release[note_path].wait(WAIT_SECONDS):
                        raise TimeoutError("test never released the note")
                if self.sleep:
                    time.sleep(self.sleep)
            if phase == fail_phase:
                raise error
        if note_path in self.return_none:
            return None  # type: ignore[return-value]
        return fake_result(job_id, note_path)


def table_names(connection: sqlite3.Connection) -> set[str]:
    return {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table';")}


def dump(connection: sqlite3.Connection, table: str) -> list[tuple]:
    # 不按 rowid 排（FTS 的影子表有 WITHOUT ROWID 的），整行排序后比较。
    return sorted((tuple(row) for row in connection.execute(f"SELECT * FROM {table};").fetchall()), key=repr)


class TempRootTestCase(unittest.TestCase):
    def setUp(self) -> None:
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        self.root = Path(temp_dir.name)
        self.settings = make_settings(self.root)
        self.db_path = self.settings.index_db_path

    def connect(self) -> sqlite3.Connection:
        connection = connect_sqlite(self.db_path)
        self.addCleanup(connection.close)
        return connection

    def row(self, job_id: str) -> dict:
        connection = connect_sqlite(self.db_path)
        try:
            found = connection.execute("SELECT * FROM analysis_job WHERE job_id = ?;", (job_id,)).fetchone()
            return dict(found) if found is not None else {}
        finally:
            connection.close()


# ---------------------------------------------------------------- 迁移 12


class Migration12Tests(TempRootTestCase):
    def test_migration_script_is_wrapped_in_one_transaction(self) -> None:
        statements = [line.strip() for line in index_store.MIGRATIONS[12].splitlines() if line.strip()]
        statements = [line for line in statements if not line.startswith("--")]
        self.assertEqual(index_store.SCHEMA_VERSION, 12)
        self.assertEqual(statements[0], "BEGIN;")
        self.assertEqual(statements[-2:], ["PRAGMA user_version = 12;", "COMMIT;"])

    def test_fresh_database_has_the_card_columns_indexes_and_checks(self) -> None:
        initialize_index_db(self.db_path)
        connection = self.connect()
        self.assertEqual(connection.execute("PRAGMA user_version;").fetchone()[0], 12)
        columns = connection.execute("PRAGMA table_info(analysis_job);").fetchall()
        self.assertEqual([column[1] for column in columns], CARD_COLUMNS)
        # `job_id TEXT PRIMARY KEY` 在 SQLite 里不带 NOT NULL 标记（只有 INTEGER 主键才隐含非空），照卡抄。
        not_null = {column[1] for column in columns if column[3]}
        self.assertEqual(
            not_null,
            {"note_path", "status", "requested_at", "phase_started_json", "counts_json", "chat_calls",
             "embedding_calls", "input_tokens", "cached_input_tokens", "output_tokens", "unpriced_calls"},
        )
        for index_name, index_columns in CARD_INDEXES.items():
            with self.subTest(index=index_name):
                rows = connection.execute(f"PRAGMA index_info({index_name});").fetchall()
                self.assertEqual([row[2] for row in rows], index_columns)

        connection.execute(
            "INSERT INTO analysis_job (job_id, note_path, status, requested_at) "
            "VALUES ('job_x', 'a.md', 'queued', 't');"
        )
        defaults = dict(connection.execute("SELECT * FROM analysis_job WHERE job_id = 'job_x';").fetchone())
        self.assertEqual((defaults["phase_started_json"], defaults["counts_json"]), ("{}", "{}"))
        self.assertEqual(
            [defaults[name] for name in ("chat_calls", "embedding_calls", "input_tokens", "cached_input_tokens",
                                         "output_tokens", "unpriced_calls")],
            [0] * 6,
        )
        self.assertIsNone(defaults["cost"])
        for values in (("job_y", "a.md", "waiting"), ("", "a.md", "queued"), ("job_z", "", "queued")):
            with self.subTest(values=values), self.assertRaises(sqlite3.IntegrityError):
                connection.execute(
                    "INSERT INTO analysis_job (job_id, note_path, status, requested_at) VALUES (?, ?, ?, 't');", values
                )
        connection.rollback()

    def test_reinitializing_a_v12_database_is_a_no_op(self) -> None:
        initialize_index_db(self.db_path)
        connection = connect_sqlite(self.db_path)
        try:
            with connection:
                insert_job(connection, job_id="job_keep", note_path=NOTE_A, requested_at=datetime.now(timezone.utc))
        finally:
            connection.close()
        initialize_index_db(self.db_path)
        initialize_index_db(self.db_path, settings=self.settings)
        connection = self.connect()
        self.assertEqual(connection.execute("PRAGMA user_version;").fetchone()[0], 12)
        self.assertEqual(load_job(connection, "job_keep").note_path, NOTE_A)

    def _build_v11_database_with_relation_proposal(self) -> None:
        with patch.object(index_store, "SCHEMA_VERSION", 11):
            initialize_index_db(self.db_path)
        connection = connect_sqlite(self.db_path)
        try:
            self.assertEqual(connection.execute("PRAGMA user_version;").fetchone()[0], 11)
            self.assertNotIn("analysis_job", table_names(connection))
            with connection:
                save_relation_proposal(connection, proposal=build_relation_proposal("prop_v11"), thread_id="job_v11")
        finally:
            connection.close()

    def test_v11_database_upgrades_to_12_without_losing_rows(self) -> None:
        self._build_v11_database_with_relation_proposal()
        connection = connect_sqlite(self.db_path)
        try:
            tables = sorted(name for name in table_names(connection) if not name.startswith("sqlite_"))
            before = {table: dump(connection, table) for table in tables}
            proposal_before = load_relation_proposal(connection, "prop_v11")
        finally:
            connection.close()
        self.assertTrue(before["proposal_item"])

        initialize_index_db(self.db_path)

        connection = self.connect()
        self.assertEqual(connection.execute("PRAGMA user_version;").fetchone()[0], 12)
        for table in tables:
            with self.subTest(table=table):
                self.assertEqual(dump(connection, table), before[table])
        self.assertEqual(load_relation_proposal(connection, "prop_v11"), proposal_before)
        self.assertEqual(dump(connection, "analysis_job"), [])

    def test_failure_late_in_migration_leaves_no_partial_table(self) -> None:
        self._build_v11_database_with_relation_proposal()
        anchor = "    PRAGMA user_version = 12;"
        original = index_store.MIGRATIONS[12]
        self.assertIn(anchor, original)
        broken = original.replace(
            anchor, "    CREATE INDEX idx_w6c_broken ON analysis_job(no_such_column);\n" + anchor
        )
        # 出错点在建表和两个索引之后。
        self.assertLess(broken.index("idx_analysis_job_note"), broken.index("idx_w6c_broken"))

        with patch.dict(index_store.MIGRATIONS, {12: broken}):
            with self.assertRaises(sqlite3.OperationalError):
                initialize_index_db(self.db_path)

        connection = sqlite3.connect(self.db_path)
        try:
            self.assertEqual(connection.execute("PRAGMA user_version;").fetchone()[0], 11)
            self.assertNotIn("analysis_job", table_names(connection))
            index_names = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='index';")}
            self.assertFalse(set(CARD_INDEXES) & index_names)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM proposal;").fetchone()[0], 1)
        finally:
            connection.close()

        # 修好之后照常迁到 12，旧数据还在。
        initialize_index_db(self.db_path)
        connection = self.connect()
        self.assertEqual(connection.execute("PRAGMA user_version;").fetchone()[0], 12)
        self.assertIsNotNone(load_relation_proposal(connection, "prop_v11"))


# ---------------------------------------------------------------- 存取函数和小工具


class JobStoreTests(TempRootTestCase):
    def setUp(self) -> None:
        super().setUp()
        initialize_index_db(self.db_path)
        self.connection = self.connect()

    def test_new_job_id_is_job_plus_12_hex_and_valid_for_analyze_note(self) -> None:
        ids = {new_job_id() for _ in range(200)}
        self.assertEqual(len(ids), 200)
        for job_id in ids:
            self.assertRegex(job_id, r"\Ajob_[0-9a-f]{12}\Z")
            self.assertIsNotNone(analyze._JOB_ID_RE.fullmatch(job_id))

    def test_store_functions_do_not_commit(self) -> None:
        now = datetime.now(timezone.utc)
        insert_job(self.connection, job_id="job_a", note_path=NOTE_A, requested_at=now)
        self.assertTrue(self.connection.in_transaction)
        self.connection.rollback()
        self.assertIsNone(load_job(self.connection, "job_a"))

    def test_lifecycle_round_trip_and_errors(self) -> None:
        t0 = datetime(2026, 12, 2, 8, 0, 0, tzinfo=timezone.utc)
        with self.connection:
            insert_job(self.connection, job_id="job_a", note_path=NOTE_A, requested_at=t0)
        job = load_job(self.connection, "job_a")
        self.assertEqual(
            (job.status, job.phase, job.started_at, job.finished_at, job.counts, job.usage),
            (AnalysisJobStatus.QUEUED, None, None, None, {}, AnalysisUsage()),
        )
        self.assertEqual(job.requested_at, t0)
        self.assertEqual(find_active_job(self.connection, NOTE_A), job)
        self.assertIsNone(find_active_job(self.connection, NOTE_B))

        with self.connection:
            self.assertTrue(start_job(self.connection, "job_a", started_at=t0.replace(second=1)))
            self.assertFalse(start_job(self.connection, "job_a", started_at=t0.replace(second=2)))
            record_phase(self.connection, "job_a", "indexing", at=t0.replace(second=3))
            record_phase(self.connection, "job_a", "recalling", at=t0.replace(second=4))
        self.assertEqual(load_job(self.connection, "job_a").phase, "recalling")
        self.assertEqual(
            load_phase_started(self.connection, "job_a"),
            {"indexing": t0.replace(second=3), "recalling": t0.replace(second=4)},
        )
        with self.connection:
            finish_job(self.connection, "job_a", status=AnalysisJobStatus.DONE, finished_at=t0.replace(second=9),
                       usage=EXPECTED_USAGE, proposal_id="prop_a", counts={"items_pending": 2}, model=CHAT_MODEL,
                       prompt_version=PROMPT_VERSION, code_version=CODE_VERSION)
        done = load_job(self.connection, "job_a")
        self.assertEqual(
            (done.status, done.proposal_id, done.counts, done.usage, done.model, done.prompt_version,
             done.code_version, done.phase, done.finished_at),
            (AnalysisJobStatus.DONE, "prop_a", {"items_pending": 2}, EXPECTED_USAGE, CHAT_MODEL, PROMPT_VERSION,
             CODE_VERSION, "recalling", t0.replace(second=9)),
        )
        self.assertIsNone(find_active_job(self.connection, NOTE_A))

        with self.assertRaises(ValueError):
            finish_job(self.connection, "job_a", status=AnalysisJobStatus.RUNNING, finished_at=t0, usage=ZERO_USAGE)
        for call in (
            lambda: finish_job(self.connection, "job_missing", status=AnalysisJobStatus.FAILED, finished_at=t0,
                               usage=ZERO_USAGE),
            lambda: record_phase(self.connection, "job_missing", "indexing", at=t0),
            lambda: load_phase_started(self.connection, "job_missing"),
        ):
            with self.assertRaises(LookupError):
                call()
        with self.assertRaises(ValueError):
            insert_job(self.connection, job_id="job_naive", note_path=NOTE_A, requested_at=datetime(2026, 12, 2))
        self.connection.rollback()

    def test_finish_job_carries_resumes_and_fresh_and_requeue_resets_the_attempt(self) -> None:
        """E4b1：`resumes`、`fresh` 记在 `counts_json` 里；`finish_job` 把它们带过去（以库里的为准），别的键照旧用这次
        的结果。`requeue_job` 只改排队中 / 执行中的任务：放回排队、清掉上一次的开始时间和阶段，`requested_at` 不变。"""
        t0 = datetime(2026, 12, 2, 8, 0, 0, tzinfo=timezone.utc)
        with self.connection:
            insert_job(self.connection, job_id="job_a", note_path=NOTE_A, requested_at=t0, counts={"fresh": 1})
            insert_job(self.connection, job_id="job_b", note_path=NOTE_B, requested_at=t0)
        self.assertEqual(load_job(self.connection, "job_a").counts, {"fresh": 1})
        self.assertEqual(load_job(self.connection, "job_b").counts, {})

        with self.connection:
            start_job(self.connection, "job_a", started_at=t0.replace(second=1))
            record_phase(self.connection, "job_a", "judging", at=t0.replace(second=2))
            self.assertTrue(requeue_job(self.connection, "job_a", resumes=1))
        requeued = load_job(self.connection, "job_a")
        self.assertEqual(
            (requeued.status, requeued.started_at, requeued.phase, requeued.requested_at, requeued.counts),
            (AnalysisJobStatus.QUEUED, None, None, t0, {"fresh": 1, "resumes": 1}),
        )
        self.assertEqual(load_phase_started(self.connection, "job_a"), {})

        with self.connection:
            finish_job(self.connection, "job_a", status=AnalysisJobStatus.DONE, finished_at=t0.replace(second=9),
                       usage=EXPECTED_USAGE, counts={"items_pending": 2, "resumes": 7})
            finish_job(self.connection, "job_b", status=AnalysisJobStatus.FAILED, finished_at=t0.replace(second=9),
                       usage=ZERO_USAGE, error_code=ERROR_INTERRUPTED)
            self.assertFalse(requeue_job(self.connection, "job_a", resumes=2))  # 已经结束的不动
            self.assertFalse(requeue_job(self.connection, "job_missing", resumes=1))
        self.assertEqual(load_job(self.connection, "job_a").counts, {"items_pending": 2, "fresh": 1, "resumes": 1})
        self.assertEqual(load_job(self.connection, "job_b").counts, {})  # 没有这两个键的任务照旧

    def test_usage_for_job_reads_only_its_own_ledger_and_missing_ledger_is_zero_calls(self) -> None:
        self.assertEqual(usage_for_job(self.settings, "job_none", prices=PRICES), ZERO_USAGE)
        write_standard_ledger(self.settings, "job_mine", NOTE_A)
        write_standard_ledger(self.settings, "job_other", NOTE_B)
        self.assertEqual(usage_for_job(self.settings, "job_mine", prices=PRICES), EXPECTED_USAGE)
        self.assertEqual(
            ledger_path(self.settings, "job_mine"),
            self.settings.relation_live_dir.resolve() / "runs" / "job_mine" / "ledger.jsonl",
        )

    def test_counts_from_result_takes_int_counts_and_prefixed_index_stats(self) -> None:
        self.assertEqual(counts_from_result(fake_result("job_a", NOTE_A)), EXPECTED_COUNTS)

    def test_git_code_version_needs_the_repository_top_level(self) -> None:
        value = git_code_version()
        if value is not None:  # 发布包里没有 git 时为空
            self.assertRegex(value, r"\A[0-9a-f]{4,40}\Z")
            self.assertIsNone(git_code_version(ROOT_DIR / "backend"))
        self.assertIsNone(git_code_version(self.root))


# ---------------------------------------------------------------- 执行器


class RunnerTestCase(TempRootTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.analyzer = FakeAnalyzer(self.settings)
        self.runner = self.make_runner()

    def make_runner(self, **overrides) -> AnalysisJobRunner:
        options = {"analyze": self.analyzer, "prices": PRICES, "code_version": lambda: CODE_VERSION}
        options.update(overrides)
        runner = AnalysisJobRunner(settings=self.settings, **options)
        self.addCleanup(self.stop_runner, runner)
        return runner

    def stop_runner(self, runner: AnalysisJobRunner) -> None:
        self.analyzer.release_all()
        self.assertTrue(runner.stop(timeout=WAIT_SECONDS))
        self.assertFalse(runner.worker_alive)

    def wait_for(self, job_id: str, predicate=None, *, runner: AnalysisJobRunner | None = None) -> AnalysisJob:
        runner = runner or self.runner
        predicate = predicate or (lambda job: job.status in (AnalysisJobStatus.DONE, AnalysisJobStatus.FAILED))
        deadline = time.monotonic() + WAIT_SECONDS
        while True:
            job = runner.get(job_id)
            if job is not None and predicate(job):
                return job
            if time.monotonic() > deadline:
                self.fail(f"job {job_id} did not reach the expected state; last seen: {job}")
            time.sleep(0.01)

    def wait_entered(self, note_path: str) -> None:
        self.assertTrue(self.analyzer.entered[note_path].wait(WAIT_SECONDS))

    def assert_no_secret(self, job_id: str) -> None:
        self.assertNotIn(SECRET, json.dumps(self.row(job_id), ensure_ascii=False))


class RunnerResultTests(RunnerTestCase):
    def test_submit_returns_queued_then_done_with_proposal_counts_usage_phases_and_versions(self) -> None:
        submitted = self.runner.submit(NOTE_A)
        self.assertEqual(submitted.status, AnalysisJobStatus.QUEUED)
        self.assertEqual(submitted.note_path, NOTE_A)
        self.assertRegex(submitted.job_id, r"\Ajob_[0-9a-f]{12}\Z")
        self.assertEqual((submitted.started_at, submitted.finished_at, submitted.usage.cost), (None, None, None))

        job = self.wait_for(submitted.job_id)
        self.assertEqual(self.analyzer.calls, [(submitted.job_id, NOTE_A)])
        self.assertEqual(job.status, AnalysisJobStatus.DONE)
        self.assertEqual((job.error_code, job.error), (None, None))
        self.assertEqual(job.proposal_id, "prop_fake")
        self.assertEqual(job.counts, EXPECTED_COUNTS)
        # 用量来自这个任务的账本，不是分析函数返回值里的（那里全是 0）。
        self.assertEqual(job.usage, EXPECTED_USAGE)
        self.assertEqual((job.model, job.prompt_version, job.code_version), (CHAT_MODEL, PROMPT_VERSION, CODE_VERSION))
        self.assertEqual(job.phase, "compiling")

        # 各阶段开始时间（规则 2）；耗时 = finished_at - requested_at（规则 6）。
        connection = self.connect()
        phase_started = load_phase_started(connection, job.job_id)
        self.assertEqual(list(phase_started), list(PHASES))
        times = [job.requested_at, job.started_at, *phase_started.values(), job.finished_at]
        self.assertEqual(times, sorted(times))
        self.assertGreaterEqual((job.finished_at - job.requested_at).total_seconds(), 0)
        row = self.row(job.job_id)
        self.assertEqual(json.loads(row["counts_json"]), EXPECTED_COUNTS)
        self.assertEqual(row["cost"], 0.0044)

    def test_progress_shows_the_current_phase_while_running(self) -> None:
        self.analyzer.hold_note(NOTE_A)
        submitted = self.runner.submit(NOTE_A)
        self.wait_entered(NOTE_A)
        running = self.runner.get(submitted.job_id)
        self.assertEqual((running.status, running.phase), (AnalysisJobStatus.RUNNING, "indexing"))
        self.assertIsNotNone(running.started_at)
        self.assertIsNone(running.finished_at)
        self.assertIsNone(running.usage.cost)  # 还没汇总
        self.assertEqual(list(load_phase_started(self.connect(), submitted.job_id)), ["indexing"])
        # 只有一个工作线程，而且是守护线程（规则 4）。
        workers = [thread for thread in threading.enumerate() if thread.name == "analysis-job-worker"]
        self.assertEqual(len(workers), 1)
        self.assertTrue(workers[0].daemon)

        self.analyzer.release[NOTE_A].set()
        self.assertEqual(self.wait_for(submitted.job_id).status, AnalysisJobStatus.DONE)

    def test_done_without_proposal_keeps_proposal_id_empty(self) -> None:
        def no_proposal(**kwargs):
            self.analyzer(**kwargs)
            return fake_result(kwargs["job_id"], kwargs["note_path"], proposal_id=None)

        runner = self.make_runner(analyze=no_proposal)
        job = self.wait_for(runner.submit(NOTE_A).job_id, runner=runner)
        self.assertEqual((job.status, job.proposal_id), (AnalysisJobStatus.DONE, None))
        self.assertEqual(job.usage, EXPECTED_USAGE)


class RunnerFailureTests(RunnerTestCase):
    def test_unexpected_exception_stores_only_the_class_name(self) -> None:
        error = RuntimeError(f"坏了：{SECRET}")
        error.__cause__ = ValueError(SECRET)
        self.analyzer.fail[NOTE_A] = ("judging", error)
        with self.assertNoLogs("app.writeback.jobs"):
            job = self.wait_for(self.runner.submit(NOTE_A).job_id)
        self.assertEqual(job.status, AnalysisJobStatus.FAILED)
        self.assertEqual((job.error_code, job.error), (ERROR_EXCEPTION, "RuntimeError"))
        self.assertEqual(job.phase, "judging")
        self.assertIsNotNone(job.finished_at)
        # 失败的任务也记用量（规则 7）；没有计数、提案号、模型和提示词版本。
        self.assertEqual(job.usage, EXPECTED_USAGE)
        self.assertEqual((job.counts, job.proposal_id, job.model, job.prompt_version), ({}, None, None, None))
        self.assertEqual(job.code_version, CODE_VERSION)
        self.assert_no_secret(job.job_id)

    def test_analyze_failed_stores_reason_and_phase(self) -> None:
        error = AnalyzeFailed("judging", "chat_unavailable")
        error.__cause__ = RuntimeError(SECRET)
        self.analyzer.fail[NOTE_A] = ("judging", error)
        job = self.wait_for(self.runner.submit(NOTE_A).job_id)
        self.assertEqual(
            (job.status, job.error_code, job.error, job.phase),
            (AnalysisJobStatus.FAILED, "chat_unavailable", "judging: chat_unavailable", "judging"),
        )
        self.assertEqual(job.usage, EXPECTED_USAGE)
        self.assert_no_secret(job.job_id)

    def test_rejected_path_fails_with_the_reason_and_no_usage(self) -> None:
        self.analyzer.reject[NOTE_A] = "not_found"
        job = self.wait_for(self.runner.submit(NOTE_A).job_id)
        self.assertEqual(
            (job.status, job.error_code, job.error, job.phase),
            (AnalysisJobStatus.FAILED, "not_found", None, None),
        )
        self.assertEqual(job.usage, ZERO_USAGE)
        self.assertIsNotNone(job.started_at)
        self.assertIsNotNone(job.finished_at)

    def test_job_dir_not_empty_does_not_count_a_ledger_that_is_not_this_jobs(self) -> None:
        def busy_dir(*, note_path, settings, job_id, on_phase=None):
            write_standard_ledger(settings, job_id, note_path)  # 当作运行目录里本来就有的东西
            raise AnalyzeRejected(REJECT_JOB_DIR_NOT_EMPTY)

        runner = self.make_runner(analyze=busy_dir)
        job = self.wait_for(runner.submit(NOTE_A).job_id, runner=runner)
        self.assertEqual((job.status, job.error_code), (AnalysisJobStatus.FAILED, REJECT_JOB_DIR_NOT_EMPTY))
        self.assertEqual(job.usage, ZERO_USAGE)

    def test_bad_return_value_fails_the_job_and_the_worker_keeps_going(self) -> None:
        self.analyzer.return_none.add(NOTE_A)
        first = self.runner.submit(NOTE_A)
        second = self.runner.submit(NOTE_B)
        failed = self.wait_for(first.job_id)
        self.assertEqual((failed.status, failed.error_code, failed.error),
                         (AnalysisJobStatus.FAILED, ERROR_EXCEPTION, "AttributeError"))
        self.assertEqual(failed.usage, EXPECTED_USAGE)
        self.assertEqual(self.wait_for(second.job_id).status, AnalysisJobStatus.DONE)

    def test_unreadable_ledger_finishes_the_job_with_unknown_cost(self) -> None:
        self.analyzer.corrupt_ledger.add(NOTE_A)
        with self.assertLogs("app.writeback.jobs", level="ERROR") as logs:
            job = self.wait_for(self.runner.submit(NOTE_A).job_id)
        self.assertEqual(job.status, AnalysisJobStatus.DONE)
        self.assertEqual(job.usage, AnalysisUsage())  # 次数 0、费用为空（未知），不当成 0 元
        self.assertEqual(len(logs.output), 1)
        self.assertIn(job.job_id, logs.output[0])
        self.assertNotIn(SECRET, "\n".join(logs.output))
        self.assert_no_secret(job.job_id)


class RunnerQueueTests(RunnerTestCase):
    def test_same_note_while_queued_or_running_returns_the_same_job(self) -> None:
        self.analyzer.hold_note(NOTE_A)
        first = self.runner.submit(NOTE_A)
        self.wait_entered(NOTE_A)
        again = self.runner.submit(NOTE_A)
        self.assertEqual(again.job_id, first.job_id)
        self.assertEqual(again.status, AnalysisJobStatus.RUNNING)

        queued = self.runner.submit(NOTE_B)
        self.assertEqual(queued.status, AnalysisJobStatus.QUEUED)
        queued_again = self.runner.submit(NOTE_B)
        self.assertEqual((queued_again.job_id, queued_again.status), (queued.job_id, AnalysisJobStatus.QUEUED))
        connection = self.connect()
        self.assertEqual(connection.execute("SELECT COUNT(*) FROM analysis_job;").fetchone()[0], 2)

        self.analyzer.release[NOTE_A].set()
        self.assertEqual(self.wait_for(first.job_id).status, AnalysisJobStatus.DONE)
        self.assertEqual(self.wait_for(queued.job_id).status, AnalysisJobStatus.DONE)
        self.assertEqual([note for _job, note in self.analyzer.calls], [NOTE_A, NOTE_B])

        # 做完了再提交：新任务。
        later = self.runner.submit(NOTE_A)
        self.assertNotEqual(later.job_id, first.job_id)
        self.assertEqual(later.status, AnalysisJobStatus.QUEUED)
        self.assertEqual(self.wait_for(later.job_id).status, AnalysisJobStatus.DONE)

    def test_concurrent_submits_of_one_note_create_one_job(self) -> None:
        self.analyzer.hold_note(NOTE_A)
        results: list[str] = []
        barrier = threading.Barrier(8)

        def submit() -> None:
            barrier.wait()
            results.append(self.runner.submit(NOTE_A).job_id)

        threads = [threading.Thread(target=submit) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(WAIT_SECONDS)
        self.assertEqual(len(results), 8)
        self.assertEqual(len(set(results)), 1)
        self.analyzer.release[NOTE_A].set()
        self.wait_for(results[0])
        self.assertEqual(len(self.analyzer.calls), 1)

    def test_jobs_run_one_at_a_time_in_submission_order(self) -> None:
        self.analyzer.sleep = 0.05
        submitted = [self.runner.submit(note) for note in (NOTE_A, NOTE_B, NOTE_C)]
        finished = [self.wait_for(job.job_id) for job in submitted]
        self.assertEqual([job.status for job in finished], [AnalysisJobStatus.DONE] * 3)
        self.assertEqual([call[0] for call in self.analyzer.calls], [job.job_id for job in submitted])
        self.assertEqual(self.analyzer.max_active, 1)
        intervals = sorted(self.analyzer.intervals)
        for (_start, end), (next_start, _end) in zip(intervals, intervals[1:]):
            self.assertLessEqual(end, next_start)
        # 库里的执行区间也不重叠：下一个开始时上一个已经结束。
        for current, following in zip(finished, finished[1:]):
            self.assertLessEqual(current.finished_at, following.started_at)


class MarkInterruptedTests(RunnerTestCase):
    def test_leftover_queued_and_running_jobs_become_interrupted_and_done_jobs_stay(self) -> None:
        initialize_index_db(self.db_path)
        t0 = datetime(2026, 12, 1, 8, 0, 0, tzinfo=timezone.utc)
        connection = self.connect()
        with connection:
            insert_job(connection, job_id="job_queued", note_path=NOTE_A, requested_at=t0.replace(minute=3))
            insert_job(connection, job_id="job_running", note_path=NOTE_B, requested_at=t0.replace(minute=2))
            start_job(connection, "job_running", started_at=t0.replace(minute=2, second=5))
            record_phase(connection, "job_running", "judging", at=t0.replace(minute=2, second=9))
            insert_job(connection, job_id="job_done", note_path=NOTE_C, requested_at=t0.replace(minute=1))
            start_job(connection, "job_done", started_at=t0.replace(minute=1, second=1))
            finish_job(connection, "job_done", status=AnalysisJobStatus.DONE,
                       finished_at=t0.replace(minute=1, second=30), usage=EXPECTED_USAGE, proposal_id="prop_done",
                       counts={"items_pending": 1}, model=CHAT_MODEL, prompt_version=PROMPT_VERSION,
                       code_version="old1234")
        write_standard_ledger(self.settings, "job_running", NOTE_B)  # 上次进程中断前已经花掉的
        done_before = self.row("job_done")

        self.assertEqual(self.runner.mark_interrupted(), ["job_running", "job_queued"])

        for job_id, usage, phase in (("job_queued", ZERO_USAGE, None), ("job_running", EXPECTED_USAGE, "judging")):
            with self.subTest(job_id=job_id):
                job = self.runner.get(job_id)
                self.assertEqual(
                    (job.status, job.error_code, job.error, job.phase),
                    (AnalysisJobStatus.FAILED, ERROR_INTERRUPTED, None, phase),
                )
                self.assertIsNotNone(job.finished_at)
                self.assertGreater(job.finished_at, t0.replace(minute=3))
                self.assertEqual(job.usage, usage)
                self.assertIsNone(job.code_version)  # 不知道上次进程是哪个版本
        self.assertEqual(self.runner.get("job_running").started_at, t0.replace(minute=2, second=5))
        self.assertEqual(self.row("job_done"), done_before)
        self.assertEqual(self.runner.mark_interrupted(), [])
        self.assertEqual(self.analyzer.calls, [])

        # 中断的任务不再挡住这篇笔记：再提交是新任务，照常做完。
        resubmitted = self.runner.submit(NOTE_B)
        self.assertNotEqual(resubmitted.job_id, "job_running")
        self.assertEqual(self.wait_for(resubmitted.job_id).status, AnalysisJobStatus.DONE)

    def test_stop_finishes_the_current_job_and_leaves_the_rest_for_the_next_start(self) -> None:
        self.analyzer.hold_note(NOTE_A)
        current = self.runner.submit(NOTE_A)
        self.wait_entered(NOTE_A)
        left = self.runner.submit(NOTE_B)
        self.assertFalse(self.runner.stop(timeout=0.05))  # 手上的还没做完
        with self.assertRaises(RuntimeError):
            self.runner.submit(NOTE_C)
        self.analyzer.release[NOTE_A].set()
        self.assertTrue(self.runner.stop(timeout=WAIT_SECONDS))
        self.assertEqual(self.runner.get(current.job_id).status, AnalysisJobStatus.DONE)
        self.assertEqual(self.runner.get(left.job_id).status, AnalysisJobStatus.QUEUED)
        self.assertEqual([note for _job, note in self.analyzer.calls], [NOTE_A])

        next_start = self.make_runner()
        self.assertEqual(next_start.mark_interrupted(), [left.job_id])
        self.assertEqual(next_start.get(left.job_id).error_code, ERROR_INTERRUPTED)


# 打断之前已经写进账本的（标准账本一份）加上接着做时又写的一份：用量是前后加在一起的。
RESUMED_USAGE = AnalysisUsage(
    chat_calls=2 * EXPECTED_USAGE.chat_calls,
    embedding_calls=2 * EXPECTED_USAGE.embedding_calls,
    input_tokens=2 * EXPECTED_USAGE.input_tokens,
    cached_input_tokens=2 * EXPECTED_USAGE.cached_input_tokens,
    output_tokens=2 * EXPECTED_USAGE.output_tokens,
    cost=0.0088,
    cost_currency="CNY",
    unpriced_calls=2 * EXPECTED_USAGE.unpriced_calls,
)


class ResumeUnfinishedTests(RunnerTestCase):
    """E4b1 第 1 节：启动时 `resume_unfinished()` 用原来的任务号接着做上次没做完的任务，每个最多 2 次。"""

    T0 = datetime(2026, 12, 1, 8, 0, 0, tzinfo=timezone.utc)

    def test_running_and_queued_jobs_finish_under_their_own_ids_with_resumes_1(self) -> None:
        """【测】一个执行中的任务、一个排队中的任务，新建执行器并调启动函数后：两个都用原任务号做完，
        `counts["resumes"] == 1`；按原来的提交顺序做，分析函数带 `resume=True`；用量含打断之前记下的。"""
        t0 = self.T0
        initialize_index_db(self.db_path)
        connection = self.connect()
        with connection:
            insert_job(connection, job_id="job_running", note_path=NOTE_B, requested_at=t0.replace(minute=2))
            start_job(connection, "job_running", started_at=t0.replace(minute=2, second=5))
            record_phase(connection, "job_running", "indexing", at=t0.replace(minute=2, second=6))
            record_phase(connection, "job_running", "verifying", at=t0.replace(minute=2, second=9))
            insert_job(connection, job_id="job_queued", note_path=NOTE_A, requested_at=t0.replace(minute=3))
            insert_job(connection, job_id="job_done", note_path=NOTE_C, requested_at=t0.replace(minute=1))
            start_job(connection, "job_done", started_at=t0.replace(minute=1, second=1))
            finish_job(connection, "job_done", status=AnalysisJobStatus.DONE,
                       finished_at=t0.replace(minute=1, second=30), usage=EXPECTED_USAGE, proposal_id="prop_done",
                       counts={"items_pending": 1}, code_version="old1234")
        write_standard_ledger(self.settings, "job_running", NOTE_B)  # 上次进程打断之前已经记下的调用
        done_before = self.row("job_done")

        outcome = self.runner.resume_unfinished()
        self.assertEqual(outcome, ResumeOutcome(resumed=["job_running", "job_queued"], interrupted=[]))

        for job_id, note_path, requested_minute, usage in (
            ("job_running", NOTE_B, 2, RESUMED_USAGE),
            ("job_queued", NOTE_A, 3, EXPECTED_USAGE),
        ):
            with self.subTest(job_id=job_id):
                job = self.wait_for(job_id)
                self.assertEqual((job.status, job.note_path, job.proposal_id), (AnalysisJobStatus.DONE, note_path, "prop_fake"))
                self.assertEqual(job.counts, {**EXPECTED_COUNTS, "resumes": 1})
                self.assertEqual(self.analyzer.options[job_id], {"resume": True})
                self.assertEqual(job.usage, usage)
                # `requested_at` 不变；`started_at` 和各阶段的开始时间只记最后一次（上次的 verifying 不留）。
                self.assertEqual(job.requested_at, t0.replace(minute=requested_minute))
                self.assertGreater(job.started_at, t0.replace(minute=3))
                self.assertEqual(list(load_phase_started(self.connect(), job_id)), list(PHASES))
        self.assertEqual([job_id for job_id, _note in self.analyzer.calls], ["job_running", "job_queued"])
        self.assertEqual(self.row("job_done"), done_before)
        self.assertEqual(self.runner.resume_unfinished(), ResumeOutcome(resumed=[], interrupted=[]))

    def test_a_job_resumed_twice_is_marked_interrupted_on_the_third_start(self) -> None:
        """【测】已经接着做过 2 次的任务，第三次启动时被标成失败 / `interrupted`（用量照样从它的账本汇总，次数留着）。
        每次“启动”都在工作线程接手之前就停了：停下的执行器照样改库、但不进队列，像进程一启动就又崩了。"""
        initialize_index_db(self.db_path)
        connection = self.connect()
        with connection:
            insert_job(connection, job_id="job_crashy", note_path=NOTE_A, requested_at=self.T0)
            start_job(connection, "job_crashy", started_at=self.T0.replace(second=1))
        write_standard_ledger(self.settings, "job_crashy", NOTE_A)
        self.assertEqual(MAX_RESUMES, 2)
        for start in range(1, MAX_RESUMES + 1):
            with self.subTest(start=start):
                crashed = self.make_runner()
                crashed.stop()
                self.assertEqual(crashed.resume_unfinished(), ResumeOutcome(resumed=["job_crashy"], interrupted=[]))
                job = crashed.get("job_crashy")
                self.assertEqual((job.status, job.counts), (AnalysisJobStatus.QUEUED, {"resumes": start}))

        self.assertEqual(self.runner.resume_unfinished(), ResumeOutcome(resumed=[], interrupted=["job_crashy"]))
        job = self.runner.get("job_crashy")
        self.assertEqual(
            (job.status, job.error_code, job.error, job.counts),
            (AnalysisJobStatus.FAILED, ERROR_INTERRUPTED, None, {"resumes": 2}),
        )
        self.assertIsNotNone(job.finished_at)
        self.assertEqual(job.usage, EXPECTED_USAGE)
        self.assertEqual(self.analyzer.calls, [])
        # 它不再挡住这篇笔记：再提交是新任务。
        again = self.runner.submit(NOTE_A)
        self.assertNotEqual(again.job_id, "job_crashy")
        self.assertEqual(self.wait_for(again.job_id).status, AnalysisJobStatus.DONE)
        self.assertEqual(self.analyzer.options[again.job_id], {})

    def test_stop_leaves_the_queue_for_the_next_start_to_resume(self) -> None:
        """`stop()` 时队列里没做完的任务留在库里，下次启动由 `resume_unfinished()` 接着做；做完的不动。"""
        self.analyzer.hold_note(NOTE_A)
        current = self.runner.submit(NOTE_A)
        self.wait_entered(NOTE_A)
        left = self.runner.submit(NOTE_B)
        self.assertFalse(self.runner.stop(timeout=0.05))
        self.analyzer.release[NOTE_A].set()
        self.assertTrue(self.runner.stop(timeout=WAIT_SECONDS))
        self.assertEqual(self.runner.get(left.job_id).status, AnalysisJobStatus.QUEUED)

        next_start = self.make_runner()
        self.assertEqual(next_start.resume_unfinished(), ResumeOutcome(resumed=[left.job_id], interrupted=[]))
        job = self.wait_for(left.job_id, runner=next_start)
        self.assertEqual((job.status, job.counts["resumes"]), (AnalysisJobStatus.DONE, 1))
        self.assertEqual(self.analyzer.options[left.job_id], {"resume": True})
        self.assertEqual(next_start.get(current.job_id).counts, EXPECTED_COUNTS)  # 没有 resumes 键
        self.assertEqual(self.analyzer.options[current.job_id], {})


class FreshJobTests(RunnerTestCase):
    """E4b1 第 2 节：`submit(note_path, fresh=True)`。"""

    def test_fresh_job_gets_its_requested_at_as_cache_not_before_and_a_plain_one_none(self) -> None:
        """【测】`fresh` 的任务执行时分析函数收到的 `cache_not_before` 等于它的 `requested_at`；不带 `fresh` 时是 None
        （执行器不传这个参数，分析函数用默认值）。`fresh: 1` 记在任务的 counts 里，做完后还在。"""
        fresh = self.runner.submit(NOTE_A, fresh=True)
        plain = self.runner.submit(NOTE_B)
        self.assertEqual((fresh.status, fresh.counts), (AnalysisJobStatus.QUEUED, {"fresh": 1}))
        self.assertEqual(plain.counts, {})
        done_fresh = self.wait_for(fresh.job_id)
        done_plain = self.wait_for(plain.job_id)
        self.assertEqual(self.analyzer.options[fresh.job_id], {"cache_not_before": fresh.requested_at})
        self.assertEqual(self.analyzer.options[fresh.job_id]["cache_not_before"], done_fresh.requested_at)
        self.assertEqual(self.analyzer.options[plain.job_id], {})
        self.assertIsNone(self.analyzer.options[plain.job_id].get("cache_not_before"))
        self.assertEqual(done_fresh.counts, {**EXPECTED_COUNTS, "fresh": 1})
        self.assertEqual(done_plain.counts, EXPECTED_COUNTS)
        self.assertEqual(json.loads(self.row(plain.job_id)["counts_json"]), EXPECTED_COUNTS)

    def test_fresh_submit_while_the_note_is_active_returns_that_job(self) -> None:
        self.analyzer.hold_note(NOTE_A)
        first = self.runner.submit(NOTE_A)
        self.wait_entered(NOTE_A)
        again = self.runner.submit(NOTE_A, fresh=True)
        self.assertEqual((again.job_id, again.counts), (first.job_id, {}))
        self.assertEqual(self.connect().execute("SELECT COUNT(*) FROM analysis_job;").fetchone()[0], 1)
        self.analyzer.release[NOTE_A].set()
        self.assertEqual(self.wait_for(first.job_id).counts, EXPECTED_COUNTS)
        self.assertEqual(self.analyzer.options[first.job_id], {})

    def test_a_resumed_fresh_job_keeps_its_own_cutoff(self) -> None:
        """被打断的 `fresh` 任务接着做：仍然以它自己的提交时刻为界（它自己新写的算数，更早的旧结果不算）。"""
        t0 = datetime(2026, 12, 1, 8, 0, 0, tzinfo=timezone.utc)
        initialize_index_db(self.db_path)
        connection = self.connect()
        with connection:
            insert_job(connection, job_id="job_fresh", note_path=NOTE_A, requested_at=t0, counts={"fresh": 1})
            start_job(connection, "job_fresh", started_at=t0.replace(second=1))
        self.assertEqual(self.runner.resume_unfinished().resumed, ["job_fresh"])
        job = self.wait_for("job_fresh")
        self.assertEqual(self.analyzer.options["job_fresh"], {"resume": True, "cache_not_before": t0})
        self.assertEqual(job.counts, {**EXPECTED_COUNTS, "fresh": 1, "resumes": 1})


class DefaultsTests(TempRootTestCase):
    def test_default_analyze_function_is_analyze_note_and_nothing_starts_before_submit(self) -> None:
        runner = AnalysisJobRunner(settings=self.settings)
        self.addCleanup(runner.stop)
        self.assertIs(runner.analyze, analyze.analyze_note)
        self.assertIsNone(runner.get("job_missing"))
        self.assertFalse(runner.worker_alive)
        self.assertTrue(runner.stop(timeout=WAIT_SECONDS))


if __name__ == "__main__":
    unittest.main()
