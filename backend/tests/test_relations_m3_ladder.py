"""Tests for T24a: eval/relations/m3_ladder.py (one split: run, check, score,
compare, summarize).

Every fixture is made up here; nothing under ``data/private/`` is read. The
judging runs are written by ``FakeLaunch`` (no model, no subprocess); the
scoring and comparison scripts are the real ones, called in-process.

Fixture (planted-v1; the dev split is what the ladder runs on):

  split  section  pair  program label (acc)        category
  dev    N1/s1    p1    merge [merge, supersede]   dup
                  p2    (none)
  dev    N2/s1    p3    none  [link, none]         unrelated
  test   N3/s1    p4    merge [merge, supersede]   dup
  test   N4/s1    p5    none  [link, none]         unrelated

  dev: labeled new sections 2 (N1/s1, N2/s1), should-propose 1 (N1/s1)

  system  p1         p2     p3     -> harmful  miss  unlabeled proposals
  A1      none       none   merge     1/2      1/1   0
  A2      supersede  merge  none      0/2      0/1   1
  B       merge      none   merge     1/2      0/1   0
  B+      merge      none   none      0/2      0/1   0
  C0      merge      none   link      0/2      0/1   0
  C       none       none   none      0/2      1/1   0

  On replay-v2 (primary labels, no ``accepted``) A2's supersede on p1 differs
  from gold merge: A2 there is harmful 1/2 and missed 1/1; the rest as above.
"""
from __future__ import annotations

from contextlib import nullcontext, redirect_stderr, redirect_stdout
from datetime import datetime, timezone
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest import mock

from app.relations.contracts import CandidatePair, PairJudgment, Relation, RunManifest, UsageRecord
from app.relations.jsonl import read_jsonl
from tests.test_relations_bplus import _guide
from tests.test_relations_hard_scoring import make_label, make_pair, write_jsonl

M, S, L, N = Relation.MERGE, Relation.SUPERSEDE, Relation.LINK, Relation.NONE
_ROOT = Path(__file__).resolve().parents[2]
_EVAL = _ROOT / "eval" / "relations"
_MODULES: dict[str, object] = {}


def _load(name: str):  # noqa: ANN202
    if name not in _MODULES:
        spec = importlib.util.spec_from_file_location(f"{name}_under_test", _EVAL / f"{name}.py")
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module  # dataclasses look their module up there
        spec.loader.exec_module(module)
        _MODULES[name] = module
    return _MODULES[name]


ladder = _load("m3_ladder")

PREDICTIONS: dict[str, dict[str, Relation]] = {
    "A1": {"p1": N, "p2": N, "p3": M},
    "A2": {"p1": S, "p2": M, "p3": N},
    "B": {"p1": M, "p2": N, "p3": M},
    "Bplus": {"p1": M, "p2": N, "p3": N},
    "C0": {"p1": M, "p2": N, "p3": L},
    "C": {"p1": N, "p2": N, "p3": N},
}
HARMFUL_MISS = {"A1": ((1, 2), (1, 1)), "A2": ((0, 2), (0, 1)), "B": ((1, 2), (0, 1)),
                "Bplus": ((0, 2), (0, 1)), "C0": ((0, 2), (0, 1)), "C": ((0, 2), (1, 1))}
REAL_HARMFUL_MISS = {**HARMFUL_MISS, "A2": ((1, 2), (1, 1))}
SECRETS = ("made-up", "编造")
# What run_judges.py records as prompt_version for B / B+ on these section-pair datasets by default.
FIRST_PASS_DEFAULT_PROMPTS = {"B": "b_v2", "Bplus": "bplus_v1"}


def fixture_pairs(version: str = "planted-v1") -> list[CandidatePair]:
    rows = [("p1", "dev", "N1"), ("p2", "dev", "N1"), ("p3", "dev", "N2"), ("p4", "test", "N3"), ("p5", "test", "N4")]
    return [make_pair(pid, split=split, note=note, section="s1", version=version) for pid, split, note in rows]


def fixture_labels(annotator: str = "program") -> list:
    accepted = annotator == "program"
    return [
        make_label("p1", M, [M, S] if accepted else None, category="dup", annotator=annotator),
        make_label("p3", N, [L, N] if accepted else None, category="unrelated", annotator=annotator),
        make_label("p4", M, [M, S] if accepted else None, category="dup", annotator=annotator),
        make_label("p5", N, [L, N] if accepted else None, category="unrelated", annotator=annotator),
    ]


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _options(argv: list[str]) -> dict[str, str]:
    options, index = {}, 0
    while index < len(argv):
        if index + 1 < len(argv) and not argv[index + 1].startswith("--"):
            options[argv[index]] = argv[index + 1]
            index += 2
        else:
            options[argv[index]] = "true"
            index += 1
    return options


