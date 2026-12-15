"""M4d：小模型接进线上分析（`app.relations.small_model`、`app.relations.small_model_scorer`、`app.writeback.analyze`）。

数据全是编造的；真模型在开发机上装不下，打分器用假模型（按候选章节里的“关系标记”给分）、假时钟、不起线程的假定时器。
线上分析的用例用 `tests.test_writeback_analyze` 的夹具（临时库、假向量、假对话），换掉 `small_model_scorer.scorer_for`。
"""

from __future__ import annotations

import ast
import importlib.util
import json
import math
from pathlib import Path
import random
import sys
import threading
import time
from typing import Callable
import unittest
from unittest import mock

from app.relations import small_model, small_model_scorer
from app.relations.small_model_scorer import (
    DEFAULT_IDLE_S,
    FALLBACK_BAD_ROUTING,
    FALLBACK_LOAD_FAILED,
    FALLBACK_MISMATCH,
    FALLBACK_MISSING_DEPS,
    FALLBACK_NO_MODEL_DIR,
    FALLBACK_REASONS,
    FALLBACK_SCORE_FAILED,
    FALLBACK_TIMEOUT,
    Routing,
    SmallModelScorer,
    SmallModelUnavailable,
    fallback_code,
    read_routing,
    route_sections,
)
from app.writeback import analyze
from app.relations.verify import should_escalate
from app.writeback.analyze import AnalyzeFailed, AnalyzeRejected
from app.writeback.jobs import counts_from_result
from tests.test_writeback_analyze import (
    _TASK_OLD_RE,
    ENV,
    NEW,
    OLD_LINK,
    OLD_MERGE,
    OLD_NONE,
    OLD_SUPERSEDE,
    VerifyChat,
    _Base,
    _request_topic,
    _section,
    select_gain,
)

_SMALL_MODEL_DIR = Path(__file__).resolve().parents[2] / "eval" / "small_model"
if str(_SMALL_MODEL_DIR) not in sys.path:
    sys.path.insert(0, str(_SMALL_MODEL_DIR))

import bundle  # noqa: E402
import report  # noqa: E402
import train_reranker as trainer  # noqa: E402

HAS_TORCH = importlib.util.find_spec("torch") is not None and importlib.util.find_spec("transformers") is not None
COUNT_KEYS = ("small_model_sections", "small_model_taken", "small_model_ms", "small_model_fallback")
ROUTING = {
    "format": small_model.ROUTING_FORMAT,
    "train_run_id": "made-up-run",
    "base_model": "made-up/base",
    "base_model_revision": "0" * 40,
    "label_names": ["none", "link", "handover"],
    "text_template": small_model.TEXT_TEMPLATE_VERSION,
    "max_length": 1024,
    "chars_per_side": 8192,
    "rules": {"none_only": {"temperature": 1.0, "threshold": 0.5}, "none_link": {"temperature": 1.0, "threshold": 0.5}},
    "report_code": {"git_commit": "f" * 40, "git_dirty": False, "git_diff_sha256": None},
}


def write_routing(model_dir: Path, **changes: object) -> Path:
    model_dir.mkdir(parents=True, exist_ok=True)
    data = json.loads(json.dumps(ROUTING))
    data.update(changes)
    (model_dir / small_model.ROUTING_FILENAME).write_text(json.dumps(data), encoding="utf-8")
    return model_dir


def routing(rule: str = "none_link", threshold: float = 0.5, temperature: float = 1.0,
            label_names: tuple[str, ...] = ("none", "link", "handover")) -> Routing:
    return Routing(rule=rule, temperature=temperature, threshold=threshold, label_names=label_names, max_length=1024)


# ---------------------------------------------------------------- 假模型、假时钟、假定时器


def marker_logits(text_a: str, text_b: str) -> list[float]:
    """按候选章节里和新章节同话题的关系标记给分（顺序 none / link / handover）：“取代” → 交给强模型，“互链” → 互链，
    别的（含“合并”）→ 不动。夹具里甲方案的候选是甲合并、甲互链、乙取代，所以甲方案全部接住；乙方案有乙取代，不接。"""
    topic = max("甲乙丙", key=text_a.count)
    if f"{topic}取代" in text_b:
        return [0.0, 0.0, 4.0]
    if f"{topic}互链" in text_b:
        return [0.0, 3.0, 0.0]
    return [3.0, 0.0, 0.0]


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class FakeTimer:
    def __init__(self, seconds: float, callback: Callable[[], object]) -> None:
        self.seconds, self.callback, self.cancelled = seconds, callback, False

    def cancel(self) -> None:
        self.cancelled = True


class FakeTimers:
    """`start_timer` 的替身：不起线程，记下每个定时器，测试自己决定什么时候“到点”。"""

    def __init__(self) -> None:
        self.timers: list[FakeTimer] = []

    def __call__(self, seconds: float, callback: Callable[[], object]) -> FakeTimer:
        timer = FakeTimer(seconds, callback)
        self.timers.append(timer)
        return timer

    def pending(self) -> list[FakeTimer]:
        return [timer for timer in self.timers if not timer.cancelled]


