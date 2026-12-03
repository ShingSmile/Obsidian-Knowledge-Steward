"""分析任务（W6c）：任务表 `analysis_job`（迁移 12）的存取，和进程内的后台执行器。

规则编号指 W6c 卡“任务方案与取舍”第 3 节。

- 存取函数（`insert_job`、`start_job`、`record_phase`、`finish_job` 等）接收一个已打开的连接，自己不提交；
  调用方包事务（和 `writeback.store` 一样）。
- `AnalysisJobRunner`：一个守护线程，任务排队、逐个做（规则 4）。真正干活的函数从外面传进来，默认是 W6b 的
  `analyze_note`；它同一进程里同时只能跑一次，还会临时改环境变量 `KS_REPLAY_DIR`，所以只在工作线程里调它。
- 每个线程用自己的数据库连接：`submit` / `get` / `mark_interrupted` 在调用它的线程里开一个、用完关掉；
  工作线程每个任务开一个，分析期间只做很短的写事务（不会挡住分析自己存提案的写事务）。
- 库里、响应里和日志里都不放笔记内容：失败只存原因短名或异常类名，不读 `__cause__`（规则 3）；
  日志只写任务号、阶段名和异常类名。
- 时间一律是 UTC、精确到微秒的 ISO 8601 文本（和 `writeback.store` 一样），按文本排序就是按时间排序。
  任务的耗时是 `finished_at - requested_at`（含排队，规则 6）。
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import fields
from datetime import datetime, timezone
import json
import logging
from pathlib import Path
import queue
import secrets
import sqlite3
import subprocess
import threading
from typing import Any

from app.config import ROOT_DIR, Settings
from app.contracts.writeback import AnalysisJob, AnalysisJobStatus, AnalysisUsage
from app.indexing.store import connect_sqlite, initialize_index_db
from app.relations.ledger import Ledger
from app.writeback import analyze as analyze_module
from app.writeback.analyze import (
    LEDGER_FILENAME,
    REJECT_JOB_DIR_NOT_EMPTY,
    RUNS_DIRNAME,
    AnalysisResult,
    AnalyzeFailed,
    AnalyzeRejected,
    analyze_note,
    load_default_prices,
    usage_from_ledger,
)


logger = logging.getLogger(__name__)

JOB_ID_PREFIX = "job_"
# 失败的 `error_code`：其他异常（规则 3）、上次进程没做完（规则 5）。拒绝和中途失败用 W6b 给的原因短名。
ERROR_EXCEPTION = "exception"
ERROR_INTERRUPTED = "interrupted"
# `counts` 里 `AnalysisResult.index_stats` 的计数加这个前缀，和章节、候选、条目的计数分开。
INDEX_COUNT_PREFIX = "index_"

_ACTIVE_STATUSES = (AnalysisJobStatus.QUEUED.value, AnalysisJobStatus.RUNNING.value)
_FINISHED_STATUSES = frozenset({AnalysisJobStatus.DONE, AnalysisJobStatus.FAILED})
_STOP = None  # 队列里的停止信号

AnalyzeFn = Callable[..., AnalysisResult]
"""`analyze(*, note_path, settings, job_id, on_phase) -> AnalysisResult`，和 `analyze_note` 同样的关键字参数。"""


# ---------------------------------------------------------------- 存取（不提交）


def new_job_id() -> str:
    """`job_` + 12 位随机十六进制（规则 1）；也满足 `analyze_note` 对任务号的要求。"""
    return f"{JOB_ID_PREFIX}{secrets.token_hex(6)}"


def insert_job(connection: sqlite3.Connection, *, job_id: str, note_path: str, requested_at: datetime) -> None:
    connection.execute(
        "INSERT INTO analysis_job (job_id, note_path, status, requested_at) VALUES (?, ?, ?, ?);",
        (job_id, note_path, AnalysisJobStatus.QUEUED.value, _db_time(requested_at)),
    )


def load_job(connection: sqlite3.Connection, job_id: str) -> AnalysisJob | None:
    row = connection.execute("SELECT * FROM analysis_job WHERE job_id = ?;", (job_id,)).fetchone()
    return None if row is None else _job_from_row(row)


def find_active_job(connection: sqlite3.Connection, note_path: str) -> AnalysisJob | None:
    """这篇笔记排队中或执行中的任务（有多个时取最近提交的）。"""
    row = connection.execute(
        "SELECT * FROM analysis_job WHERE note_path = ? AND status IN (?, ?) "
        "ORDER BY requested_at DESC, job_id DESC LIMIT 1;",
        (note_path, *_ACTIVE_STATUSES),
    ).fetchone()
    return None if row is None else _job_from_row(row)


def list_active_job_ids(connection: sqlite3.Connection) -> list[str]:
    rows = connection.execute(
        "SELECT job_id FROM analysis_job WHERE status IN (?, ?) ORDER BY requested_at, job_id;",
        _ACTIVE_STATUSES,
    ).fetchall()
    return [row[0] for row in rows]


def start_job(connection: sqlite3.Connection, job_id: str, *, started_at: datetime) -> bool:
    """排队中的任务标成执行中、记 `started_at`。任务不在排队中（比如已经被标成中断）返回 False，不改。"""
    cursor = connection.execute(
        "UPDATE analysis_job SET status = ?, started_at = ? WHERE job_id = ? AND status = ?;",
        (AnalysisJobStatus.RUNNING.value, _db_time(started_at), job_id, AnalysisJobStatus.QUEUED.value),
    )
    return cursor.rowcount == 1


def record_phase(connection: sqlite3.Connection, job_id: str, phase: str, *, at: datetime) -> None:
    """当前阶段名，和 `phase_started_json` 里这个阶段的开始时间。"""
    row = connection.execute("SELECT phase_started_json FROM analysis_job WHERE job_id = ?;", (job_id,)).fetchone()
    if row is None:
        raise LookupError(f"analysis job not found: {job_id}")
    started = _json_object(row[0])
    started[phase] = _db_time(at)
    connection.execute(
        "UPDATE analysis_job SET phase = ?, phase_started_json = ? WHERE job_id = ?;",
        (phase, json.dumps(started, ensure_ascii=False), job_id),
    )


def finish_job(
    connection: sqlite3.Connection,
    job_id: str,
    *,
    status: AnalysisJobStatus,
    finished_at: datetime,
    usage: AnalysisUsage,
    error_code: str | None = None,
    error: str | None = None,
    proposal_id: str | None = None,
    counts: Mapping[str, int] | None = None,
    model: str | None = None,
    prompt_version: str | None = None,
    code_version: str | None = None,
) -> None:
    """标成 `done` / `failed`，记 `finished_at`、用量和其余结果列。`phase` 和 `phase_started_json` 不动
    （失败的任务留着失败时的阶段）。"""
    status = AnalysisJobStatus(status)
    if status not in _FINISHED_STATUSES:
        raise ValueError(f"finish_job needs done or failed, got {status.value}")
    cursor = connection.execute(
        """
        UPDATE analysis_job SET
            status = ?, finished_at = ?, error_code = ?, error = ?, proposal_id = ?, counts_json = ?,
            chat_calls = ?, embedding_calls = ?, input_tokens = ?, cached_input_tokens = ?, output_tokens = ?,
            cost = ?, cost_currency = ?, unpriced_calls = ?,
            model = ?, prompt_version = ?, code_version = ?
        WHERE job_id = ?;
        """,
        (
            status.value,
            _db_time(finished_at),
            error_code,
            error,
            proposal_id,
            json.dumps(dict(counts or {}), ensure_ascii=False, sort_keys=True),
            usage.chat_calls,
            usage.embedding_calls,
            usage.input_tokens,
            usage.cached_input_tokens,
            usage.output_tokens,
            usage.cost,
            usage.cost_currency,
            usage.unpriced_calls,
            model,
            prompt_version,
            code_version,
            job_id,
        ),
    )
    if cursor.rowcount != 1:
        raise LookupError(f"analysis job not found: {job_id}")


def load_phase_started(connection: sqlite3.Connection, job_id: str) -> dict[str, datetime]:
    """`phase_started_json` 解析成 阶段名 → 开始时间（各阶段耗时由它和 `finished_at` 算，W8 的报表用）。"""
    row = connection.execute("SELECT phase_started_json FROM analysis_job WHERE job_id = ?;", (job_id,)).fetchone()
    if row is None:
        raise LookupError(f"analysis job not found: {job_id}")
    return {phase: datetime.fromisoformat(value) for phase, value in _json_object(row[0]).items()}


# ---------------------------------------------------------------- 用量、计数、版本


def ledger_path(settings: Settings, job_id: str) -> Path:
    """这个任务自己的账本：`<线上数据目录>/runs/<job_id>/ledger.jsonl`（W6b 写的）。"""
    return Path(settings.relation_live_dir).expanduser().resolve() / RUNS_DIRNAME / job_id / LEDGER_FILENAME


def job_usage(usage: analyze_module.AnalysisUsage) -> AnalysisUsage:
    """W6b 的用量 → 任务表的用量列（卡第 1 节）：对话次数取 `chat.calls`，向量次数是建索引和这篇笔记两类之和，
    token 和费用取 `total`，币种取 `currency`。"""
    total = usage.total
    return AnalysisUsage(
        chat_calls=usage.chat.calls,
        embedding_calls=usage.embed_index.calls + usage.embed_note.calls,
        input_tokens=total.input_tokens,
        cached_input_tokens=total.cached_input_tokens,
        output_tokens=total.output_tokens,
        cost=total.cost,
        cost_currency=usage.currency,
        unpriced_calls=total.unpriced_calls,
    )


def usage_for_job(settings: Settings, job_id: str, *, prices: Mapping[str, Any]) -> AnalysisUsage:
    """规则 7：从这个任务自己的账本汇总，不看分析函数的返回值；账本文件不存在就是 0 次调用。"""
    records = Ledger(ledger_path(settings, job_id)).records()
    return job_usage(usage_from_ledger(records, prices=prices))


def counts_from_result(result: AnalysisResult) -> dict[str, int]:
    """`AnalysisResult` 里的计数：它的整数字段（章节、候选、判断、条目、互链规则各项，见它的说明），加上
    `index_stats` 里的建索引计数（键加 `index_` 前缀）。"""
    counts = {
        item.name: getattr(result, item.name)
        for item in fields(result)
        if _is_int(getattr(result, item.name))
    }
    for name, value in (result.index_stats or {}).items():
        if _is_int(value):
            counts[f"{INDEX_COUNT_PREFIX}{name}"] = value
    return counts


def git_code_version(root: Path = ROOT_DIR) -> str | None:
    """代码版本：`git rev-parse --short HEAD`。没装 git、`root` 不在 git 仓库里、或者 `root` 不是仓库顶层
    （装成发布包后恰好落在别的仓库里，比如用 git 管理的笔记库）时为空。"""
    try:
        completed = subprocess.run(
            ["git", "rev-parse", "--show-toplevel", "--short", "HEAD"],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    lines = [line.strip() for line in completed.stdout.splitlines() if line.strip()]
    if completed.returncode != 0 or len(lines) != 2:
        return None
    toplevel, short_head = lines
    try:
        if Path(toplevel).resolve() != Path(root).resolve():
            return None
    except OSError:
        return None
    return short_head


# ---------------------------------------------------------------- 执行器


class AnalysisJobRunner:
    """进程内的分析任务执行器：一个守护工作线程，队列里的任务逐个做（规则 2、4）。

    - `submit(note_path)`：规则 1。返回的任务是提交那一刻库里的样子（新建的一定是 `queued`）。
    - `get(job_id)`：库里的任务，没有为 None。
    - `mark_interrupted()`：规则 5，进程启动时、提交任何任务之前调一次。
    - `stop(timeout)`：不再接新任务；工作线程做完手上这个就退出，队列里剩下的留在库里排队（下次启动时标成中断）。
      返回工作线程是否已经结束。停下的执行器不能再用。

    参数：`analyze` 是真正干活的函数（默认 `analyze_note`）；`prices` 是汇总用量用的价格表（默认读
    `eval/relations/prices.json`，和 `analyze_note` 一样）；`code_version` 返回代码版本（默认 `git_code_version`，
    第一次用时算一次）；`now` 返回带时区的当前时间。
    """

    def __init__(
        self,
        *,
        settings: Settings,
        analyze: AnalyzeFn | None = None,
        prices: Mapping[str, Any] | None = None,
        code_version: Callable[[], str | None] | None = None,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self.settings = settings
        self.analyze: AnalyzeFn = analyze if analyze is not None else analyze_note
        self._prices = prices
        self._code_version_fn = code_version if code_version is not None else git_code_version
        self._code_version: tuple[str | None] | None = None
        self._now = now if now is not None else _utc_now
        self._queue: queue.SimpleQueue[str | None] = queue.SimpleQueue()
        self._lock = threading.Lock()
        self._db_lock = threading.Lock()
        self._db_path: Path | None = None
        self._thread: threading.Thread | None = None
        self._stopped = False

    # -- 对外

    def submit(self, note_path: str) -> AnalysisJob:
        if not isinstance(note_path, str) or not note_path:
            raise ValueError("note_path must be a non-empty string")
        if self._stopped:
            raise RuntimeError("analysis job runner is stopped")
        with self._connection() as connection:
            with _write_transaction(connection):
                existing = find_active_job(connection, note_path)
                if existing is not None:
                    return existing
                job_id = new_job_id()
                insert_job(connection, job_id=job_id, note_path=note_path, requested_at=self._now())
                job = load_job(connection, job_id)
        assert job is not None
        self._enqueue(job.job_id)
        return job

    def get(self, job_id: str) -> AnalysisJob | None:
        with self._connection() as connection:
            return load_job(connection, job_id)

    def mark_interrupted(self) -> list[str]:
        """把排队中、执行中的任务标成 `failed` / `interrupted`、记 `finished_at`，返回这些任务号。
        用量照样从各自的账本汇总（规则 7：中断前花掉的钱也要记上）。"""
        with self._connection() as connection:
            with _write_transaction(connection):
                job_ids = list_active_job_ids(connection)
                for job_id in job_ids:
                    finish_job(
                        connection,
                        job_id,
                        status=AnalysisJobStatus.FAILED,
                        finished_at=self._now(),
                        usage=self._usage(job_id),
                        error_code=ERROR_INTERRUPTED,
                    )
        return job_ids

    def stop(self, timeout: float | None = None) -> bool:
        with self._lock:
            self._stopped = True
            thread = self._thread
            self._queue.put(_STOP)
        if thread is None:
            return True
        thread.join(timeout)
        return not thread.is_alive()

    @property
    def worker_alive(self) -> bool:
        thread = self._thread
        return thread is not None and thread.is_alive()

    # -- 工作线程

    def _enqueue(self, job_id: str) -> None:
        with self._lock:
            if self._stopped:
                # 停下之后才提交上来的：留在库里排队，下次启动时标成中断（规则 5）。
                return
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._work, name="analysis-job-worker", daemon=True)
                self._thread.start()
            self._queue.put(job_id)

    def _work(self) -> None:
        while True:
            job_id = self._queue.get()
            if job_id is _STOP or self._stopped:
                return
            try:
                self._run(job_id)
            except Exception as exc:  # noqa: BLE001 - 记账出错也不能让工作线程退出
                logger.error("analysis job %s: bookkeeping failed (%s)", job_id, type(exc).__name__)

    def _run(self, job_id: str) -> None:
        with self._connection() as connection:
            with _write_transaction(connection):
                job = load_job(connection, job_id)
                if job is None or not start_job(connection, job_id, started_at=self._now()):
                    return

            def on_phase(phase: str) -> None:
                # 进度只是给人看的：写不进去不让分析失败。
                try:
                    with _write_transaction(connection):
                        record_phase(connection, job_id, phase, at=self._now())
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "analysis job %s: could not record phase %s (%s)", job_id, phase, type(exc).__name__
                    )

            outcome = self._call(job, on_phase)
            code_version = self._get_code_version()
            with _write_transaction(connection):
                finish_job(connection, job_id, finished_at=self._now(), code_version=code_version, **outcome)

    def _call(self, job: AnalysisJob, on_phase: Callable[[str], None]) -> dict[str, Any]:
        """调分析函数，返回 `finish_job` 要的结果列（不含 `finished_at`、`code_version`）。"""
        failure: tuple[str, str | None] | None = None
        read_ledger = True
        try:
            result = self.analyze(
                note_path=job.note_path, settings=self.settings, job_id=job.job_id, on_phase=on_phase
            )
            done = {
                "proposal_id": result.proposal_id,
                "counts": counts_from_result(result),
                "model": result.chat_model,
                "prompt_version": result.prompt_version,
            }
        except AnalyzeRejected as exc:
            failure = (exc.reason, None)
            # 任务号对应的运行目录里已经有别人的东西：那份账本不是这个任务的，不算进来。
            read_ledger = exc.reason != REJECT_JOB_DIR_NOT_EMPTY
        except AnalyzeFailed as exc:
            failure = (exc.reason, f"{exc.phase}: {exc.reason}")
        except Exception as exc:  # noqa: BLE001 - 规则 3：只存异常类名，不存消息，不读 __cause__
            failure = (ERROR_EXCEPTION, type(exc).__name__)

        usage = self._usage(job.job_id) if read_ledger else self._empty_usage()
        if failure is not None:
            error_code, error = failure
            return {"status": AnalysisJobStatus.FAILED, "usage": usage, "error_code": error_code, "error": error}
        return {"status": AnalysisJobStatus.DONE, "usage": usage, **done}

    # -- 小工具

    def _prices_table(self) -> Mapping[str, Any]:
        return self._prices if self._prices is not None else load_default_prices()

    def _usage(self, job_id: str) -> AnalysisUsage:
        try:
            return usage_for_job(self.settings, job_id, prices=self._prices_table())
        except Exception as exc:  # noqa: BLE001 - 账本坏了：次数记 0、费用留空（未知），任务照样结束
            logger.error("analysis job %s: could not read its ledger (%s)", job_id, type(exc).__name__)
            return AnalysisUsage()

    def _empty_usage(self) -> AnalysisUsage:
        return job_usage(usage_from_ledger([], prices=self._prices_table()))

    def _get_code_version(self) -> str | None:
        if self._code_version is None:
            try:
                value = self._code_version_fn()
            except Exception:  # noqa: BLE001
                value = None
            self._code_version = (value or None,)
        return self._code_version[0]

    def _database(self) -> Path:
        with self._db_lock:
            if self._db_path is None:
                self._db_path = initialize_index_db(self.settings.index_db_path, settings=self.settings)
            return self._db_path

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        connection = connect_sqlite(self._database())
        try:
            yield connection
        finally:
            connection.close()


# ---------------------------------------------------------------- 内部


@contextmanager
def _write_transaction(connection: sqlite3.Connection) -> Iterator[None]:
    # 先拿写锁再读（和 `writeback.service` 一样）：读、判断、写在同一个写事务里（规则 1）。
    if connection.in_transaction:
        raise RuntimeError("analysis job functions need a connection without an open transaction")
    connection.execute("BEGIN IMMEDIATE")
    try:
        yield
        connection.commit()
    except BaseException:
        connection.rollback()
        raise


def _job_from_row(row: sqlite3.Row) -> AnalysisJob:
    counts = {key: value for key, value in _json_object(row["counts_json"]).items() if _is_int(value)}
    return AnalysisJob(
        job_id=row["job_id"],
        note_path=row["note_path"],
        status=AnalysisJobStatus(row["status"]),
        phase=row["phase"],
        error_code=row["error_code"],
        error=row["error"],
        proposal_id=row["proposal_id"],
        requested_at=datetime.fromisoformat(row["requested_at"]),
        started_at=_parse_time(row["started_at"]),
        finished_at=_parse_time(row["finished_at"]),
        counts=counts,
        usage=AnalysisUsage(
            chat_calls=row["chat_calls"],
            embedding_calls=row["embedding_calls"],
            input_tokens=row["input_tokens"],
            cached_input_tokens=row["cached_input_tokens"],
            output_tokens=row["output_tokens"],
            cost=row["cost"],
            cost_currency=row["cost_currency"],
            unpriced_calls=row["unpriced_calls"],
        ),
        model=row["model"],
        prompt_version=row["prompt_version"],
        code_version=row["code_version"],
    )


def _json_object(raw: str | None) -> dict[str, Any]:
    try:
        value = json.loads(raw or "{}")
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _db_time(value: datetime) -> str:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"timezone-aware datetime required, got naive {value!r}")
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds")


def _parse_time(value: str | None) -> datetime | None:
    return None if value is None else datetime.fromisoformat(value)
