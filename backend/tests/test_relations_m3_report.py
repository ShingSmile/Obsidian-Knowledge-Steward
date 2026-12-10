"""Tests for T24a: eval/relations/m3_report.py (M3 report and summary).

Every fixture is made up here. Most ladder summaries are written by
``make_ladder`` (hand-set numbers, below); one test feeds the report a
summary the real ``m3_ladder.py`` wrote (``FakeLaunch`` runs, see
``test_relations_m3_ladder``), so the two scripts are checked to fit.

Combined fixture (test splits; harmful k/n, miss k/n):

  revision-v1 test  B 1/10 2/5   C 0/10 1/5
  planted-v1  test  B 2/6  1/3   C 1/6  0/3
  combined          B 3/16 3/8   C 1/16 1/8   (parts: 10 + 6 labeled, 5 + 3 should-propose)
  replay-v2   test  B 9/90 9/9   (never added in)
"""
from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from app.relations.stats import clopper_pearson_upper
from tests.test_relations_m3_ladder import FakeLaunch, _load, _make_inputs

report = _load("m3_report")
ladder_cli = _load("m3_ladder")

SECRETS = ("SECRET/PATH/marker.md", "SECRET_TITLE", "SECRET_BODY", "SECRET_DIR", "made-up", "编造")
SYSTEMS = ("A1", "B", "Bplus", "C0", "C")


def _block(dataset: str, harmful: tuple[int, int], miss: tuple[int, int]) -> dict:
    k, n = harmful
    block: dict = {
        "labeled_new_section_count": n,
        "harmful": {"k": k, "n": n, "upper95": clopper_pearson_upper(k, n) if n else None},
        "miss": {"k": miss[0], "n": miss[1]},
        "unlabeled_l3_proposals": 0,
        "failed_judgment_count": 0,
        "missing_judgment_count": 0,
        "note_path": "SECRET/PATH/marker.md",  # not a summary key: must be dropped
    }
    if dataset == "revision-v1":
        block["by_file"] = {"labeled_file_count": 3, "should_propose_file_count": 2,
                            "harmful": {"k": min(k, 3), "n": 3, "upper95": 0.9}, "miss": {"k": min(miss[0], 2), "n": 2}}
    if dataset == "replay-v2":
        block.update(harmful_by_pair={"k": k, "n": n * 3, "upper95": 0.1}, merge_miss={"k": 1, "n": 2},
                     supersede_miss={"k": 0, "n": 0}, link_miss={"k": 3, "n": 40})
    return block