class FakeModel:
    """打分器的假模型：`logits_of(text_a, text_b)` 给分；记下每一批的大小、并发进来的最大线程数。"""

    device = "cpu"

    def __init__(self, logits_of: Callable[[str, str], list[float]] = marker_logits, *,
                 label_names: tuple[str, ...] = ("none", "link", "handover"),
                 on_batch: Callable[[], None] | None = None, fail: BaseException | None = None) -> None:
        self.logits_of = logits_of
        self.label_names = label_names
        self.on_batch = on_batch
        self.fail = fail
        self.batches: list[int] = []
        self.max_lengths: list[int] = []
        self.closed = False
        self._active = 0
        self.max_active = 0
        self._count_lock = threading.Lock()

    def logits(self, rows, max_length):  # noqa: ANN001, ANN201
        with self._count_lock:
            self._active += 1
            self.max_active = max(self.max_active, self._active)
        try:
            assert not self.closed, "scored with a released model"
            self.batches.append(len(rows))
            self.max_lengths.append(max_length)
            if self.on_batch is not None:
                self.on_batch()
            if self.fail is not None:
                raise self.fail
            return [self.logits_of(a, b) for a, b in rows]
        finally:
            with self._count_lock:
                self._active -= 1

    def close(self) -> None:
        self.closed = True


def make_scorer(model_dir: Path, model: FakeModel | None = None, **kwargs) -> tuple[SmallModelScorer, list[FakeModel]]:
    """一个用假模型的打分器；返回它和“每次加载出的模型”的列表。"""
    loaded: list[FakeModel] = []

    def loader(_path: Path) -> FakeModel:
        current = model if model is not None and not loaded else FakeModel()
        loaded.append(current)
        return current

    kwargs.setdefault("start_timer", FakeTimers())
    return SmallModelScorer(model_dir, loader=loader, **kwargs), loaded


# ---------------------------------------------------------------- 第 1 项：评测和线上共用一份代码


class SharedCodeTests(unittest.TestCase):
    def test_eval_scripts_use_the_shared_functions(self) -> None:
        self.assertEqual(Path(bundle.small_model.__file__).resolve(), Path(small_model.__file__).resolve())
        self.assertIs(bundle.render_side, bundle.small_model.render_side)
        self.assertEqual(bundle.TEXT_TEMPLATE_VERSION, small_model.TEXT_TEMPLATE_VERSION)
        for name in ("encode", "char_limit", "CHARS_PER_TOKEN_CAP", "PAD_MULTIPLE"):
            self.assertIs(getattr(trainer, name), getattr(bundle.small_model, name), name)
        for name in ("softmax", "section_scores", "skipped_sections", "RULES", "NEG_INF"):
            self.assertIs(getattr(report, name), getattr(small_model, name), name)

    def test_shared_module_imports_the_standard_library_only(self) -> None:
        # The Mac's training environment loads it by path, without pydantic or anything from ``app``.
        tree = ast.parse(Path(small_model.__file__).read_text(encoding="utf-8"))
        modules = {node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
        modules |= {alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names}
        self.assertEqual(modules, {"__future__", "collections.abc", "math", "typing"})

    def test_report_pair_decision_keeps_its_error_and_answers(self) -> None:
        for probs in ([0.45, 0.10, 0.45], [0.30, 0.60, 0.10], [0.20, 0.35, 0.45]):
            for rule in small_model.RULES:
                self.assertEqual(report.pair_decision(probs, rule), small_model.pair_decision(probs, rule))
        with self.assertRaises(report.ReportError):
            report.pair_decision([0.3, 0.3, 0.4], "all")
        with self.assertRaises(ValueError):
            small_model.pair_decision([0.3, 0.3, 0.4], "all")

    def test_bundle_pair_texts_still_refuses_a_whole_note_pair(self) -> None:
        from types import SimpleNamespace

        with self.assertRaises(bundle.BundleError):
            bundle.pair_texts(SimpleNamespace(pair_id="p", new_section=None, candidate_section=None))


# ---------------------------------------------------------------- 接住的规则


class RouteSectionsTests(unittest.TestCase):
    LOGITS = {"a1": [3.0, 0.0, 0.0], "a2": [0.0, 3.0, 0.0], "b1": [3.0, 0.0, 0.0], "b2": [0.0, 0.0, 4.0],
              "c1": [2.0, 1.0, 0.0]}

    def test_only_a_section_whose_candidates_are_all_accepted_is_taken(self) -> None:
        routes = route_sections([["a1", "a2"], ["b1", "b2"]], self.LOGITS, routing("none_link"))
        self.assertIsNone(routes[1])  # b2 goes to the strong model, so b1 does too
        self.assertEqual([conclusion for conclusion, _ in routes[0]], ["none", "link"])

    def test_the_two_ways(self) -> None:
        sections = [["a1", "a2"], ["c1"]]
        link = route_sections(sections, self.LOGITS, routing("none_link"))
        only = route_sections(sections, self.LOGITS, routing("none_only"))
        self.assertIsNotNone(link[0])
        self.assertIsNone(only[0])  # a2's p_none is small
        self.assertEqual([c for c, _ in only[1]], ["none"])
        p = small_model.softmax([2.0, 1.0, 0.0])
        self.assertAlmostEqual(only[1][0][1], p[0])

    def test_confidence_is_the_calibrated_probability_of_the_conclusion(self) -> None:
        routes = route_sections([["a1", "a2"]], self.LOGITS, routing("none_link", temperature=1.7))
        (none, p_none), (link, p_link) = routes[0]
        self.assertEqual((none, link), ("none", "link"))
        self.assertAlmostEqual(p_none, small_model.softmax([3.0, 0.0, 0.0], 1.7)[0])
        self.assertAlmostEqual(p_link, small_model.softmax([0.0, 3.0, 0.0], 1.7)[1])

    def test_threshold_equal_to_the_section_score_takes_it(self) -> None:
        for rule in small_model.RULES:
            score = small_model.pair_decision(small_model.softmax(self.LOGITS["c1"], 1.3), rule)[0]
            self.assertIsNotNone(route_sections([["c1"]], self.LOGITS, routing(rule, score, 1.3))[0], rule)
            above = math.nextafter(score, math.inf)
            self.assertIsNone(route_sections([["c1"]], self.LOGITS, routing(rule, above, 1.3))[0], rule)

    def test_scores_are_read_in_the_routing_files_label_order(self) -> None:
        swapped = {pair_id: [row[1], row[0], row[2]] for pair_id, row in self.LOGITS.items()}
        plain = route_sections([["a1", "a2"]], self.LOGITS, routing())
        reordered = route_sections([["a1", "a2"]], swapped, routing(label_names=("link", "none", "handover")))
        self.assertEqual(plain, reordered)

    def test_same_sections_as_the_report_on_made_up_scores(self) -> None:
        rng = random.Random(4)
        sections = {f"s{s}": [f"s{s}p{p}" for p in range(rng.randint(1, 4))] for s in range(60)}
        logits = {pid: [rng.uniform(-3, 3) for _ in range(3)] for ids in sections.values() for pid in ids}
        temperature = 1.62863
        probs = {pid: report.softmax(row, temperature) for pid, row in logits.items()}
        for rule in report.RULES:
            pair_scores, _ = report.decisions_for(probs, rule)
            scores = report.section_scores(sections, pair_scores)
            for threshold in sorted({s for s in scores.values() if s != report.NEG_INF})[::7]:
                expected = set(report.skipped_sections(scores, threshold))
                live = route_sections(list(sections.values()), logits, routing(rule, threshold, temperature))
                got = {key for key, route in zip(sections, live) if route is not None}
                self.assertEqual(got, expected, (rule, threshold))


# ---------------------------------------------------------------- routing.json


class ReadRoutingTests(unittest.TestCase):
    def setUp(self) -> None:
        import tempfile

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name) / "model"

    def reason(self, model_dir: Path | None, rule: str = "none_link") -> str:
        with self.assertRaises(SmallModelUnavailable) as raised:
            read_routing(model_dir, rule)
        return raised.exception.reason

    def test_reads_the_chosen_way(self) -> None:
        write_routing(self.dir, rules={"none_only": {"temperature": 1.5, "threshold": 0.2},
                                       "none_link": {"temperature": 1.5, "threshold": 0.6}})
        got = read_routing(self.dir, "none_only")
        self.assertEqual((got.rule, got.temperature, got.threshold, got.max_length), ("none_only", 1.5, 0.2, 1024))
        self.assertEqual(got.label_names, ("none", "link", "handover"))
        self.assertEqual(got.train_run_id, "made-up-run")

    def test_no_model_dir(self) -> None:
        self.assertEqual(self.reason(None), FALLBACK_NO_MODEL_DIR)
        self.assertEqual(self.reason(self.dir), FALLBACK_NO_MODEL_DIR)

    def test_missing_unreadable_or_incomplete_file(self) -> None:
        self.dir.mkdir()
        self.assertEqual(self.reason(self.dir), FALLBACK_BAD_ROUTING)  # no file
        (self.dir / small_model.ROUTING_FILENAME).write_text("{not json", encoding="utf-8")
        self.assertEqual(self.reason(self.dir), FALLBACK_BAD_ROUTING)
        for changes in (
            {"format": "other"},
            {"rules": {"none_only": {"temperature": 1.0, "threshold": 0.5}}},  # no entry for none_link
            {"rules": {"none_link": {"temperature": 1.0, "threshold": None}}},  # the report found no working point
            {"rules": {"none_link": {"temperature": 0, "threshold": 0.5}}},
            {"rules": {"none_link": {"temperature": 1.0, "threshold": "0.5"}}},
            {"max_length": 0},
            {"label_names": "none,link,handover"},
        ):
            with self.subTest(changes=changes):
                write_routing(self.dir, **changes)
                self.assertEqual(self.reason(self.dir), FALLBACK_BAD_ROUTING)

    def test_mismatch_with_the_code(self) -> None:
        for changes in (
            {"text_template": "v0"},
            {"label_names": ["none", "link", "merge"]},
            {"chars_per_side": 4096},
        ):
            with self.subTest(changes=changes):
                write_routing(self.dir, **changes)
                self.assertEqual(self.reason(self.dir), FALLBACK_MISMATCH)