def write_fake_run(
    run_dir: Path, system: str, pairs_path: Path, *, guide: Path | None = None, from_run: Path | None = None,
    started: datetime | None = None, dirty: bool = True, drop: tuple[str, ...] = (), failed_chat: int = 0,
    void: bool = False, predictions: dict[str, Relation] | None = None, dataset_version: str = "planted-v1",
    prompt_version: str | None = None, thinking: str | None = None,
) -> RunManifest:
    """B / B+ record a ``prompt_version`` as run_judges.py does (default b_v2 / bplus_v1); ``thinking``
    is recorded only when given (a run made before E3a has no such key)."""
    pairs = [pair for pair in read_jsonl(pairs_path, CandidatePair) if isinstance(pair, CandidatePair)]
    started = started or datetime(2026, 12, 8, 1, tzinfo=timezone.utc)
    run_id = f"{system}-{started:%Y%m%d-%H%M%S}-fixture"
    chosen = predictions if predictions is not None else PREDICTIONS[system]
    judgments = [
        PairJudgment(run_id=run_id, system=system, pair_id=pair.pair_id, new_note_key=pair.new_note.note_key,  # type: ignore[arg-type]
                     relation=chosen.get(pair.pair_id, N), status="ok")
        for pair in pairs
        if pair.pair_id not in drop
    ]
    run_dir.mkdir(parents=True)
    judgments_path = run_dir / "judgments.jsonl"
    write_jsonl(judgments_path, judgments)
    ledger: list[UsageRecord] = []
    if system in ("B", "Bplus", "C", "C0"):
        notes = sorted({pair.new_note.note_key for pair in pairs})
        statuses = ["failed"] * failed_chat + ["ok"] * len(notes)
        for index, status in enumerate(statuses):
            ledger.append(UsageRecord(
                call_id=f"{system}-{index}", run_id=run_id, system=system, kind="chat",  # type: ignore[arg-type]
                new_note_key=notes[index % len(notes)], provider="test", model="m1", prompt_version="v",
                input_tokens=100, output_tokens=10, status=status, started_at=started,  # type: ignore[arg-type]
            ))
        if system in ("C", "C0"):
            ledger.append(UsageRecord(
                call_id="copied", run_id=run_id, system="Bplus", kind="chat", new_note_key=notes[0], provider="test",
                model="m1", input_tokens=5, status="failed", started_at=started, flags=["from_run:Bplus-x"],
            ))
        write_jsonl(run_dir / "ledger.jsonl", ledger)
    inputs = {str(pairs_path): _sha(pairs_path)}
    if guide is not None:
        inputs[str(guide)] = _sha(guide)
    config: dict[str, object] = {"system": system, "dataset_version": dataset_version, "limit": None, "model": "m1"}
    if system in FIRST_PASS_DEFAULT_PROMPTS:
        config["prompt_version"] = prompt_version or FIRST_PASS_DEFAULT_PROMPTS[system]
    if thinking is not None:
        config["thinking"] = thinking
    if from_run is not None:
        upstream = RunManifest.model_validate_json((from_run / "manifest.json").read_text(encoding="utf-8"))
        config["upstream_run_id"] = upstream.run_id
        config["counts"] = {"total_pairs": len(pairs), "total_new_sections": 2, "escalated_pairs": 2,
                            "escalated_new_sections": 1, "changed": 1, "incomplete": 0}
        if void:
            config["invalid_reason"] = "作废"
    manifest = RunManifest(
        run_id=run_id, argv=["fake"], started_at=started, finished_at=started, git_commit="f" * 40,
        git_dirty=dirty, inputs=inputs, outputs={str(judgments_path): _sha(judgments_path)}, config=config,
    )
    (run_dir / "manifest.json").write_text(manifest.model_dump_json(), encoding="utf-8")
    return manifest


class FakeLaunch:
    """Stands in for ``launch_process``: judging runs are written by
    ``write_fake_run``; scoring / comparison scripts run in-process."""

    def __init__(self, **run_options: dict) -> None:
        self.events: list[tuple[str, str]] = []
        self.run_commands: dict[str, dict[str, str]] = {}  # system -> the options its run was launched with
        self.run_options = run_options  # system -> extra write_fake_run kwargs (+ "exit_code")
        self.dataset_version = "planted-v1"

    def __call__(self, cmd: list[str], stdout_path: Path, stderr_path: Path | None):  # noqa: ANN204
        script = Path(cmd[1]).stem
        argv = cmd[2:]
        options = _options(argv)
        stdout_path.parent.mkdir(parents=True, exist_ok=True)
        if script in ("run_judges", "run_verify"):
            system = options["--system"]
            self.events.append(("launch", system))
            self.run_commands[system] = options
            extra = dict(self.run_options.get(system, {}))
            code = extra.pop("exit_code", 0)
            if script == "run_judges" and system in FIRST_PASS_DEFAULT_PROMPTS:
                # As run_judges.py (E3a) records them: the prompt version it judged with and config.thinking.
                extra.setdefault("prompt_version", options.get("--prompt-version"))
                extra.setdefault("thinking", "disabled" if options.get("--thinking") == "off" else "default")

            def wait() -> int:
                self.events.append(("wait", system))
                write_fake_run(
                    Path(options["--out"]), system, Path(options["--pairs"]),
                    guide=Path(options["--guide"]) if "--guide" in options else None,
                    from_run=Path(options["--from-run"]) if "--from-run" in options else None,
                    dataset_version=self.dataset_version, **extra,
                )
                stdout_path.write_text(f"fake {system}\n", encoding="utf-8")
                return code

            return wait
        self.events.append(("script", script))
        module = _load(script)
        with stdout_path.open("w", encoding="utf-8") as out:
            err_cm = stderr_path.open("w", encoding="utf-8") if stderr_path is not None else nullcontext(out)
            with err_cm as err, redirect_stdout(out), redirect_stderr(err):
                code = module.main(argv)
        return lambda: code


class LadderCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        _make_inputs(self, Path(self.tmp.name))

    def argv(self, *extra: str, split: str = "dev", out: Path | None = None) -> list[str]:
        return [
            "--pairs", str(self.pairs), "--labels", str(self.labels), "--guide", str(self.guide),
            "--repo", str(self.repo), "--split", split, "--out", str(out or self.out), *extra,
        ]

    def run_ladder(self, argv: list[str], launch: FakeLaunch | None = None, *, dirty: bool = True) -> tuple[int, str, str]:
        launch = launch or FakeLaunch()
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = ladder.main(argv, launch=launch, is_dirty=lambda: dirty, sleep=lambda _s: None)
        return code, stdout.getvalue(), stderr.getvalue()

    def summary(self, out: Path | None = None) -> dict:
        return json.loads(((out or self.out) / "ladder_summary.json").read_text(encoding="utf-8"))


def _make_inputs(case: object, root: Path) -> None:
    case.root = root  # type: ignore[attr-defined]
    case.pairs = root / "data" / "pairs.jsonl"  # type: ignore[attr-defined]
    case.pairs.parent.mkdir()  # type: ignore[attr-defined]
    write_jsonl(case.pairs, fixture_pairs())  # type: ignore[attr-defined]
    case.labels = root / "data" / "labels.program.jsonl"  # type: ignore[attr-defined]
    write_jsonl(case.labels, fixture_labels())  # type: ignore[attr-defined]
    case.guide = root / "data" / "guide.json"  # type: ignore[attr-defined]
    case.guide.write_text(json.dumps(_guide(), ensure_ascii=False), encoding="utf-8")  # type: ignore[attr-defined]
    case.repo = root / "vault"  # type: ignore[attr-defined]
    case.repo.mkdir()  # type: ignore[attr-defined]
    case.out = root / "batch"  # type: ignore[attr-defined]


class CutSplitTests(unittest.TestCase):
    def test_lines_are_kept_byte_for_byte(self) -> None:
        data = (
            b'{"split": "dev", "pair_id": "a"}\n'
            b'{"pair_id":"b","split":"test"}\n'
            b"\n"
            b'{"pair_id":"c",  "split":"dev"}\n'
        )
        self.assertEqual(ladder.cut_split(data, "dev"), b'{"split": "dev", "pair_id": "a"}\n{"pair_id":"c",  "split":"dev"}\n')
        self.assertEqual(ladder.cut_split(data, "test"), b'{"pair_id":"b","split":"test"}\n')
        self.assertIs(ladder.cut_split(data, "all"), data)

    def test_systems_are_put_in_run_order(self) -> None:
        self.assertEqual(ladder.parse_systems("C,A1,Bplus"), ["A1", "Bplus", "C"])
        with self.assertRaises(ladder.LadderError):
            ladder.parse_systems("A1,D")