def make_ladder(dataset: str, split: str, numbers: dict[str, tuple[tuple[int, int], tuple[int, int]]] | None = None,
                *, official: bool = False) -> dict:
    keys = ["all", "dev", "test"] if split == "all" else [split]
    numbers = numbers or {system: ((1, 10), (1, 5)) for system in SYSTEMS}
    systems = list(numbers)
    runs, results = {}, {}
    for system in systems:
        harmful, miss = numbers[system]
        runs[system] = {
            "run_id": f"{system}-20261210-010000-abcdef0", "source": "ran", "git_commit": "a" * 40,
            "official": official, "started_at": "2026-12-10T01:00:00+00:00", "model": "m1", "prompt_version": "v",
            "judgments_sha256": "b" * 64, "run_dir": "SECRET_DIR/runs",
            "check": {"judgment_count": 30, "failed_judgments": 0, "missing_judgments": 0, "extra_judgments": 0,
                      "failed_or_missing_share": 0.0, "chat_failed": 1, "chat_total": 10},
        }
        results[system] = {
            "scoring_run_id": f"score-{system}", "scoring_git_commit": "a" * 40, "scoring_official": official,
            "by_split": {key: _block(dataset, harmful, miss) for key in keys},
            "by_category": None if dataset == "replay-v2" else {"cat.one": _block(dataset, harmful, miss)},
            "judged_new_section_count": 10, "token_mean_per_section": 100.0, "cost_mean_per_section": 0.01,
            "price_version": "p", "failed_calls": {"chat_failed": 1, "chat_total": 10, "embedding_failed": 0,
                                                   "embedding_total": 0},
        }
    table = {"both_wrong": 0, "only_a_wrong": 1, "only_b_wrong": 0, "both_right": 9}
    paired = {"n": 10, "a": {"k": 1, "n": 10, "rate": 0.1}, "b": {"k": 0, "n": 10, "rate": 0.0}, "table": table,
              "mcnemar_p": 1.0, "rate_diff_a_minus_b": 0.1, "bootstrap_ci_a_minus_b": [0.0, 0.3]}
    comparisons = {
        f"{a}-vs-{b}": {
            "a": a, "b": b, "run_a": f"{a}-run", "run_b": f"{b}-run", "compare_run_id": "compare-1",
            "compare_git_commit": "a" * 40, "compare_official": official, "new_section_count": 10,
            "labeled_new_section_count": 10, "should_propose_new_section_count": 5,
            "coverage": {"n_pairs": 30, "missing_a": 0, "missing_b": 0, "failed_a": 0, "failed_b": 0},
            "harmful": paired, "miss": paired, "unlabeled_l3_proposals": {"a": 0, "b": 0},
            "bootstrap": {"seed": 1, "iters": 10, "confidence": 0.95},
        }
        for a, b in (("B", "Bplus"), ("Bplus", "C"), ("C0", "C"), ("B", "C"))
        if a in systems and b in systems
    }
    link = None
    if dataset == "replay-v2" and "Bplus" in systems:
        link = {"judgments_run_id": "Bplus-run", "code_version": "abc1234", "worktree_dirty": False,
                "min_confidence": 0.6, "inputs_sha256_prefix": {"pairs": "c" * 12}, "stage": "p4",
                "by_split": {key: {"L_spec": {"suggestions": 7, "new_sections": 10, "per_new_section": 0.7},
                                   "Lp_spec": {"k": 4, "n": 7, "rate": 0.5714}} for key in keys}}
    return {
        "kind": "m3-ladder-summary", "ladder_run_id": f"m3-ladder-{dataset}-{split}", "dataset_version": dataset,
        "split": split, "split_keys": keys, "trial": not official, "official": official, "git_commit": "a" * 40,
        "git_dirty": not official, "started_at": "2026-12-10T01:00:00+00:00",
        "argv": ["m3_ladder.py", "--pairs", "SECRET/PATH/marker.md", "--out", "SECRET_DIR"],
        "inputs": {"pairs_source_sha256": "d" * 64, "pairs_sha256": "e" * 64, "labels_sha256": "f" * 64,
                   "guide_sha256": None, "n_pairs_source": 60, "n_pairs": 30, "new_section_count": 10,
                   "pairs_path": "SECRET/PATH/marker.md"},
        "systems": systems, "runs": runs,
        "same_day": {"start_days_utc": {"B": "2026-12-10", "C": "2026-12-10", "Bplus": "SECRET_TITLE"},
                     "same_utc_day": True},
        "results": results,
        "verify": {s: {"escalated_pairs": {"k": 3, "n": 30}, "escalated_new_sections": {"k": 2, "n": 10},
                       "changed": 1, "incomplete": 0, "counts": {"total_pairs": 30}, "reason": "SECRET_BODY"}
                   for s in ("C0", "C") if s in systems},
        "comparisons": comparisons,
        "link_rules": link,
    }


GUIDE_SCORE_TEXT = """找回: 3/4
判反: 1 条
多出: 2 条
  埋的 duplicate（新 SECRET_DIR / 旧 SECRET_DIR）keep_both：找回 R1
  多出 R5：new_version（新 SECRET_DIR / 旧 SECRET_TITLE）replace
"""


class ReportCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def write(self, ladder: dict, name: str | None = None) -> Path:
        path = self.root / (name or f"{ladder['dataset_version']}-{ladder['split']}.json")
        path.write_text(json.dumps(ladder, ensure_ascii=False), encoding="utf-8")
        return path

    def cli(self, *argv: str) -> tuple[int, str, str]:
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = report.main(list(argv))
        return code, stdout.getvalue(), stderr.getvalue()

    def full_set(self, *, official: bool = False) -> list[Path]:
        rev = {"B": ((1, 10), (2, 5)), "C": ((0, 10), (1, 5))}
        planted = {"B": ((2, 6), (1, 3)), "C": ((1, 6), (0, 3))}
        return [
            self.write(make_ladder("replay-v2", "dev", official=official)),
            self.write(make_ladder("replay-v2", "test", {"B": ((9, 90), (9, 9))}, official=official)),
            self.write(make_ladder("revision-v1", "test", rev, official=official)),
            self.write(make_ladder("revision-v1", "dev", official=official)),
            self.write(make_ladder("planted-v1", "dev", official=official)),
            self.write(make_ladder("planted-v1", "test", planted, official=official)),
        ]


class SummaryTests(ReportCase):
    def setUp(self) -> None:
        super().setUp()
        ladders = [report.load_ladder(path) for path in self.full_set()]
        guide = {"name": "盲测库", "sha256": "0" * 64, **report.parse_guide_score(GUIDE_SCORE_TEXT)}
        self.summary = report.build_m3_summary(ladders, [guide])
        self.markdown = report.render_m3_report_markdown(self.summary)

    def test_three_tables_with_dev_and_test_apart(self) -> None:
        tables = self.summary["tables"]
        self.assertEqual(list(tables), ["replay-v2", "revision-v1", "planted-v1"])
        for dataset in tables:
            self.assertEqual([block["split"] for block in tables[dataset]], ["dev", "test"], dataset)
            self.assertEqual([block["seen_during_development"] for block in tables[dataset]], [True, False])
        order = [self.markdown.index(title) for title in ("一、真实样本", "二、修订回放", "三、小库", "## 合计", "## 规范找回几条")]
        self.assertEqual(order, sorted(order))
        self.assertEqual(self.markdown.count("### 开发段（开发时看过）"), 3)
        self.assertEqual(self.markdown.count("### 测试段"), 3)

    def test_each_table_has_its_own_columns(self) -> None:
        real, revision, planted = (self.markdown.split(title)[1] for title in ("一、真实样本", "二、修订回放", "三、小库"))
        real, revision = real.split("二、修订回放")[0], revision.split("三、小库")[0]
        planted = planted.split("## 合计")[0]
        self.assertIn("合并漏判（按对）", real)
        self.assertIn("【L_spec】", real)
        self.assertNotIn("按文件误改", real)
        self.assertIn("| 按文件误改 | 按文件漏判 |", revision)
        self.assertNotIn("合并漏判", revision)
        self.assertNotIn("按文件误改", planted)
        self.assertIn("按类别", planted)
        # replay-v2 test has B only: no pair of the four can be compared there.
        self.assertEqual(self.markdown.count("配对比较（按新章节配对"), 5)
        self.assertEqual(self.markdown.count("配对比较：这一批没有可比的两组方案。"), 1)

    def test_combined_is_revision_test_plus_blind_vault(self) -> None:
        combined = self.summary["combined_test"]
        self.assertTrue(combined["complete"])
        self.assertEqual(combined["parts"]["revision-v1"]["labeled_new_section_count"], 10)
        self.assertEqual(combined["parts"]["planted-v1"]["labeled_new_section_count"], 6)
        self.assertEqual(combined["parts"]["revision-v1"]["should_propose_new_section_count"], 5)
        self.assertEqual(combined["parts"]["planted-v1"]["should_propose_new_section_count"], 3)
        self.assertEqual(list(combined["systems"]), ["B", "C"])
        b = combined["systems"]["B"]
        self.assertEqual(b["harmful"], {"k": 3, "n": 16, "upper95": clopper_pearson_upper(3, 16)})
        self.assertEqual(b["miss"], {"k": 3, "n": 8})
        self.assertEqual(combined["systems"]["C"]["harmful"]["k"], 1)
        self.assertEqual(b["parts"]["planted-v1"]["harmful"], {"k": 2, "n": 6})
        self.assertIn("构成：revision-v1 有标注的新章节 10 个、该提的 5 个；planted-v1 有标注的新章节 6 个、该提的 3 个", self.markdown)

    def test_combined_needs_both_parts(self) -> None:
        only_revision = [report.load_ladder(self.write(make_ladder("revision-v1", "test"), "r.json"))]
        combined = report.build_m3_summary(only_revision)["combined_test"]
        self.assertEqual((combined["complete"], combined["missing"]), (False, ["planted-v1 test"]))
        self.assertEqual(combined["systems"], {})

    def test_real_sample_splits_are_added_up(self) -> None:
        total = self.summary["real_both_splits"]
        self.assertTrue(total["complete"])
        self.assertEqual(total["parts"]["dev"]["labeled_new_section_count"], 10)
        self.assertEqual(total["parts"]["test"]["should_propose_new_section_count"], 9)
        self.assertEqual([part["seen_during_development"] for part in total["parts"].values()], [True, False])
        # replay-v2 test has B only: B is the one system present in both splits.
        self.assertEqual(list(total["systems"]), ["B"])
        b = total["systems"]["B"]
        self.assertEqual(b["harmful"], {"k": 10, "n": 100, "upper95": clopper_pearson_upper(10, 100)})
        self.assertEqual(b["miss"], {"k": 10, "n": 14})
        self.assertEqual(b["harmful_by_pair"], {"k": 10, "n": 300})
        self.assertEqual(b["merge_miss"], {"k": 2, "n": 4})
        self.assertEqual(b["link_miss"], {"k": 6, "n": 80})
        self.assertEqual(
            (b["judged_new_section_count"], b["token_mean_per_section"], b["cost_mean_per_section"]), (20, 100.0, 0.01)
        )
        self.assertEqual(b["parts"]["test"]["harmful"], {"k": 9, "n": 90})
        self.assertEqual(total["verify"], {})  # the test split fixture has no C0 / C
        real = self.markdown.split("一、真实样本")[1].split("二、修订回放")[0]
        self.assertIn("### 两段合计", real)
        self.assertIn("构成：开发段有标注的新章节 10 个、该提的 5 个；测试段有标注的新章节 90 个、该提的 9 个", real)
        self.assertIn("| B | 10/100（10.0%） |", real)
        self.assertEqual(self.markdown.count("两段合计"), 1)

    def test_real_sample_total_weights_cost_and_adds_up_the_verified_pairs(self) -> None:
        dev, test = make_ladder("replay-v2", "dev"), make_ladder("replay-v2", "test")
        for system in SYSTEMS:
            test["results"][system].update(
                judged_new_section_count=30, token_mean_per_section=200.0, cost_mean_per_section=0.03
            )
        ladders = [report.load_ladder(self.write(dev, "d.json")), report.load_ladder(self.write(test, "t.json"))]
        summary = report.build_m3_summary(ladders)
        total = summary["real_both_splits"]
        self.assertEqual(list(total["systems"]), list(SYSTEMS))
        c = total["systems"]["C"]
        self.assertEqual(
            (c["judged_new_section_count"], c["token_mean_per_section"], c["cost_mean_per_section"]), (40, 175.0, 0.025)
        )
        self.assertEqual(total["verify"]["C"], {
            "escalated_pairs": {"k": 6, "n": 60}, "escalated_new_sections": {"k": 4, "n": 20}, "changed": 2,
            "incomplete": 0,
        })
        self.assertIn("- C：送去的对 6/60（10.0%），新章节 4/20（20.0%）；改判 2，没交结果 0",
                      report.render_m3_report_markdown(summary).split("### 两段合计")[1])

    def test_real_sample_total_needs_both_splits(self) -> None:
        only_dev = [report.load_ladder(self.write(make_ladder("replay-v2", "dev"), "d.json"))]
        summary = report.build_m3_summary(only_dev)
        total = summary["real_both_splits"]
        self.assertEqual((total["complete"], total["missing"], total["systems"]), (False, ["replay-v2 test"], {}))
        self.assertIn("缺 replay-v2 test 的汇总，不出合计。", report.render_m3_report_markdown(summary))
        no_real = [report.load_ladder(self.write(make_ladder("planted-v1", "dev"), "p.json"))]
        self.assertIsNone(report.build_m3_summary(no_real)["real_both_splits"])
        everything = [report.load_ladder(self.write(make_ladder("replay-v2", "all"), "a.json"))]
        summary = report.build_m3_summary(everything)
        self.assertIsNone(summary["real_both_splits"])
        self.assertNotIn("两段合计", report.render_m3_report_markdown(summary))

    def test_guide_scores_keep_only_counts(self) -> None:
        self.assertEqual(self.summary["guide_scores"][0]["recovered"], {"k": 3, "n": 4})
        self.assertEqual((self.summary["guide_scores"][0]["reversed_rules"], self.summary["guide_scores"][0]["extra_rules"]), (1, 2))
        self.assertIn("- 盲测库：找回 3/4（75.0%），判反 1 条，多出 2 条", self.markdown)
        with self.assertRaises(ValueError):
            report.parse_guide_score("找回: 3/4\n")

    def test_no_paths_titles_or_text_in_the_summary_or_report(self) -> None:
        text = json.dumps(self.summary, ensure_ascii=False)
        for secret in SECRETS:
            self.assertNotIn(secret, text)
            self.assertNotIn(secret, self.markdown)
        self.assertNotIn("argv", text)
        self.assertNotIn("pairs_path", text)

    def test_text_inside_a_number_block_is_refused(self) -> None:
        ladder = make_ladder("planted-v1", "dev")
        ladder["results"]["B"]["by_split"]["dev"]["miss"]["k"] = "SECRET_TITLE"
        with self.assertRaises(ValueError):
            report.build_m3_summary([report.load_ladder(self.write(ladder, "bad.json"))])

    def test_the_same_split_twice_or_all_with_a_split_is_refused(self) -> None:
        dev = report.load_ladder(self.write(make_ladder("planted-v1", "dev"), "a.json"))
        everything = report.load_ladder(self.write(make_ladder("planted-v1", "all"), "b.json"))
        with self.assertRaises(ValueError):
            report.build_m3_summary([dev, dev])
        with self.assertRaises(ValueError):
            report.build_m3_summary([dev, everything])

    def test_official_only_when_every_ladder_is(self) -> None:
        self.assertFalse(self.summary["official"])
        self.assertTrue(self.markdown.startswith("非正式"))
        official = [report.load_ladder(path) for path in self.full_set(official=True)]
        summary = report.build_m3_summary(official)
        self.assertTrue(summary["official"])
        self.assertFalse(report.render_m3_report_markdown(summary).startswith("非正式"))