# ---------------------------------------------------------------- 第 3 项：打分器


class ScorerTests(unittest.TestCase):
    ROWS = [(f"新{i}", "甲互链" if i % 3 == 0 else "别的") for i in range(20)]
    LABELS = ("none", "link", "handover")

    def setUp(self) -> None:
        self.clock = FakeClock()
        self.timers = FakeTimers()

    def scorer(self, model: FakeModel | None = None, **kwargs):  # noqa: ANN201
        return make_scorer(Path("/made-up/model"), model, clock=self.clock, start_timer=self.timers, **kwargs)

    def test_loads_on_first_use_only_and_scores_in_batches(self) -> None:
        scorer, loaded = self.scorer()
        self.assertFalse(scorer.loaded)
        self.assertEqual(loaded, [])
        first = scorer.score(self.ROWS, max_length=1024, label_names=self.LABELS)
        scorer.score(self.ROWS[:3], max_length=1024, label_names=self.LABELS)
        self.assertEqual(len(loaded), 1)
        self.assertEqual(scorer.loads, 1)
        self.assertEqual(loaded[0].batches, [8, 8, 4, 3])
        self.assertEqual(loaded[0].max_lengths, [1024] * 4)
        self.assertEqual(first, [marker_logits(a, b) for a, b in self.ROWS])

    def test_released_after_being_idle(self) -> None:
        scorer, loaded = self.scorer(idle_s=300.0)
        scorer.score(self.ROWS[:2], max_length=1024, label_names=self.LABELS)
        [timer] = self.timers.pending()
        self.assertEqual(timer.seconds, 300.0)
        # Used again 100 s later: the old timer is cancelled, one new one is pending.
        self.clock.now += 100
        scorer.score(self.ROWS[:2], max_length=1024, label_names=self.LABELS)
        [timer] = self.timers.pending()
        # A timer that fires early (or after a later use) does not release; it checks again when it is due.
        self.clock.now += 299
        self.assertFalse(timer.callback())
        self.assertTrue(scorer.loaded)
        [timer] = self.timers.pending()
        self.assertAlmostEqual(timer.seconds, 1.0)
        self.clock.now += 1
        self.assertTrue(timer.callback())
        self.assertFalse(scorer.loaded)
        self.assertTrue(loaded[0].closed)
        self.assertEqual(self.timers.pending(), [])
        # The next use loads it again.
        scorer.score(self.ROWS[:2], max_length=1024, label_names=self.LABELS)
        self.assertEqual((scorer.loads, len(loaded)), (2, 2))

    def test_one_thread_at_a_time(self) -> None:
        model = FakeModel(on_batch=lambda: time.sleep(0.01))
        scorer, _ = make_scorer(Path("/made-up/model"), model, start_timer=self.timers, idle_s=0.001)
        errors: list[BaseException] = []

        def work() -> None:
            try:
                for _ in range(3):
                    scorer.score(self.ROWS, max_length=1024, label_names=self.LABELS)
                    scorer.release_if_idle()  # the idle timer firing in between must not pull the model away
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=work) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        self.assertEqual(model.max_active, 1)

    def test_time_limit(self) -> None:
        def slow() -> None:
            self.clock.now += 4.0

        scorer, loaded = self.scorer(FakeModel(on_batch=slow))
        with self.assertRaises(SmallModelUnavailable) as raised:
            scorer.score(self.ROWS, max_length=1024, label_names=self.LABELS, limit_s=7.0)
        self.assertEqual(raised.exception.reason, FALLBACK_TIMEOUT)
        self.assertEqual(loaded[0].batches, [8, 8])  # stopped before the third batch
        # A run whose last batch ends past the limit keeps its scores: the time is spent already.
        scores = scorer.score(self.ROWS[:8], max_length=1024, label_names=self.LABELS, limit_s=3.0)
        self.assertEqual(scores, [marker_logits(a, b) for a, b in self.ROWS[:8]])
        self.assertEqual(scorer.score_seconds, 4.0)
        self.assertEqual(len(scorer.score(self.ROWS, max_length=1024, label_names=self.LABELS, limit_s=None)), 20)

    def test_scoring_errors_release_the_model(self) -> None:
        for error in (RuntimeError("MPS backend out of memory"), MemoryError(), ValueError("x")):
            with self.subTest(error=type(error).__name__):
                scorer, loaded = self.scorer(FakeModel(fail=error))
                with self.assertRaises(SmallModelUnavailable) as raised:
                    scorer.score(self.ROWS, max_length=1024, label_names=self.LABELS)
                self.assertEqual(raised.exception.reason, FALLBACK_SCORE_FAILED)
                self.assertFalse(scorer.loaded)
                self.assertTrue(loaded[0].closed)

    def test_bad_output_is_a_scoring_failure(self) -> None:
        for logits_of in (lambda a, b: [1.0, float("nan"), 0.0], lambda a, b: [1.0, 0.0]):
            scorer, _ = self.scorer(FakeModel(logits_of))
            with self.assertRaises(SmallModelUnavailable) as raised:
                scorer.score(self.ROWS[:2], max_length=1024, label_names=self.LABELS)
            self.assertEqual(raised.exception.reason, FALLBACK_SCORE_FAILED)

    def test_label_order_of_the_model_must_match(self) -> None:
        scorer, _ = self.scorer(FakeModel(label_names=("link", "none", "handover")))
        with self.assertRaises(SmallModelUnavailable) as raised:
            scorer.score(self.ROWS[:2], max_length=1024, label_names=self.LABELS)
        self.assertEqual(raised.exception.reason, FALLBACK_MISMATCH)

    def test_loading_problems(self) -> None:
        for error, reason in ((SmallModelUnavailable(FALLBACK_MISSING_DEPS), FALLBACK_MISSING_DEPS),
                              (OSError("no weights"), FALLBACK_LOAD_FAILED)):
            def loader(_path: Path, error: BaseException = error) -> FakeModel:
                raise error

            scorer = SmallModelScorer(Path("/made-up/model"), loader=loader, clock=self.clock, start_timer=self.timers)
            with self.assertRaises(SmallModelUnavailable) as raised:
                scorer.score(self.ROWS[:2], max_length=1024, label_names=self.LABELS)
            self.assertEqual(raised.exception.reason, reason)
            self.assertFalse(scorer.loaded)
        self.assertEqual(self.timers.pending(), [])

    @unittest.skipIf(HAS_TORCH, "torch is installed here")
    def test_without_torch_the_real_loader_says_missing_deps(self) -> None:
        with self.assertRaises(SmallModelUnavailable) as raised:
            small_model_scorer.load_torch_model(Path("/made-up/model"))
        self.assertEqual(raised.exception.reason, FALLBACK_MISSING_DEPS)

    def test_fallback_codes_are_fixed(self) -> None:
        self.assertEqual(FALLBACK_REASONS, ("missing_deps", "no_model_dir", "bad_routing", "mismatch", "load_failed",
                                            "score_failed", "timeout"))
        self.assertEqual([fallback_code(reason) for reason in FALLBACK_REASONS], [1, 2, 3, 4, 5, 6, 7])