class FullBatchTests(LadderCase):
    """One batch of all six systems, run once for the whole class."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp_class = tempfile.TemporaryDirectory()
        _make_inputs(cls, Path(cls.tmp_class.name))
        cls.launch = FakeLaunch()
        cls.code, cls.stdout, cls.stderr = cls.run_ladder(cls, cls.argv(cls, "--trial"), cls.launch)  # type: ignore[arg-type]

    @classmethod
    def tearDownClass(cls) -> None:
        cls.tmp_class.cleanup()

    def setUp(self) -> None:  # the class-level batch is the fixture
        pass

    def test_exit_code_and_the_cut_split(self) -> None:
        self.assertEqual(self.code, 0, self.stderr)
        cut = (self.out / "pairs.jsonl").read_bytes()
        source_lines = self.pairs.read_bytes().splitlines(keepends=True)
        self.assertEqual(cut, b"".join(source_lines[:3]))
        inputs = self.summary()["inputs"]
        self.assertEqual(inputs["pairs_source_sha256"], _sha(self.pairs))
        self.assertEqual(inputs["pairs_sha256"], _sha(self.out / "pairs.jsonl"))
        self.assertNotEqual(inputs["pairs_source_sha256"], inputs["pairs_sha256"])
        self.assertEqual(inputs["labels_sha256"], _sha(self.labels))
        self.assertEqual(inputs["guide_sha256"], _sha(self.guide))
        self.assertEqual((inputs["n_pairs_source"], inputs["n_pairs"], inputs["new_section_count"]), (5, 3, 2))

    def test_run_order_and_parallel_phases(self) -> None:
        runs = [event for event in self.launch.events if event[0] in ("launch", "wait")]
        self.assertEqual(runs, [
            ("launch", "A1"), ("wait", "A1"), ("launch", "A2"), ("wait", "A2"),
            ("launch", "B"), ("launch", "Bplus"), ("wait", "B"), ("wait", "Bplus"),
            ("launch", "C"), ("launch", "C0"), ("wait", "C"), ("wait", "C0"),
        ])
        for system in ("C", "C0"):
            manifest = json.loads((self.out / system / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["config"]["upstream_run_id"], self.summary()["runs"]["Bplus"]["run_id"])

    def test_numbers_per_system(self) -> None:
        summary = self.summary()
        self.assertEqual(summary["systems"], ["A1", "A2", "B", "Bplus", "C0", "C"])
        self.assertEqual(summary["split_keys"], ["dev"])
        for system, (harmful, miss) in HARMFUL_MISS.items():
            block = summary["results"][system]["by_split"]["dev"]
            self.assertEqual((block["harmful"]["k"], block["harmful"]["n"]), harmful, system)
            self.assertEqual((block["miss"]["k"], block["miss"]["n"]), miss, system)
            self.assertIn("upper95", block["harmful"])
            self.assertIsNotNone(summary["results"][system]["scoring_run_id"])
            self.assertEqual(summary["runs"][system]["source"], "ran")
        self.assertEqual(summary["results"]["A2"]["by_split"]["dev"]["unlabeled_l3_proposals"], 1)
        self.assertEqual(summary["results"]["A1"]["by_category"]["unrelated"]["harmful"]["k"], 1)
        self.assertEqual(summary["results"]["B"]["token_mean_per_section"], 110.0)

    def test_failed_chat_calls_and_verify_counts(self) -> None:
        summary = self.summary()
        self.assertEqual(summary["runs"]["B"]["check"]["chat_total"], 2)
        # C's own calls only: the row copied from the B+ run is not this run's call.
        self.assertEqual((summary["runs"]["C"]["check"]["chat_failed"], summary["runs"]["C"]["check"]["chat_total"]), (0, 2))
        self.assertEqual(summary["results"]["C"]["failed_calls"]["chat_failed"], 1)
        verify = summary["verify"]["C"]
        self.assertEqual(verify["escalated_pairs"], {"k": 2, "n": 3})
        self.assertEqual(verify["escalated_new_sections"], {"k": 1, "n": 2})
        self.assertEqual((verify["changed"], verify["incomplete"]), (1, 0))
        self.assertEqual(sorted(summary["verify"]), ["C", "C0"])

    def test_four_comparisons(self) -> None:
        comparisons = self.summary()["comparisons"]
        self.assertEqual(list(comparisons), ["B-vs-Bplus", "Bplus-vs-C", "C0-vs-C", "B-vs-C"])
        b_bplus = comparisons["B-vs-Bplus"]
        self.assertEqual(b_bplus["harmful"]["table"], {"both_wrong": 0, "only_a_wrong": 1, "only_b_wrong": 0, "both_right": 1})
        for key in ("mcnemar_p", "rate_diff_a_minus_b", "bootstrap_ci_a_minus_b"):
            self.assertIn(key, b_bplus["harmful"])
            self.assertIn(key, b_bplus["miss"])
        self.assertEqual(comparisons["C0-vs-C"]["miss"]["table"]["only_b_wrong"], 1)
        self.assertTrue((self.out / "compare" / "B-vs-C" / "compare.json").exists())

    def test_summary_flags_and_no_note_text(self) -> None:
        summary = self.summary()
        self.assertEqual(summary["kind"], "m3-ladder-summary")
        self.assertEqual((summary["dataset_version"], summary["split"], summary["trial"]), ("planted-v1", "dev", True))
        self.assertFalse(summary["official"])
        self.assertTrue(summary["same_day"]["same_utc_day"])
        self.assertIsNone(summary["link_rules"])
        for run in summary["runs"].values():
            self.assertTrue(run["started_at"].startswith("2026-12-08T01:00"))
            self.assertIsNotNone(run["finished_at"])
        text = (self.out / "ladder_summary.json").read_text(encoding="utf-8")
        for secret in SECRETS:
            self.assertNotIn(secret, text)
            self.assertNotIn(secret, self.stdout)
        self.assertIn("| B+ | Bplus-", self.stdout)



class ResumeTests(LadderCase):
    def setUp(self) -> None:
        super().setUp()
        code, _stdout, stderr = self.run_ladder(self.argv("--trial", "--systems", "A1,A2,B,Bplus,C"))
        self.assertEqual(code, 0, stderr)

    def test_resume_skips_finished_runs(self) -> None:
        launch = FakeLaunch()
        code, stdout, stderr = self.run_ladder(self.argv("--trial", "--systems", "A1,A2,B,Bplus,C"), launch)
        self.assertEqual(code, 0, stderr)
        self.assertFalse([event for event in launch.events if event[0] in ("launch", "wait")])
        summary = self.summary()
        self.assertEqual({run["source"] for run in summary["runs"].values()}, {"resumed"})
        self.assertIn("接着用 --out 里的运行", stdout)
        # Adding C0 later runs only C0, from the B+ run already in --out.
        launch = FakeLaunch()
        code, _stdout, stderr = self.run_ladder(self.argv("--trial"), launch)
        self.assertEqual(code, 0, stderr)
        self.assertEqual([event for event in launch.events if event[0] == "launch"], [("launch", "C0")])
        self.assertEqual(self.summary()["runs"]["C0"]["source"], "ran")

    def test_resume_refuses_a_run_whose_judgments_changed(self) -> None:
        with (self.out / "A2" / "judgments.jsonl").open("a", encoding="utf-8") as handle:
            handle.write("\n")
        code, _stdout, stderr = self.run_ladder(self.argv("--trial"))
        self.assertEqual(code, 1)
        self.assertIn("A2/ 不是跑完的运行", stderr)

    def test_resume_refuses_another_split_in_the_same_out(self) -> None:
        code, _stdout, stderr = self.run_ladder(self.argv("--trial", split="all"))
        self.assertEqual(code, 1)
        self.assertIn("pairs.jsonl 和这次切出来的不一样", stderr)


class PrecheckTests(LadderCase):
    def test_dirty_tree_is_refused_without_trial(self) -> None:
        code, _stdout, stderr = self.run_ladder(self.argv(), dirty=True)
        self.assertEqual(code, 1)
        self.assertIn("工作区有未提交的改动", stderr)
        self.assertFalse(self.out.exists())

    def test_bad_guide_is_refused(self) -> None:
        self.guide.write_text(json.dumps({"rules": []}), encoding="utf-8")
        code, _stdout, stderr = self.run_ladder(self.argv("--trial"))
        self.assertEqual(code, 1)
        self.assertIn("规范文件没过校验", stderr)
        # A given guide is checked even when no system of the batch reads it.
        code, _stdout, stderr = self.run_ladder(self.argv("--trial", "--systems", "A1"))
        self.assertEqual(code, 1)
        self.assertIn("规范文件没过校验", stderr)

    def test_other_datasets_are_refused(self) -> None:
        write_jsonl(self.pairs, fixture_pairs(version="replay-v1"))
        code, _stdout, stderr = self.run_ladder(self.argv("--trial"))
        self.assertEqual(code, 1)
        self.assertIn("pairs 必须是", stderr)

    def test_unfinished_run_or_unknown_entry_in_out_is_refused(self) -> None:
        (self.out / "B").mkdir(parents=True)
        (self.out / "B" / "ledger.jsonl").write_text("", encoding="utf-8")
        code, _stdout, stderr = self.run_ladder(self.argv("--trial"))
        self.assertEqual(code, 1)
        self.assertIn("B/ 不是跑完的运行", stderr)
        (self.out / "B" / "ledger.jsonl").unlink()
        (self.out / "B").rmdir()
        (self.out / "notes.txt").write_text("x", encoding="utf-8")
        code, _stdout, stderr = self.run_ladder(self.argv("--trial"))
        self.assertEqual(code, 1)
        self.assertIn("不认识的 notes.txt", stderr)

    def test_missing_guide_repo_or_bplus(self) -> None:
        base = ["--pairs", str(self.pairs), "--labels", str(self.labels), "--split", "dev", "--out", str(self.out),
                "--trial"]
        for argv, message in (
            ([*base, "--repo", str(self.repo), "--systems", "A1,Bplus"], "--guide"),
            ([*base, "--guide", str(self.guide), "--systems", "Bplus,C"], "--repo"),
            (self.argv("--trial", "--systems", "C0"), "要有 Bplus"),
        ):
            code, _stdout, stderr = self.run_ladder(argv)
            self.assertEqual(code, 1, argv)
            self.assertIn(message, stderr)


class RunFailureTests(LadderCase):
    def test_too_many_failed_or_missing_judgments_stop_the_batch(self) -> None:
        launch = FakeLaunch(B={"drop": ("p2",)})
        code, _stdout, stderr = self.run_ladder(self.argv("--trial"), launch)
        self.assertEqual(code, 1)
        self.assertIn("失败加缺的判断 1/3 超过 5%", stderr)
        self.assertTrue((self.out / "B" / "manifest.json").exists())  # kept
        self.assertTrue((self.out / "Bplus" / "manifest.json").exists())  # its twin finished too
        self.assertFalse((self.out / "C").exists())
        self.assertFalse((self.out / "scores").exists())
        self.assertFalse((self.out / "ladder_summary.json").exists())

    def test_five_percent_is_the_bar(self) -> None:
        pair_ids = {f"x{i}" for i in range(20)}
        pairs = [make_pair(pid, split="dev", note=f"N{pid}", section="s1") for pid in sorted(pair_ids)]
        pairs_path = self.root / "twenty.jsonl"
        write_jsonl(pairs_path, pairs)
        kwargs = dict(pair_ids=pair_ids, cut_path=pairs_path, cut_sha=_sha(pairs_path), same_file=True,
                      dataset_version="planted-v1", guide_sha=None, bplus_run_id=None, require_official=False)
        write_fake_run(self.root / "one", "A1", pairs_path, drop=("x0",), predictions={})
        write_fake_run(self.root / "two", "A1", pairs_path, drop=("x0", "x1"), predictions={})
        self.assertTrue(ladder.check_run("A1", self.root / "one", **kwargs)["ok"])
        two = ladder.check_run("A1", self.root / "two", **kwargs)
        self.assertFalse(two["ok"])
        self.assertEqual((two["missing_judgments"], two["failed_or_missing_share"]), (2, 0.1))

    def test_void_verify_run_exit_code_is_a_failure(self) -> None:
        launch = FakeLaunch(C={"exit_code": 2, "void": True})
        code, _stdout, stderr = self.run_ladder(self.argv("--trial"), launch)
        self.assertEqual(code, 1)
        self.assertIn("退出码 2（run_verify.py 的作废退出码", stderr)
        self.assertIn("fake C", stderr)  # the run's last lines are printed
        self.assertFalse((self.out / "ladder_summary.json").exists())

    def test_nonzero_exit_of_a_judge_stops_the_batch(self) -> None:
        launch = FakeLaunch(A1={"exit_code": 1})
        code, _stdout, stderr = self.run_ladder(self.argv("--trial"), launch)
        self.assertEqual(code, 1)
        self.assertIn("A1 的运行 退出码 1", stderr)
        self.assertNotIn(("launch", "A2"), launch.events)


class ReuseAndOfficialTests(LadderCase):
    def _reuse_dir(self, pairs_path: Path, *, dirty: bool = True, started: dict | None = None) -> Path:
        reuse = self.root / "trial"
        bplus = None
        for system in ("A1", "A2", "B", "Bplus", "C0", "C"):
            write_fake_run(
                reuse / system, system, pairs_path,
                guide=self.guide if system in ("Bplus", "C", "C0") else None,
                from_run=bplus if system in ("C", "C0") else None, dirty=dirty,
                started=(started or {}).get(system),
            )
            if system == "Bplus":
                bplus = reuse / system
        return reuse

    def test_reuse_runs_judged_on_a_file_with_the_same_sha(self) -> None:
        elsewhere = self.root / "elsewhere.jsonl"
        elsewhere.write_bytes(b"".join(self.pairs.read_bytes().splitlines(keepends=True)[:3]))
        reuse = self._reuse_dir(elsewhere)
        launch = FakeLaunch()
        code, stdout, stderr = self.run_ladder(self.argv("--trial", "--reuse-runs", str(reuse)), launch)
        self.assertEqual(code, 0, stderr)
        self.assertFalse([event for event in launch.events if event[0] == "launch"])
        self.assertEqual({run["source"] for run in self.summary()["runs"].values()}, {"reused"})
        self.assertIn("沿用 --reuse-runs 的运行", stdout)
        self.assertEqual(self.summary()["results"]["C"]["by_split"]["dev"]["miss"], {"k": 1, "n": 1})

    def test_reuse_runs_on_other_pairs_are_refused(self) -> None:
        reuse = self._reuse_dir(self.pairs)  # judged all five pairs, not the dev cut
        code, _stdout, stderr = self.run_ladder(self.argv("--trial", "--reuse-runs", str(reuse)))
        self.assertEqual(code, 1)
        self.assertIn("sha256 不同", stderr)
        self.assertFalse((self.out / "pairs.jsonl").exists())

    def test_model_runs_on_two_utc_days_are_flagged(self) -> None:
        cut = self.root / "cut.jsonl"
        cut.write_bytes(b"".join(self.pairs.read_bytes().splitlines(keepends=True)[:3]))
        late, next_day = datetime(2026, 12, 7, 23, 59, tzinfo=timezone.utc), datetime(2026, 12, 8, 0, 5, tzinfo=timezone.utc)
        reuse = self._reuse_dir(cut, started={"B": late, "Bplus": late, "C": next_day, "C0": next_day})
        code, stdout, stderr = self.run_ladder(self.argv("--trial", "--reuse-runs", str(reuse)))
        self.assertEqual(code, 0, stderr)
        day = self.summary()["same_day"]
        self.assertFalse(day["same_utc_day"])
        self.assertEqual(day["start_days_utc"], {"B": "2026-12-07", "Bplus": "2026-12-07", "C0": "2026-12-08", "C": "2026-12-08"})
        self.assertIn("跨了两个 UTC 自然日", stdout)
        self.assertEqual(self.summary()["runs"]["C"]["started_at"], next_day.isoformat())

    def test_official_needs_a_clean_tree_and_official_runs(self) -> None:
        cut = self.root / "cut.jsonl"
        cut.write_bytes(b"".join(self.pairs.read_bytes().splitlines(keepends=True)[:3]))
        clean = ("a" * 40, False, None)
        with mock.patch("app.relations.manifest.git_state", return_value=clean), \
                mock.patch.object(ladder, "git_state", return_value=clean):
            dirty_reuse = self._reuse_dir(cut, dirty=True)
            code, _stdout, stderr = self.run_ladder(self.argv("--reuse-runs", str(dirty_reuse)), dirty=False)
            self.assertEqual(code, 1)
            self.assertIn("不是 official=true", stderr)

            shutil.rmtree(dirty_reuse)
            clean_reuse = self._reuse_dir(cut, dirty=False)
            out = self.root / "official"
            code, _stdout, stderr = self.run_ladder(self.argv("--reuse-runs", str(clean_reuse), out=out), dirty=False)
            self.assertEqual(code, 0, stderr)
            self.assertTrue(self.summary(out)["official"])
            out_trial = self.root / "trial-out"
            code, _stdout, stderr = self.run_ladder(
                self.argv("--trial", "--reuse-runs", str(clean_reuse), out=out_trial), dirty=False
            )
            self.assertEqual(code, 0, stderr)
            self.assertFalse(self.summary(out_trial)["official"])


class ReplayConfigTests(LadderCase):
    def _config(self) -> Path:
        path = self.root / "data" / "replay_config.json"
        path.write_text(json.dumps({"exclude_dirs": ["模板"]}, ensure_ascii=False), encoding="utf-8")
        return path

    def test_config_goes_to_the_verify_runs_only(self) -> None:
        config = self._config()
        launch = FakeLaunch()
        code, _stdout, stderr = self.run_ladder(self.argv("--trial", "--config", str(config)), launch)
        self.assertEqual(code, 0, stderr)
        for system in ("C", "C0"):
            self.assertEqual(launch.run_commands[system]["--config"], str(config.resolve()), system)
        for system in ("A1", "A2", "B", "Bplus"):
            self.assertNotIn("--config", launch.run_commands[system], system)

    def test_c_on_the_real_vault_needs_the_config(self) -> None:
        for version in ("replay-v2", "revision-v1"):
            write_jsonl(self.pairs, fixture_pairs(version=version))
            code, _stdout, stderr = self.run_ladder(self.argv("--trial"))
            self.assertEqual(code, 1, version)
            self.assertIn("--config", stderr)
            self.assertFalse(self.out.exists())
            # Without C nothing reads the vault, so no config is asked for.
            other_out = self.root / f"a1-{version}"
            code, _stdout, stderr = self.run_ladder(self.argv("--trial", "--systems", "A1", out=other_out))
            self.assertNotIn("--config", stderr, version)

    def test_a_config_that_is_not_a_file_is_refused(self) -> None:
        code, _stdout, stderr = self.run_ladder(self.argv("--trial", "--config", str(self.root / "missing.json")))
        self.assertEqual(code, 1)
        self.assertIn("--config 指定的文件不存在", stderr)


class FirstPassOptionsTests(LadderCase):
    """E3a: --first-pass-thinking and --request-format reach B and B+ only."""

    def _ladder(self, *extra: str) -> object:
        config = self.root / "data" / "replay_config.json"
        config.write_text("{}", encoding="utf-8")
        args = ladder._build_arg_parser().parse_args(self.argv("--trial", "--config", str(config), *extra))
        return ladder.Ladder(args, FakeLaunch(), lambda _s: None)

    def test_default_commands_are_the_pre_e3a_ones(self) -> None:
        """【测】默认值下拼出来的命令和改之前完全相同（改之前的 run_command 照抄成字面量）。"""
        built = self._ladder()
        out, exe = self.out.resolve(), sys.executable
        cut, guide, repo = str(out / "pairs.jsonl"), str(self.guide.resolve()), str(self.repo.resolve())
        config = str((self.root / "data" / "replay_config.json").resolve())
        bplus_dir = out / "Bplus"
        judges, verify = str(_EVAL / "run_judges.py"), str(_EVAL / "run_verify.py")
        expected = {
            "A1": [exe, judges, "--system", "A1", "--pairs", cut, "--out", str(out / "A1")],
            "A2": [exe, judges, "--system", "A2", "--pairs", cut, "--out", str(out / "A2")],
            "B": [exe, judges, "--system", "B", "--pairs", cut, "--out", str(out / "B")],
            "Bplus": [exe, judges, "--system", "Bplus", "--pairs", cut, "--guide", guide, "--out", str(out / "Bplus")],
            "C": [exe, verify, "--system", "C", "--pairs", cut, "--from-run", str(bplus_dir), "--guide", guide,
                  "--repo", repo, "--config", config, "--out", str(out / "C")],
            "C0": [exe, verify, "--system", "C0", "--pairs", cut, "--from-run", str(bplus_dir), "--guide", guide,
                   "--repo", repo, "--config", config, "--out", str(out / "C0")],
        }
        for system, command in expected.items():
            self.assertEqual(built.run_command(system, bplus_dir), command, system)
        explicit = self._ladder("--first-pass-thinking", "default", "--request-format", "v2")
        for system, command in expected.items():
            self.assertEqual(explicit.run_command(system, bplus_dir), command, system)

    def test_the_two_options_reach_b_and_bplus_only(self) -> None:
        default, chosen = self._ladder(), self._ladder("--first-pass-thinking", "off", "--request-format", "v3")
        bplus_dir = self.out.resolve() / "Bplus"
        for system in ("A1", "A2", "C", "C0"):
            self.assertEqual(chosen.run_command(system, bplus_dir), default.run_command(system, bplus_dir), system)
        for system, prompt in (("B", "b_v3"), ("Bplus", "bplus_v2")):
            before = default.run_command(system, bplus_dir)
            self.assertEqual(
                chosen.run_command(system, bplus_dir),
                [*before[:-2], "--prompt-version", prompt, "--thinking", "off", *before[-2:]],
            )
        only_thinking = self._ladder("--first-pass-thinking", "off")
        self.assertEqual(only_thinking.run_command("B", None)[-4:-2], ["--thinking", "off"])
        self.assertNotIn("--prompt-version", only_thinking.run_command("B", None))

    def test_a_batch_records_both_and_a_resume_must_match(self) -> None:
        """【测】两个选项记进汇总；接着跑时已有的运行和这次要的档位、格式不一样就拒绝。"""
        launch = FakeLaunch()
        code, stdout, stderr = self.run_ladder(
            self.argv("--trial", "--first-pass-thinking", "off", "--request-format", "v3"), launch)
        self.assertEqual(code, 0, stderr)
        summary = self.summary()
        self.assertEqual((summary["first_pass_thinking"], summary["request_format"]), ("off", "v3"))
        self.assertEqual((summary["runs"]["B"]["prompt_version"], summary["runs"]["Bplus"]["prompt_version"]),
                         ("b_v3", "bplus_v2"))
        self.assertEqual(launch.run_commands["B"]["--thinking"], "off")
        for system in ("A1", "A2", "C", "C0"):
            self.assertNotIn("--thinking", launch.run_commands[system], system)
            self.assertNotIn("--prompt-version", launch.run_commands[system], system)
        self.assertIn("初判不带推理，请求格式 v3", stdout)
        # Resuming with the same two settings runs nothing again.
        launch = FakeLaunch()
        code, _stdout, stderr = self.run_ladder(
            self.argv("--trial", "--first-pass-thinking", "off", "--request-format", "v3"), launch)
        self.assertEqual(code, 0, stderr)
        self.assertEqual([event for event in launch.events if event[0] == "launch"], [])
        # Another thinking setting or another format: refused before anything runs.
        for extra, message in (
            (["--request-format", "v3"], "thinking='disabled'，这一批要的是 'default'"),
            (["--first-pass-thinking", "off"], "prompt_version='b_v3'，这一批要的是 'b_v2'"),
            ([], "prompt_version='bplus_v2'，这一批要的是 'bplus_v1'"),
        ):
            launch = FakeLaunch()
            code, _stdout, stderr = self.run_ladder(self.argv("--trial", *extra), launch)
            self.assertEqual(code, 1, extra)
            self.assertIn(message, stderr)
            self.assertIn("已有的运行没过检查，整批没有开始", stderr)
            self.assertEqual(launch.events, [])

    def test_a_default_batch_says_so_and_prints_no_mark(self) -> None:
        code, stdout, stderr = self.run_ladder(self.argv("--trial", "--systems", "A1,B"))
        self.assertEqual(code, 0, stderr)
        summary = self.summary()
        self.assertEqual((summary["first_pass_thinking"], summary["request_format"]), ("default", "v2"))
        self.assertIn("，非正式\n", stdout)
        self.assertNotIn("初判不带推理", stdout)
        # Without B or B+ in the batch the two options would only mislabel it.
        code, _stdout, stderr = self.run_ladder(
            self.argv("--trial", "--systems", "A1", "--first-pass-thinking", "off", out=self.root / "a1-only"))
        self.assertEqual(code, 1)
        self.assertIn("只管 B、B+", stderr)

    def test_reused_runs_must_match_too(self) -> None:
        """【测】--reuse-runs 的运行（这里是 E3a 之前的样子：不记 thinking）只能当默认档位用。"""
        cut = self.root / "cut.jsonl"
        cut.write_bytes(b"".join(self.pairs.read_bytes().splitlines(keepends=True)[:3]))
        reuse = self.root / "trial"
        for system in ("B", "Bplus"):
            write_fake_run(reuse / system, system, cut, guide=self.guide if system == "Bplus" else None)
        code, _stdout, stderr = self.run_ladder(self.argv("--trial", "--systems", "B,Bplus", "--reuse-runs", str(reuse)))
        self.assertEqual(code, 0, stderr)
        for extra, message in ((["--first-pass-thinking", "off"], "thinking='default'，这一批要的是 'disabled'"),
                               (["--request-format", "v3"], "prompt_version='b_v2'，这一批要的是 'b_v3'")):
            out = self.root / f"out-{extra[0]}"
            code, _stdout, stderr = self.run_ladder(
                self.argv("--trial", "--systems", "B,Bplus", "--reuse-runs", str(reuse), *extra, out=out))
            self.assertEqual(code, 1, extra)
            self.assertIn(message, stderr)
            self.assertFalse((out / "pairs.jsonl").exists())


class RealSetTests(LadderCase):
    def test_replay_v2_uses_score_py_and_the_link_rules_report(self) -> None:
        write_jsonl(self.pairs, fixture_pairs(version="replay-v2"))
        write_jsonl(self.labels, fixture_labels(annotator="primary"))
        launch = FakeLaunch()
        launch.dataset_version = "replay-v2"
        code, stdout, stderr = self.run_ladder(self.argv("--trial", "--systems", "A1,A2,B,Bplus"), launch)
        self.assertEqual(code, 0, stderr)
        scripts = [name for kind, name in launch.events if kind == "script"]
        self.assertEqual(scripts, ["score"] * 4 + ["link_rules_report", "compare_runs"])
        summary = self.summary()
        for system, (harmful, miss) in REAL_HARMFUL_MISS.items():
            if system not in summary["results"]:
                continue
            block = summary["results"][system]["by_split"]["dev"]
            self.assertEqual((block["harmful"]["k"], block["harmful"]["n"]), harmful, system)
            self.assertEqual((block["miss"]["k"], block["miss"]["n"]), miss, system)
            for key in ("merge_miss", "supersede_miss", "link_miss", "harmful_by_pair"):
                self.assertIn(key, block)
        self.assertEqual(summary["results"]["A2"]["by_split"]["dev"]["unlabeled_l3_proposals"], 1)
        self.assertEqual(summary["results"]["A1"]["by_split"]["dev"]["merge_miss"], {"k": 1, "n": 1})
        link = summary["link_rules"]
        self.assertEqual(link["judgments_run_id"], summary["runs"]["Bplus"]["run_id"])
        self.assertEqual(set(link["by_split"]["dev"]), {"L_spec", "Lp_spec"})
        self.assertEqual(link["by_split"]["dev"]["L_spec"]["new_sections"], 2)
        self.assertEqual(list(summary["comparisons"]), ["B-vs-Bplus"])
        for secret in SECRETS:
            self.assertNotIn(secret, (self.out / "ladder_summary.json").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