class CliTests(ReportCase):
    def test_writes_report_and_summary(self) -> None:
        guide = self.root / "guide-score.txt"
        guide.write_text(GUIDE_SCORE_TEXT, encoding="utf-8")
        argv = [token for path in self.full_set() for token in ("--ladder", str(path))]
        out, summary_path = self.root / "out", self.root / "elsewhere" / "summary.json"
        code, stdout, stderr = self.cli(*argv, "--guide-score", f"盲测库={guide}", "--out", str(out),
                                        "--summary-out", str(summary_path))
        self.assertEqual(code, 0, stderr)
        self.assertTrue((out / "report.md").exists())
        summary = json.loads(summary_path.read_text(encoding="utf-8"))
        self.assertEqual(summary["kind"], "m3-summary")
        self.assertEqual(summary["guide_scores"][0]["name"], "盲测库")
        self.assertIn("official=False", stdout)
        code, _stdout, stderr = self.cli(*argv, "--out", str(out), "--summary-out", str(summary_path))
        self.assertEqual(code, 1)
        self.assertIn("拒绝覆盖", stderr)

    def test_publish_is_refused_unless_every_ladder_is_official(self) -> None:
        target = self.root / "published" / "m3-summary.json"
        mixed = self.full_set(official=True)[:-1] + [self.write(make_ladder("planted-v1", "test"), "unofficial.json")]
        with mock.patch.object(report, "PUBLISH_PATH", target):
            code, _stdout, stderr = self.cli(*[t for p in mixed for t in ("--ladder", str(p))], "--out",
                                             str(self.root / "out"), "--publish")
            self.assertEqual(code, 1)
            self.assertIn("--publish 只发布正式的汇总", stderr)
            self.assertFalse(target.exists())
            self.assertFalse((self.root / "out").exists())

            official = self.full_set(official=True)
            code, _stdout, stderr = self.cli(*[t for p in official for t in ("--ladder", str(p))], "--out",
                                             str(self.root / "out2"), "--publish")
            self.assertEqual(code, 0, stderr)
            self.assertEqual(target.read_bytes(), (self.root / "out2" / "m3-summary.json").read_bytes())

    def test_not_a_ladder_summary_is_refused(self) -> None:
        path = self.root / "x.json"
        path.write_text(json.dumps({"kind": "m1-baseline-summary"}), encoding="utf-8")
        code, _stdout, stderr = self.cli("--ladder", str(path), "--out", str(self.root / "out"))
        self.assertEqual(code, 1)
        self.assertIn("不是 m3_ladder.py 的汇总", stderr)