# ---------------------------------------------------------------- 第 4–7 项：接进线上分析


class _LiveBase(_Base):
    def setUp(self) -> None:
        super().setUp()
        self.model_dir = write_routing(self.tmp / "model")
        self.clock = FakeClock()
        self.timers = FakeTimers()
        self.model = FakeModel()
        self.loads: list[FakeModel] = []
        self.scorer_calls: list[tuple[Path, float]] = []
        self.loader: Callable[[Path], FakeModel] = self._load
        self.batch_size = small_model_scorer.SCORE_BATCH_SIZE
        patcher = mock.patch.object(small_model_scorer, "scorer_for", side_effect=self._scorer_for)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.scorer: SmallModelScorer | None = None

    def _load(self, _path: Path) -> FakeModel:
        self.loads.append(self.model)
        return self.model

    def _scorer_for(self, model_dir: Path, idle_s: float) -> SmallModelScorer:
        self.scorer_calls.append((Path(model_dir), idle_s))
        if self.scorer is None:
            self.scorer = SmallModelScorer(model_dir, idle_s=idle_s, loader=lambda path: self.loader(path),
                                           clock=self.clock, start_timer=self.timers, batch_size=self.batch_size)
        return self.scorer

    def on_env(self, **extra: str) -> dict[str, str]:
        return {"KS_RELATION_SMALL_MODEL": "on", "KS_RELATION_SMALL_MODEL_DIR": str(self.model_dir), **extra}

    def judging_requests(self) -> list[str]:
        return sorted(json.dumps(request, ensure_ascii=False, sort_keys=True) for request in self.chat.requests)

    def counts(self, result) -> tuple[int, int, int]:  # noqa: ANN001
        return result.small_model_sections, result.small_model_taken, result.small_model_fallback


