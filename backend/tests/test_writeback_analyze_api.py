"""W6c：分析接口（`POST /relation/analyze`、`GET /relation/analyze/{job_id}`）和启动时接着做上次没做完的任务（E4b1，
之前是标中断）；E4b1 的请求体可选项 `fresh`。

接口在导入时就取了全局 settings：换成指向临时目录的设置，执行器换成测试自己建的（分析函数是假的，不联网）。
假的分析函数先用 W6b 真正的路径检查（`check_note_path`，不做任何调用），路径不合法就照它的原因拒绝。
每个测试结束时执行器停掉，并断言工作线程已经结束。
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

import app.main as main_module
from app.contracts.writeback import AnalysisJob, AnalysisJobStatus
from app.indexing.store import connect_sqlite, initialize_index_db
from app.main import app
from app.writeback import analyze
from app.writeback.analyze import check_note_path
from app.writeback.jobs import AnalysisJobRunner, finish_job, insert_job, start_job
from tests.test_writeback_jobs import (
    CODE_VERSION,
    EXPECTED_USAGE,
    LINK_RULE_COUNT_KEYS,
    PRICES,
    RESULT_COUNTS,
    WAIT_SECONDS,
    fake_result,
    make_settings,
    write_standard_ledger,
)

NOTE = "收件箱/新笔记.md"
OTHER = "读书/另一篇.md"
JOB_FIELDS = {
    "job_id", "note_path", "status", "phase", "error_code", "error", "proposal_id", "requested_at", "started_at",
    "finished_at", "counts", "usage", "model", "prompt_version", "code_version",
}
USAGE_FIELDS = {
    "chat_calls", "embedding_calls", "input_tokens", "cached_input_tokens", "output_tokens", "cost", "cost_currency",
    "unpriced_calls",
}


class PathCheckingAnalyzer:
    """先做 W6b 的路径检查（不合法就抛 `AnalyzeRejected`），再回调四个阶段、写账本、返回假结果。
    `hold` 设了的话，写完账本后停下来等它。E4b1：执行器只在需要时才传的关键字参数（`resume`、`cache_not_before`）
    按调用顺序记在 `options` 里。"""

    def __init__(self, vault: Path) -> None:
        self.vault = vault.resolve()
        self.calls: list[str] = []
        self.options: list[dict] = []
        self.hold: threading.Event | None = None

    def __call__(self, *, note_path, settings, job_id, on_phase=None, **options):
        if set(options) - {"resume", "cache_not_before"}:
            raise AssertionError(f"unexpected keyword arguments: {sorted(options)}")
        self.calls.append(note_path)
        self.options.append(dict(options))
        check_note_path(note_path, vault_dir=self.vault, exclude_dirs=[])
        for phase in analyze.PHASES:
            if on_phase is not None:
                on_phase(phase)
            if phase == "indexing":
                write_standard_ledger(settings, job_id, note_path)
                if self.hold is not None and not self.hold.wait(WAIT_SECONDS):
                    raise TimeoutError("test never released the analysis")
        return fake_result(job_id, note_path)


class AnalyzeApiTests(unittest.TestCase):
    def setUp(self) -> None:
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        root = Path(temp_dir.name)
        self.settings = make_settings(root)
        self.vault = self.settings.vault_dir
        for path in (NOTE, OTHER, "inbox/a.txt"):
            (self.vault / path).parent.mkdir(parents=True, exist_ok=True)
            (self.vault / path).write_text("# 标题\n\n正文。\n", encoding="utf-8")

        settings_patcher = patch("app.main.settings", self.settings)
        settings_patcher.start()
        self.addCleanup(settings_patcher.stop)
        self.analyzer = PathCheckingAnalyzer(self.vault)
        self.runner = self.make_runner()
        runner_patcher = patch("app.main.analysis_runner", self.runner)
        runner_patcher.start()
        self.addCleanup(runner_patcher.stop)
        self.client = TestClient(app)

    def make_runner(self) -> AnalysisJobRunner:
        runner = AnalysisJobRunner(
            settings=self.settings, analyze=self.analyzer, prices=PRICES, code_version=lambda: CODE_VERSION
        )
        self.addCleanup(self.assert_stopped, runner)
        return runner

    def assert_stopped(self, runner: AnalysisJobRunner) -> None:
        if self.analyzer.hold is not None:
            self.analyzer.hold.set()
        self.assertTrue(runner.stop(timeout=WAIT_SECONDS))
        self.assertFalse(runner.worker_alive)

    def poll(self, job_id: str, client: TestClient | None = None) -> dict:
        client = client or self.client
        deadline = time.monotonic() + WAIT_SECONDS
        while True:
            response = client.get(f"/relation/analyze/{job_id}")
            self.assertEqual(response.status_code, 200)
            body = response.json()
            if body["status"] in ("done", "failed"):
                return body
            if time.monotonic() > deadline:
                self.fail(f"job {job_id} did not finish; last seen: {body}")
            time.sleep(0.01)

    def job_count(self) -> int:
        connection = connect_sqlite(initialize_index_db(self.settings.index_db_path, settings=self.settings))
        try:
            return connection.execute("SELECT COUNT(*) FROM analysis_job;").fetchone()[0]
        finally:
            connection.close()

    def test_submit_returns_200_with_a_queued_job_then_poll_until_done(self) -> None:
        response = self.client.post("/relation/analyze", json={"note_path": NOTE})
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(set(body), JOB_FIELDS)
        self.assertEqual(set(body["usage"]), USAGE_FIELDS)
        submitted = AnalysisJob.model_validate(body)
        self.assertEqual((submitted.status, submitted.note_path), (AnalysisJobStatus.QUEUED, NOTE))

        done = self.poll(submitted.job_id)
        self.assertEqual(set(done), JOB_FIELDS)
        job = AnalysisJob.model_validate(done)
        self.assertEqual(job.status, AnalysisJobStatus.DONE)
        self.assertEqual(job.proposal_id, "prop_fake")
        self.assertEqual(job.usage, EXPECTED_USAGE)
        self.assertEqual(job.counts["items_pending"], 2)
        self.assertEqual((job.model, job.prompt_version, job.code_version), ("fake-chat-model", "b_v2", CODE_VERSION))
        self.assertEqual(job.phase, "compiling")
        self.assertEqual(self.analyzer.calls, [NOTE])

    def test_done_job_counts_carry_the_link_rule_counts(self) -> None:
        # W11：任务的 counts 是“名字 → 整数”，互链规则的五个计数和别的计数一样从接口拿到。
        submitted = self.client.post("/relation/analyze", json={"note_path": NOTE}).json()
        done = self.poll(submitted["job_id"])
        self.assertEqual(done["status"], "done")
        for key in LINK_RULE_COUNT_KEYS:
            with self.subTest(key=key):
                self.assertIn(key, done["counts"])
                self.assertEqual(done["counts"][key], RESULT_COUNTS[key])
        self.assertEqual(done["counts"]["links_min_confidence_pct"], 60)

    def test_unknown_job_is_404(self) -> None:
        response = self.client.get("/relation/analyze/job_000000000000")
        self.assertEqual(response.status_code, 404)

    def test_missing_or_empty_note_path_is_422_and_creates_no_job(self) -> None:
        for body in ({}, {"note_path": ""}, {"note_path": None}, {"path": NOTE}):
            with self.subTest(body=body):
                self.assertEqual(self.client.post("/relation/analyze", json=body).status_code, 422)
        self.assertEqual(self.job_count(), 0)
        self.assertEqual(self.analyzer.calls, [])

    def test_invalid_paths_end_as_failed_jobs_not_500(self) -> None:
        cases = {
            "/etc/笔记.md": "absolute_path",
            "../outside.md": "invalid_path",
            "./收件箱/新笔记.md": "invalid_path",
            "收件箱\\新笔记.md": "not_canonical",
            "inbox/a.txt": "not_markdown",
            "missing.md": "not_found",
        }
        for note_path, reason in cases.items():
            with self.subTest(note_path=note_path):
                response = self.client.post("/relation/analyze", json={"note_path": note_path})
                self.assertEqual(response.status_code, 200)
                job = self.poll(response.json()["job_id"])
                self.assertEqual((job["status"], job["error_code"], job["error"]), ("failed", reason, None))
                self.assertEqual(job["usage"]["chat_calls"], 0)

    def test_submitting_the_same_note_again_while_active_returns_the_same_job(self) -> None:
        self.analyzer.hold = threading.Event()
        first = self.client.post("/relation/analyze", json={"note_path": NOTE}).json()
        second = self.client.post("/relation/analyze", json={"note_path": NOTE})
        self.assertEqual(second.status_code, 200)
        self.assertEqual(second.json()["job_id"], first["job_id"])
        self.assertIn(second.json()["status"], ("queued", "running"))
        self.assertEqual(self.job_count(), 1)
        self.analyzer.hold.set()
        self.assertEqual(self.poll(first["job_id"])["status"], "done")
        self.assertEqual(self.analyzer.calls, [NOTE])

    def test_startup_resumes_leftover_jobs_and_shutdown_stops_the_worker(self) -> None:
        """E4b1：启动时上次留下的排队中 / 执行中的任务用原来的任务号接着做（`resumes: 1`），已经接着做过 2 次的照旧
        标成中断；做完的任务不动。"""
        t0 = datetime(2026, 12, 1, 8, 0, 0, tzinfo=timezone.utc)
        connection = connect_sqlite(initialize_index_db(self.settings.index_db_path, settings=self.settings))
        try:
            with connection:
                insert_job(connection, job_id="job_left_queued", note_path=NOTE, requested_at=t0)
                insert_job(connection, job_id="job_left_running", note_path=OTHER, requested_at=t0)
                start_job(connection, "job_left_running", started_at=t0)
                insert_job(connection, job_id="job_left_twice", note_path="读书/第三篇.md", requested_at=t0,
                           counts={"resumes": 2})
                start_job(connection, "job_left_twice", started_at=t0)
                insert_job(connection, job_id="job_old_done", note_path=OTHER, requested_at=t0.replace(hour=7))
                start_job(connection, "job_old_done", started_at=t0.replace(hour=7))
                finish_job(connection, "job_old_done", status=AnalysisJobStatus.DONE, finished_at=t0.replace(hour=7),
                           usage=EXPECTED_USAGE, proposal_id="prop_old")
        finally:
            connection.close()
        old_done = self.client.get("/relation/analyze/job_old_done").json()

        with TestClient(app) as client:
            for job_id in ("job_left_queued", "job_left_running"):
                with self.subTest(job_id=job_id):
                    job = self.poll(job_id, client)
                    self.assertEqual((job["job_id"], job["status"], job["error_code"]), (job_id, "done", None))
                    self.assertEqual(job["counts"]["resumes"], 1)
                    self.assertEqual(job["proposal_id"], "prop_fake")
            twice = client.get("/relation/analyze/job_left_twice").json()
            self.assertEqual((twice["status"], twice["error_code"], twice["counts"]), ("failed", "interrupted", {"resumes": 2}))
            self.assertIsNotNone(twice["finished_at"])
            self.assertEqual(client.get("/relation/analyze/job_old_done").json(), old_done)
            self.assertEqual(self.analyzer.calls, [NOTE, OTHER])
            self.assertEqual(self.analyzer.options, [{"resume": True}, {"resume": True}])
            # 做完了再提交这篇笔记：新任务。
            again = client.post("/relation/analyze", json={"note_path": NOTE}).json()
            self.assertNotEqual(again["job_id"], "job_left_queued")
            self.assertEqual(self.poll(again["job_id"], client)["status"], "done")
            self.assertTrue(self.runner.worker_alive)

        # 关闭时执行器停了，全局的执行器也放掉了（下次启动重新建）。
        self.assertFalse(self.runner.worker_alive)
        self.assertIsNone(main_module.analysis_runner)

    def test_fresh_true_is_recorded_in_counts_and_reaches_the_analysis(self) -> None:
        """【测】接口：请求体带 `fresh: true` 时任务的 counts 里有 `fresh: 1`（提交时和做完后都有），分析函数收到的
        `cache_not_before` 是任务的提交时刻。"""
        response = self.client.post("/relation/analyze", json={"note_path": NOTE, "fresh": True})
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(set(body), JOB_FIELDS)
        self.assertEqual((body["status"], body["counts"]), ("queued", {"fresh": 1}))
        done = self.poll(body["job_id"])
        self.assertEqual(done["status"], "done")
        self.assertEqual(done["counts"]["fresh"], 1)
        self.assertNotIn("resumes", done["counts"])
        self.assertEqual(done["counts"]["items_pending"], RESULT_COUNTS["items_pending"])
        requested_at = AnalysisJob.model_validate(body).requested_at
        self.assertEqual(self.analyzer.options, [{"cache_not_before": requested_at}])

    def test_without_fresh_the_request_and_response_are_as_before(self) -> None:
        """【测】接口：不带 `fresh`（或 `fresh: false`）时请求和响应与改之前相同：提交时 counts 为空，做完后的 counts 里
        没有 `fresh` / `resumes`，分析函数不收到多的参数。`fresh` 不是布尔值时 422、不建任务。"""
        for request in ({"note_path": NOTE}, {"note_path": OTHER, "fresh": False}):
            with self.subTest(request=request):
                response = self.client.post("/relation/analyze", json=request)
                self.assertEqual(response.status_code, 200)
                body = response.json()
                self.assertEqual(set(body), JOB_FIELDS)
                self.assertEqual((body["status"], body["counts"]), ("queued", {}))
                done = self.poll(body["job_id"])
                self.assertEqual(done["status"], "done")
                self.assertFalse({"fresh", "resumes"} & set(done["counts"]))
        self.assertEqual(self.analyzer.options, [{}, {}])
        count = self.job_count()
        for request in ({"note_path": NOTE, "fresh": "maybe"}, {"note_path": NOTE, "fresh": None}):
            with self.subTest(request=request):
                self.assertEqual(self.client.post("/relation/analyze", json=request).status_code, 422)
        self.assertEqual(self.job_count(), count)

    def test_default_runner_is_built_once_from_the_current_settings(self) -> None:
        with patch("app.main.analysis_runner", None):
            runner = main_module.get_analysis_runner()
            self.addCleanup(self.assert_stopped, runner)
            self.assertIs(main_module.get_analysis_runner(), runner)
            self.assertIs(runner.settings, self.settings)
            self.assertIs(runner.analyze, analyze.analyze_note)
            self.assertFalse(runner.worker_alive)


if __name__ == "__main__":
    unittest.main()