# sha256 of report.md and m3-summary.json the pre-E3a m3_report.py (ca21607) wrote for
# full_set() plus the guide score "盲测库" (CLI, default names).
PRE_E3A_REPORT_SHA256 = "6279b8e4476e9e18d96fd4d9cc9d8d6e645e5a3715b040510bad14ba613b66ca"
PRE_E3A_SUMMARY_SHA256 = "7d2abc7d72d5d98300eacf4f88867e9ba3d868ce3d343b35312100ef41befcf3"
VARIANT_MARK = "（初判不带推理；请求格式 v3：召回原因只写哪几路）"


def _sha(path: Path) -> str:
    import hashlib

    return hashlib.sha256(path.read_bytes()).hexdigest()


class VariantAndSummaryNameTests(ReportCase):
    """E3a: each ladder's thinking setting and request format; --summary-name."""

    def run_cli(self, paths: list[Path], out: Path, *extra: str) -> tuple[int, str, str]:
        guide = self.root / "guide-score.txt"
        guide.write_text(GUIDE_SCORE_TEXT, encoding="utf-8")
        argv = [token for path in paths for token in ("--ladder", str(path))]
        return self.cli(*argv, "--guide-score", f"盲测库={guide}", "--out", str(out), *extra)

    def test_default_ladders_give_the_pre_e3a_bytes(self) -> None:
        """【测】默认那一套不加任何字样：报表和摘要逐字节不变；显式写上默认值的汇总也不加字样。"""
        code, _stdout, stderr = self.run_cli(self.full_set(), self.root / "out")
        self.assertEqual(code, 0, stderr)
        self.assertEqual(_sha(self.root / "out" / "report.md"), PRE_E3A_REPORT_SHA256)
        self.assertEqual(_sha(self.root / "out" / "m3-summary.json"), PRE_E3A_SUMMARY_SHA256)
        explicit = []
        for path in self.full_set():
            ladder = json.loads(path.read_text(encoding="utf-8"))
            ladder.update(first_pass_thinking="default", request_format="v2")
            explicit.append(self.write(ladder, f"explicit-{path.name}"))
        code, _stdout, stderr = self.run_cli(explicit, self.root / "explicit")
        self.assertEqual(code, 0, stderr)
        self.assertEqual(_sha(self.root / "explicit" / "report.md"), PRE_E3A_REPORT_SHA256)
        old = json.loads((self.root / "out" / "m3-summary.json").read_text(encoding="utf-8"))
        new = json.loads((self.root / "explicit" / "m3-summary.json").read_text(encoding="utf-8"))
        for summary in (old, new):  # the ladder files themselves differ, so their hashes do
            for header in summary["ladders"]:
                header.pop("ladder_summary_sha256")
        self.assertEqual(new, old)

    def _e3_set(self, **variant: str) -> list[Path]:
        paths = []
        for path in self.full_set():
            ladder = json.loads(path.read_text(encoding="utf-8"))
            ladder.update(variant)
            paths.append(self.write(ladder, f"e3-{path.name}"))
        return paths

    def test_non_default_ladders_are_marked_and_their_settings_kept(self) -> None:
        code, _stdout, stderr = self.run_cli(self._e3_set(first_pass_thinking="off", request_format="v3"),
                                             self.root / "out")
        self.assertEqual(code, 0, stderr)
        markdown = (self.root / "out" / "report.md").read_text(encoding="utf-8")
        self.assertIn(f"| `m3-ladder-replay-v2-dev`{VARIANT_MARK} | replay-v2 | dev ", markdown)
        self.assertIn(f"汇总 `m3-ladder-replay-v2-dev`{VARIANT_MARK}\n", markdown)
        self.assertEqual(markdown.count("初判不带推理"), 12)  # six ladders: header row and own block each
        summary = json.loads((self.root / "out" / "m3-summary.json").read_text(encoding="utf-8"))
        self.assertEqual({(h["first_pass_thinking"], h["request_format"]) for h in summary["ladders"]}, {("off", "v3")})
        self.assertEqual(len(summary["ladders"]), 6)
        dev_block = summary["tables"]["replay-v2"][0]
        self.assertEqual((dev_block["first_pass_thinking"], dev_block["request_format"]), ("off", "v3"))
        self.assertTrue(summary["real_both_splits"]["complete"])  # one configuration: the totals are made
        # Only what differs is named.
        changed = json.loads(self._e3_set(first_pass_thinking="off", request_format="v3")[0].read_text(encoding="utf-8"))
        only_format = dict(changed, first_pass_thinking="default")
        self.assertEqual(report._variant_label(report.ladder_variant(only_format)), "（请求格式 v3：召回原因只写哪几路）")
        self.assertEqual(report._variant_label(report.ladder_variant(dict(changed, request_format="v2"))), "（初判不带推理）")

    def test_ladders_of_different_configurations_are_refused_and_nothing_is_written(self) -> None:
        """一份报表只能装同一套配置：一份默认加一份非默认 → 退出码非 0、没有产物，错误信息点名两份汇总。"""
        default = self.write(make_ladder("replay-v2", "dev", official=True), "default-dev.json")
        e3 = make_ladder("replay-v2", "test", official=True)
        e3["first_pass_thinking"] = "off"
        e3_path = self.write(e3, "e3-test.json")
        target = self.root / "published" / "m3-summary.json"
        with mock.patch.object(report, "PUBLISH_PATH", target):
            code, stdout, stderr = self.run_cli([default, e3_path], self.root / "out", "--publish")
        self.assertNotEqual(code, 0)
        self.assertIn("一份报表只能装同一套配置", stderr)
        self.assertIn("m3-ladder-replay-v2-dev（first_pass_thinking=default，request_format=v2）", stderr)
        self.assertIn("m3-ladder-replay-v2-test（first_pass_thinking=off，request_format=v2）", stderr)
        self.assertNotIn("official=", stdout)
        self.assertFalse((self.root / "out").exists())
        self.assertFalse(target.exists())
        with self.assertRaises(ValueError):
            report.build_m3_summary([report.load_ladder(default), report.load_ladder(e3_path)])
        # A summary from before E3a (no keys) and one that writes the defaults out are the same configuration.
        explicit = make_ladder("replay-v2", "test", official=True)
        explicit.update(first_pass_thinking="default", request_format="v2")
        code, _stdout, stderr = self.run_cli([default, self.write(explicit, "explicit-test.json")], self.root / "ok")
        self.assertEqual(code, 0, stderr)

    def test_an_unknown_setting_is_refused(self) -> None:
        for key, value in (("first_pass_thinking", "SECRET_TITLE"), ("request_format", "v9")):
            ladder = make_ladder("planted-v1", "dev")
            ladder[key] = value
            with self.assertRaises(ValueError):
                report.load_ladder(self.write(ladder, f"bad-{key}.json"))

    def test_summary_name_names_the_file_in_out_and_when_published(self) -> None:
        target_dir = self.root / "published"
        m3_target = target_dir / "m3-summary.json"
        with mock.patch.object(report, "PUBLISH_PATH", m3_target):
            code, stdout, stderr = self.run_cli(self.full_set(official=True), self.root / "out", "--summary-name",
                                                "e3-summary.json", "--publish")
            self.assertEqual(code, 0, stderr)
            self.assertTrue((self.root / "out" / "e3-summary.json").exists())
            self.assertFalse((self.root / "out" / "m3-summary.json").exists())
            self.assertEqual((target_dir / "e3-summary.json").read_bytes(),
                             (self.root / "out" / "e3-summary.json").read_bytes())
            self.assertFalse(m3_target.exists())  # M3's published summary is not written over
            self.assertIn("e3-summary.json", stdout)
            for bad in ("", "../x.json", "sub/x.json", "x.txt", "..", "a\\b.json"):
                with self.subTest(name=bad):
                    out = self.root / f"bad-{len(bad)}"
                    code, _stdout, stderr = self.run_cli(self.full_set(official=True), out, "--summary-name", bad)
                    self.assertEqual(code, 1)
                    self.assertIn("--summary-name", stderr)
                    self.assertFalse(out.exists())