class LiveRoutingTests(_LiveBase):
    def test_a_fully_accepted_section_is_not_sent_to_the_strong_model(self) -> None:
        result = self.analyze("job-on", env=self.on_env())
        on_requests = self.judging_requests()
        self.assertEqual([_request_topic(user) for user in self.chat.user_messages], ["乙"])
        self.assertEqual(self.counts(result), (2, 1, 0))
        self.assertGreaterEqual(result.small_model_ms, 0)
        self.assertEqual(result.sections_judged, 2)
        self.assertEqual(result.judge_failed_sections, 0)
        # 乙's request is byte for byte the one it gets without the small model.
        self.chat.requests.clear()
        self.analyze("job-off")
        off_yi = [r for r in self.judging_requests() if _request_topic(json.loads(r)["messages"][1]["content"]) == "乙"]
        self.assertEqual(len(self.chat.requests), 2)
        self.assertEqual(on_requests, off_yi)

        proposal = self.proposal(result.proposal_id)
        items = self.items_by_pair(proposal)
        link, none = items[("甲方案", OLD_LINK)], items[("甲方案", OLD_MERGE)]
        self.assertEqual(link.relation.value, "link")
        self.assertEqual(link.reason, analyze.SMALL_MODEL_LINK_REASON)  # link selection is off in ENV
        self.assertAlmostEqual(link.confidence, small_model.softmax([0.0, 3.0, 0.0])[1])
        self.assertEqual(link.evidence, [])
        self.assertEqual((none.relation.value, none.status.value), ("none", "recorded"))
        self.assertEqual(none.reason, analyze.SMALL_MODEL_NONE_REASON)
        self.assertEqual(items[("乙方案", OLD_SUPERSEDE)].relation.value, "supersede")  # the strong model's
        # One model load; the release timer is pending with the default idle time.
        self.assertEqual(len(self.loads), 1)
        self.assertEqual(self.scorer_calls[0], (self.model_dir, DEFAULT_IDLE_S))
        self.assertEqual([timer.seconds for timer in self.timers.pending()], [DEFAULT_IDLE_S])
        counts = counts_from_result(result)
        self.assertEqual({key: counts[key] for key in COUNT_KEYS if key != "small_model_ms"},
                         {"small_model_sections": 2, "small_model_taken": 1, "small_model_fallback": 0})

    def test_strong_model_down_fails_the_analysis_even_with_sections_taken(self) -> None:
        # 甲 is taken by the small model; 乙, the only section sent to the strong model, fails on the request itself.
        self.chat.behaviour["乙"] = "http_500"
        with self.assertRaises(AnalyzeFailed) as raised:
            self.analyze(env=self.on_env())
        self.assertEqual((raised.exception.phase, raised.exception.reason), ("judging", "chat_unavailable"))
        self.assertEqual(len(self.loads), 1)
        self.assertTrue(self.chat.requests)

    def test_every_section_taken_needs_no_strong_model(self) -> None:
        self.model.logits_of = lambda a, b: [3.0, 0.0, 0.0]
        self.chat.behaviour.update({"甲": "http_500", "乙": "http_500"})  # would fail every first-pass request
        result = self.analyze(env=self.on_env())
        self.assertEqual(self.counts(result), (2, 2, 0))
        self.assertEqual(self.chat.requests, [])
        self.assertEqual((result.judge_failed_sections, result.judge_request_failed_sections), (0, 0))
        self.assertIsNotNone(result.proposal_id)

    def test_partial_strong_failure_completes_with_the_usual_counts(self) -> None:
        # A three-section note: the small model takes 丙, the strong model gets 甲 (answers) and 乙 (fails).
        note = "收件箱/三节.md"
        self.write_note(note, _section("甲方案", "甲") + "\n" + _section("乙方案", "乙") + "\n" + _section("丙方案", "丙"))
        self.model.logits_of = lambda a, b: [3.0, 0.0, 0.0] if max("甲乙丙", key=a.count) == "丙" else [0.0, 0.0, 4.0]
        self.chat.behaviour["乙"] = "http_500"
        result = self.analyze(note=note, env=self.on_env())
        self.assertEqual(self.counts(result), (3, 1, 0))
        self.assertEqual(result.sections_judged, 3)
        self.assertEqual((result.judge_failed_sections, result.judge_request_failed_sections), (1, 1))
        headings = {item.new_section.heading_path for item in self.proposal(result.proposal_id).items}
        self.assertEqual(headings, {"甲方案", "丙方案"})

    def test_small_model_judgments_are_marked(self) -> None:
        captured = {}
        real = analyze._Run._compile

        def spy(run, pairs, judgments):  # noqa: ANN001, ANN202
            captured["judgments"] = judgments
            return real(run, pairs, judgments)

        with mock.patch.object(analyze._Run, "_compile", spy):
            self.analyze(env=self.on_env())
        small = [j for j in captured["judgments"] if analyze.SMALL_MODEL_FLAG in j.flags]
        self.assertTrue(small)
        for judgment in small:
            self.assertEqual((judgment.system, judgment.status, judgment.call_ids), ("D", "ok", []))
            self.assertIn(judgment.relation.value, ("none", "link"))
            self.assertGreaterEqual(judgment.confidence, 0.5)

    def test_none_only_takes_nothing_here_and_everything_when_all_are_none(self) -> None:
        result = self.analyze("job-1", env=self.on_env(KS_RELATION_SMALL_MODEL_RULE="NONE_ONLY"))
        self.assertEqual(self.counts(result), (2, 0, 0))
        self.assertEqual(sorted(_request_topic(user) for user in self.chat.user_messages), ["乙", "甲"])
        self.chat.requests.clear()
        self.model.logits_of = lambda a, b: [3.0, 0.0, 0.0]
        result = self.analyze("job-2", note=NEW, env=self.on_env(KS_RELATION_SMALL_MODEL_RULE="none_only"))
        self.assertEqual(self.counts(result), (2, 2, 0))
        self.assertEqual(self.chat.requests, [])  # no first pass at all (and no link selection: it is off in ENV)

    def test_idle_seconds_come_from_the_switch(self) -> None:
        self.analyze(env=self.on_env(KS_RELATION_SMALL_MODEL_IDLE_S="12.5"))
        self.assertEqual(self.scorer_calls[0][1], 12.5)
        self.assertEqual([timer.seconds for timer in self.timers.pending()], [12.5])

    def test_link_selection_sentence_replaces_the_fixed_one_when_it_works(self) -> None:
        env = {**self.on_env(), "KS_RELATION_LINK_SELECT": "on"}
        result = self.analyze("job-1", env=env)
        link = self.items_by_pair(self.proposal(result.proposal_id))[("甲方案", OLD_LINK)]
        self.assertNotEqual(link.reason, analyze.SMALL_MODEL_LINK_REASON)
        self.assertIn(select_gain(link.old_section.heading_path).split("\n")[0][:8], link.reason)
        self.assertEqual(result.links_select_failed, 0)

    def test_failed_link_selection_keeps_the_fixed_sentence(self) -> None:
        self.chat.select_behaviour = "http_500"
        env = {**self.on_env(), "KS_RELATION_LINK_SELECT": "on"}
        result = self.analyze("job-1", env=env)
        self.assertEqual(result.links_select_failed, 1)
        link = self.items_by_pair(self.proposal(result.proposal_id))[("甲方案", OLD_LINK)]
        self.assertEqual(link.reason, analyze.SMALL_MODEL_LINK_REASON)


class SwitchTests(_LiveBase):
    def test_off_reads_nothing_else_and_changes_nothing(self) -> None:
        baseline = self.analyze("job-base")
        base_requests = self.judging_requests()
        self.chat.requests.clear()
        for value in ("", "off", "OFF"):
            with self.subTest(value=value):
                env = {"KS_RELATION_SMALL_MODEL": value, "KS_RELATION_SMALL_MODEL_DIR": str(self.model_dir),
                       "KS_RELATION_SMALL_MODEL_RULE": "garbage", "KS_RELATION_SMALL_MODEL_IDLE_S": "-1"}
                result = self.analyze(f"job-off-{len(value)}{value}", env=env)
                self.assertEqual(self.judging_requests(), base_requests)
                self.chat.requests.clear()
                self.assertEqual(self.counts(result), (None, None, None))
                self.assertIsNone(result.small_model_ms)
                self.assertEqual(set(counts_from_result(result)) & set(COUNT_KEYS), set())
                self.assertEqual(set(counts_from_result(result)), set(counts_from_result(baseline)))
        self.assertEqual(self.scorer_calls, [])
        self.assertEqual(self.loads, [])

    def test_invalid_values_are_rejected_before_any_call(self) -> None:
        for extra in ({"KS_RELATION_SMALL_MODEL": "yes"}, {"KS_RELATION_SMALL_MODEL_RULE": "all"},
                      {"KS_RELATION_SMALL_MODEL_IDLE_S": "0"}, {"KS_RELATION_SMALL_MODEL_IDLE_S": "abc"},
                      {"KS_RELATION_SMALL_MODEL_IDLE_S": "inf"}):
            with self.subTest(extra=extra):
                with self.assertRaises(AnalyzeRejected) as raised:
                    self.analyze(env={**self.on_env(), **extra})
                self.assertEqual(raised.exception.reason, "invalid_small_model")
        self.assertEqual(self.chat.requests, [])
        self.assertEqual(self.scorer_calls, [])