class FromRealLadderTests(unittest.TestCase):
    """A summary written by m3_ladder.py itself goes through the report."""

    def test_ladder_output_fits_the_report(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            case = type("Case", (), {})()
            _make_inputs(case, Path(tmp))
            argv = ["--pairs", str(case.pairs), "--labels", str(case.labels), "--guide", str(case.guide),
                    "--repo", str(case.repo), "--split", "dev", "--out", str(case.out), "--trial"]
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                self.assertEqual(ladder_cli.main(argv, launch=FakeLaunch(), is_dirty=lambda: True, sleep=lambda _s: None), 0)
            out = Path(tmp) / "report"
            code, _stdout, stderr = ReportCase.cli(self, "--ladder", str(case.out / "ladder_summary.json"),  # type: ignore[arg-type]
                                                   "--out", str(out))
            self.assertEqual(code, 0, stderr)
            summary = json.loads((out / "m3-summary.json").read_text(encoding="utf-8"))
            block = summary["tables"]["planted-v1"][0]
            self.assertEqual(block["results"]["A1"]["by_split"]["dev"]["harmful"]["k"], 1)
            self.assertEqual(list(block["comparisons"]), ["B-vs-Bplus", "Bplus-vs-C", "C0-vs-C", "B-vs-C"])
            text = json.dumps(summary, ensure_ascii=False) + (out / "report.md").read_text(encoding="utf-8")
            for secret in ("made-up", "编造", str(Path(tmp))):
                self.assertNotIn(secret, text)

    def test_a_ladder_run_with_the_e3a_options_is_marked_in_the_report(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            case = type("Case", (), {})()
            _make_inputs(case, Path(tmp))
            argv = ["--pairs", str(case.pairs), "--labels", str(case.labels), "--guide", str(case.guide),
                    "--repo", str(case.repo), "--split", "dev", "--out", str(case.out), "--trial",
                    "--first-pass-thinking", "off", "--request-format", "v3"]
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                self.assertEqual(ladder_cli.main(argv, launch=FakeLaunch(), is_dirty=lambda: True, sleep=lambda _s: None), 0)
            out = Path(tmp) / "report"
            code, _stdout, stderr = ReportCase.cli(self, "--ladder", str(case.out / "ladder_summary.json"),  # type: ignore[arg-type]
                                                   "--out", str(out), "--summary-name", "e3-summary.json")
            self.assertEqual(code, 0, stderr)
            self.assertIn(VARIANT_MARK, (out / "report.md").read_text(encoding="utf-8"))
            summary = json.loads((out / "e3-summary.json").read_text(encoding="utf-8"))
            self.assertEqual((summary["ladders"][0]["first_pass_thinking"], summary["ladders"][0]["request_format"]),
                             ("off", "v3"))
            self.assertEqual(summary["tables"]["planted-v1"][0]["results"]["B"]["prompt_version"], "b_v3")


if __name__ == "__main__":
    unittest.main()