class FallbackTests(_LiveBase):
    """第 5 项：每一种情况都是整篇交给强模型、记下原因、分析不失败；强模型收到的请求和开关关着时一样。"""

    def setUp(self) -> None:
        super().setUp()
        self.analyze("job-base")
        self.base_requests = self.judging_requests()
        self.chat.requests.clear()

    def assert_fell_back(self, reason: str, env: dict[str, str] | None = None) -> None:
        self.runs = getattr(self, "runs", 0) + 1
        result = self.analyze(f"job-{reason}-{self.runs}", env=env or self.on_env())
        self.assertEqual(self.counts(result), (0, 0, fallback_code(reason)))
        self.assertGreaterEqual(result.small_model_ms, 0)
        self.assertEqual(self.judging_requests(), self.base_requests)
        self.assertEqual(result.sections_judged, 2)
        self.assertEqual(counts_from_result(result)["small_model_fallback"], fallback_code(reason))

    def test_no_model_dir(self) -> None:
        self.assert_fell_back(FALLBACK_NO_MODEL_DIR, {"KS_RELATION_SMALL_MODEL": "on"})

    def test_model_dir_that_does_not_exist(self) -> None:
        self.assert_fell_back(FALLBACK_NO_MODEL_DIR, self.on_env(KS_RELATION_SMALL_MODEL_DIR=str(self.tmp / "nope")))

    def test_missing_routing_file(self) -> None:
        (self.model_dir / small_model.ROUTING_FILENAME).unlink()
        self.assert_fell_back(FALLBACK_BAD_ROUTING)

    def test_routing_without_a_threshold_for_the_chosen_way(self) -> None:
        write_routing(self.model_dir, rules={"none_link": {"temperature": 1.0, "threshold": 0.5},
                                             "none_only": {"temperature": 1.0, "threshold": None}})
        self.assert_fell_back(FALLBACK_BAD_ROUTING, self.on_env(KS_RELATION_SMALL_MODEL_RULE="none_only"))

    def test_routing_that_does_not_match_the_code(self) -> None:
        write_routing(self.model_dir, text_template="v0")
        self.assert_fell_back(FALLBACK_MISMATCH)

    def test_model_whose_label_order_does_not_match(self) -> None:
        self.model = FakeModel(label_names=("link", "none", "handover"))
        self.assert_fell_back(FALLBACK_MISMATCH)

    def test_missing_dependencies(self) -> None:
        def no_torch(_path: Path) -> FakeModel:
            raise SmallModelUnavailable(FALLBACK_MISSING_DEPS)

        self.loader = no_torch
        self.assert_fell_back(FALLBACK_MISSING_DEPS)

    @unittest.skipIf(HAS_TORCH, "torch is installed here")
    def test_missing_dependencies_with_the_real_scorer(self) -> None:
        with mock.patch.object(small_model_scorer, "scorer_for", wraps=self._real_scorer_for):
            self.assert_fell_back(FALLBACK_MISSING_DEPS)

    @staticmethod
    def _real_scorer_for(model_dir: Path, idle_s: float) -> SmallModelScorer:
        return SmallModelScorer(model_dir, idle_s=idle_s, start_timer=FakeTimers())

    def test_load_failure(self) -> None:
        def broken(_path: Path) -> FakeModel:
            raise OSError("weights missing")

        self.loader = broken
        self.assert_fell_back(FALLBACK_LOAD_FAILED)

    def test_scoring_error_or_out_of_memory(self) -> None:
        for error in (RuntimeError("MPS backend out of memory"), MemoryError()):
            with self.subTest(error=type(error).__name__):
                self.scorer = None
                self.model = FakeModel(fail=error)
                self.assert_fell_back(FALLBACK_SCORE_FAILED)
                self.chat.requests.clear()

    def test_time_limit(self) -> None:
        def slow() -> None:
            self.clock.now += small_model_scorer.DEFAULT_SCORE_LIMIT_S + 1

        self.batch_size = 2  # the note's 6 pairs in three batches: the limit is passed before the second one
        self.model = FakeModel(on_batch=slow)
        self.assert_fell_back(FALLBACK_TIMEOUT)
        self.assertEqual(self.model.batches, [2])

    def test_scores_finished_past_the_limit_are_used(self) -> None:
        def slow() -> None:
            self.clock.now += small_model_scorer.DEFAULT_SCORE_LIMIT_S + 1

        self.model = FakeModel(on_batch=slow)  # one batch of 6 pairs that ends past the limit
        result = self.analyze("job-slow", env=self.on_env())
        self.assertEqual(self.counts(result), (2, 1, 0))
        self.assertEqual([_request_topic(user) for user in self.chat.user_messages], ["乙"])

    def test_any_other_exception_counts_as_a_scoring_failure(self) -> None:
        with mock.patch.object(small_model_scorer, "route_sections", side_effect=KeyError("p_x")):
            self.assert_fell_back(FALLBACK_SCORE_FAILED)


# ---------------------------------------------------------------- 第 9 项：Mac 上的核对命令（这里用假模型）


class CheckScorerTests(unittest.TestCase):
    N_PAIRS = 10

    def setUp(self) -> None:
        import tempfile
        from types import SimpleNamespace

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

        def pair(pair_id: str, marker: str) -> SimpleNamespace:
            note = SimpleNamespace(note_key=f"k-{pair_id}", title="编造的笔记", folder="示例")
            return SimpleNamespace(
                pair_id=pair_id, new_note=note, candidate=note,
                new_section=SimpleNamespace(heading_path="甲", text="甲方案的编造正文"),
                candidate_section=SimpleNamespace(heading_path="乙", text=f"编造的候选{marker}"),
            )

        train = [pair(f"t{i}", "") for i in range(3)]
        labeled = [pair(f"q{i}", "甲互链" if i % 2 else "") for i in range(self.N_PAIRS)]
        files, _ = bundle.build_bundle(train, {p.pair_id: {"class3": "none"} for p in train}, {"labeled": labeled},
                                       input_hashes={}, code_version={"git_commit": "test"})
        self.bundle_path = self.root / "bundle.tar.gz"
        bundle.write_bundle(self.bundle_path, files)
        self.model_dir = write_routing(self.root / "run" / "model")
        self.predictions = self.root / "run" / "predictions-labeled.jsonl"
        self.write_predictions()

    def write_predictions(self, bump: float = 0.0) -> None:
        _, files, _ = bundle.read_bundle(self.bundle_path)
        lines = []
        for index, row in enumerate(files["predict-labeled.jsonl"]):
            logits = [round(v, 6) for v in marker_logits(row["text_a"], row["text_b"])]
            if index == 3:
                logits[0] += bump
            lines.append(json.dumps({"pair_id": row["pair_id"], "logits": logits}) + "\n")
        self.predictions.write_text("".join(lines), encoding="utf-8")

    def run_check(self, *extra: str, scorer=None) -> tuple[int, str, str]:  # noqa: ANN001
        import io
        from contextlib import redirect_stderr, redirect_stdout

        import check_scorer

        def fake(model_dir: Path) -> SmallModelScorer:
            return SmallModelScorer(model_dir, loader=lambda _p: FakeModel(), start_timer=FakeTimers())

        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(check_scorer, "SmallModelScorer", scorer or fake), redirect_stdout(out), \
                redirect_stderr(err):
            code = check_scorer.main(["--model-dir", str(self.model_dir), "--bundle", str(self.bundle_path), *extra])
        return code, out.getvalue(), err.getvalue()

    def test_passes_when_every_score_matches(self) -> None:
        code, out, err = self.run_check("--n", "8")
        self.assertEqual(code, 0, err)
        self.assertIn("前 8 对", out)
        self.assertIn("通过：8 对全部在容差内", out)
        self.assertIn("加载模型", out)
        self.assertIn("每对", out)
        self.assertNotIn("编造", out + err)

    def test_fails_on_a_difference_above_the_tolerance(self) -> None:
        self.write_predictions(bump=0.01)
        code, out, _ = self.run_check()
        self.assertEqual(code, 1)
        self.assertIn(f"不通过：1/{self.N_PAIRS} 对", out)
        self.write_predictions(bump=0.0005)  # inside the tolerance
        self.assertEqual(self.run_check()[0], 0)

    def test_input_problems(self) -> None:
        (self.model_dir / small_model.ROUTING_FILENAME).unlink()
        code, _, err = self.run_check()
        self.assertEqual(code, 2)
        self.assertIn("routing.json", err)
        write_routing(self.model_dir)
        self.predictions.write_text("", encoding="utf-8")
        code, _, err = self.run_check()
        self.assertEqual(code, 2)
        self.assertIn("不在预测文件里", err)

    @unittest.skipIf(HAS_TORCH, "torch is installed here")
    def test_without_torch_it_says_how_to_install(self) -> None:
        code, _, err = self.run_check(scorer=SmallModelScorer)
        self.assertEqual(code, 2)
        self.assertIn("install_backend.sh --small-model", err)


class CheckingTests(_LiveBase):
    """Pairs the small model took are final: never sent to checking, whatever their confidence; the strong model's
    pairs are checked as before."""

    def setUp(self) -> None:
        super().setUp()
        self.chat = VerifyChat()
        patcher = mock.patch("app.relations.llm.urllib_request.urlopen", side_effect=self.chat)
        patcher.start()
        self.addCleanup(patcher.stop)
        # Temperature 6 and threshold 0.4: 甲 is still taken, but every one of its pairs has a confidence of
        # about 0.45. 乙 stays with the strong model, which answers 乙其他 with none at confidence 0.3.
        write_routing(self.model_dir, rules={"none_link": {"temperature": 6.0, "threshold": 0.4},
                                             "none_only": {"temperature": 6.0, "threshold": 0.4}})
        self.write_note(OLD_NONE, _section("乙其他", "乙", "乙不动@0.3"))

    def test_taken_pairs_below_half_are_not_checked(self) -> None:
        captured = {}
        real = analyze._Run._compile

        def spy(run, pairs, judgments):  # noqa: ANN001, ANN202
            captured["judgments"] = judgments
            return real(run, pairs, judgments)

        with mock.patch.object(analyze._Run, "_compile", spy):
            result = self.analyze(env=self.on_env(KS_RELATION_VERIFY="on"))
        self.assertEqual(self.counts(result), (2, 1, 0))
        small = [j for j in captured["judgments"] if analyze.SMALL_MODEL_FLAG in j.flags]
        self.assertTrue(small)
        for judgment in small:
            self.assertLess(judgment.confidence, 0.5)
            self.assertTrue(should_escalate(judgment))  # the shared rule alone would send it
        checked = {_TASK_OLD_RE.search(request["messages"][1]["content"]).group(1)
                   for request in self.chat.verify_requests}
        self.assertEqual(checked, {OLD_SUPERSEDE, OLD_NONE})  # the strong model's: L3, and none at 0.3
        self.assertEqual(result.pairs_escalated, 2)
        rows = self.ledger_rows("job-1")
        self.assertEqual(sum(1 for row in rows if row.system == "C"), len(self.chat.verify_requests))


class LedgerTests(_LiveBase):
    def test_the_small_model_writes_no_ledger_row(self) -> None:
        self.analyze("job-on", env=self.on_env())
        rows = self.ledger_rows("job-on")
        self.assertEqual(sum(1 for row in rows if row.kind == "chat"), 1)  # 乙's first pass only
        self.assertTrue(all(row.system != "D" for row in rows))


if __name__ == "__main__":
    unittest.main()
