"""W11：冻结数据上的互链规则报表 `eval/relations/link_rules_report.py`。

脚本不是包里的模块，用 importlib 加载（同 `test_relations_m1_report.py`）。夹具全是这里编造的，只写进临时目录，
不读 `data/` 下的任何东西。标题和正文里放着探针，输出里不能出现；笔记路径也不能出现。

夹具（手算）：新笔记 N1（dev，正文链到“旧一”）、N2（dev，日期命名）、N3（test）；旧笔记 O1 旧一、O2 旧二
（正文链回 N1）、O3 旧三、D1（日期命名）、D2 普通。门槛 0.6。

    对   切分 新 章节 旧  判断              金标        规则
    p1   dev  N1 s1  O1  link 0.9          link        P1（N1 链到 O1）
    p2   dev  N1 s1  O2  link 0.8          none ※1     P1（O2 链回 N1）
    p3   dev  N1 s1  O3  link 0.5          link        P2
    p4   dev  N1 s2  O3  link 0.7 ※2       link        留下（p3 已被 P2 去掉，P4 不再看它）
    p5   dev  N1 s2  O1  merge 0.9         merge       不是互链
    p6   dev  N2 s1  D1  link 0.9          none        P3
    p7   dev  N2 s1  D2  link 0.65         link        P4（同组 p8 把握更高）
    p8   dev  N2 s1  D2  link 0.75         没标 ※3     留下
    p9   dev  N2 s1  O3  none 0.9          link        不是互链
    p10  test N3 s1  O1  link 没有把握     link        P2
    p11  test N3 s1  O2  link 0.6          supersede   留下（等于门槛）
    p12  test N3 s1  O3  link 0.9 但失败   link        失败按不动
    p13  test N3 s1  D1  （没有判断）      none        不是互链

    ※1 先标 link、后来改标 none，取最新的。※2 先有一行 none，后一行 link，取最后一行。
    ※3 只有第二标注人的 link，金标算没标。

新章节：dev 3（N1s1 N1s2 N2s1），test 1，all 4。金标是互链且 P1 没命中的组合：dev {N1-O3, N2-D2, N2-O3}，
test {N3-O1, N3-O3}。
"""

from __future__ import annotations

import contextlib
from datetime import datetime, timedelta, timezone
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest

from app.config import ROOT_DIR
from app.relations.contracts import (
    CandidatePair,
    LabelRecord,
    Materials,
    NoteVersion,
    PairJudgment,
    RecallInfo,
    SectionRef,
)


def _load_module():
    name = "w11_link_rules_report_under_test"
    spec = importlib.util.spec_from_file_location(name, ROOT_DIR / "eval" / "relations" / "link_rules_report.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module  # dataclass 要在 sys.modules 里找得到它的模块
    spec.loader.exec_module(module)
    return module


lr = _load_module()

T0 = datetime(2026, 12, 1, 8, 0, tzinfo=timezone.utc)
CONTENT_PROBE = "mango-7781"
TITLE_PROBE = "kiwi-4410"
RUN_DIR = "B-20990101-000000-fixture"

NOTES = {
    "N1": ("收件箱/甲新.md", f"正文 {CONTENT_PROBE}，参见 [[旧一]]。"),
    "N2": ("日记/2026-11-26.md", f"今天的流水账 {CONTENT_PROBE}。"),
    "N3": ("收件箱/丙新.md", f"另一篇 {CONTENT_PROBE}。"),
    "O1": ("旧/旧一.md", f"旧一的正文 {CONTENT_PROBE}。"),
    "O2": ("旧/旧二.md", f"旧二，回链 [甲新](../收件箱/甲新.md) {CONTENT_PROBE}。"),
    "O3": ("旧/旧三.md", f"旧三 {CONTENT_PROBE}。"),
    "D1": ("日记/2026-11-20.md", f"上周的流水账 {CONTENT_PROBE}。"),
    "D2": ("读书/普通.md", f"普通笔记 {CONTENT_PROBE}。"),
}
NOTE_PATHS = tuple(path for path, _content in NOTES.values())

# (pair_id, split, new, section, old, judgment, gold)
#   judgment: None = 没有判断；(relation, confidence) 或 (relation, confidence, "failed")
#   gold: None = 没有 primary 标注
PLAN = [
    ("p1", "dev", "N1", "s1", "O1", ("link", 0.9), "link"),
    ("p2", "dev", "N1", "s1", "O2", ("link", 0.8), "none"),
    ("p3", "dev", "N1", "s1", "O3", ("link", 0.5), "link"),
    ("p4", "dev", "N1", "s2", "O3", ("link", 0.7), "link"),
    ("p5", "dev", "N1", "s2", "O1", ("merge", 0.9), "merge"),
    ("p6", "dev", "N2", "s1", "D1", ("link", 0.9), "none"),
    ("p7", "dev", "N2", "s1", "D2", ("link", 0.65), "link"),
    ("p8", "dev", "N2", "s1", "D2", ("link", 0.75), None),
    ("p9", "dev", "N2", "s1", "O3", ("none", 0.9), "link"),
    ("p10", "test", "N3", "s1", "O1", ("link", None), "link"),
    ("p11", "test", "N3", "s1", "O2", ("link", 0.6), "supersede"),
    ("p12", "test", "N3", "s1", "O3", ("link", 0.9, "failed"), "link"),
    ("p13", "test", "N3", "s1", "D1", None, "none"),
]


def note(key: str) -> NoteVersion:
    path, content = NOTES[key]
    return NoteVersion(
        note_key=f"key-{key}", path=path, title=f"{key} {TITLE_PROBE}", commit="c" * 40, first_add_time=T0,
        folder=path.rsplit("/", 1)[0], content=content, char_count=len(content),
    )


def section(section_id: str) -> SectionRef:
    text = f"## 节 {TITLE_PROBE}\n{CONTENT_PROBE}"
    return SectionRef(section_id=section_id, heading_path=f"节 {TITLE_PROBE}", start_line=1, end_line=2, text=text,
                      char_count=len(text))


def build_pairs(plan=PLAN) -> list[CandidatePair]:  # noqa: ANN001
    pairs = []
    for pair_id, split, new, sec, old, _judgment, _gold in plan:
        pairs.append(
            CandidatePair(
                pair_id=pair_id, dataset_version="replay-v2", split=split, snapshot_commit="c" * 40,
                new_note=note(new), candidate=note(old),
                new_section=section(f"{new}-{sec}"), candidate_section=section(f"{old}-x-{pair_id}"),
                recall=RecallInfo(fused_rank=1, fused_score=0.1),
                materials=Materials(new_note_text=CONTENT_PROBE, new_note_truncated=False,
                                    candidate_summary=CONTENT_PROBE),
            )
        )
    return pairs


def label(pair_id: str, relation: str, *, annotator: str = "primary", minutes: int = 0) -> LabelRecord:
    return LabelRecord(pair_id=pair_id, annotator=annotator, label=relation, sure=True, guideline_version="g1",
                       tool_version="t1", labeled_at=T0 + timedelta(minutes=minutes))


def build_labels(plan=PLAN) -> list[LabelRecord]:  # noqa: ANN001
    labels = [label(pair_id, gold, minutes=10) for pair_id, *_rest, gold in plan if gold is not None]
    ids = {pair_id for pair_id, *_rest in plan}
    if "p2" in ids:
        labels.insert(0, label("p2", "link", minutes=0))  # 后来改标成 none
        labels.append(label("p2", "merge", annotator="second", minutes=20))  # 第二标注人不算
    if "p8" in ids:
        labels.append(label("p8", "link", annotator="second"))
    return labels


def judgment(pair_id: str, note_key: str, relation: str, confidence: float | None, status: str = "ok") -> PairJudgment:
    return PairJudgment(run_id=RUN_DIR, system="B", pair_id=pair_id, new_note_key=note_key, relation=relation,
                        confidence=confidence, status=status, reason=f"理由 {CONTENT_PROBE}")


def build_judgments(plan=PLAN) -> list[PairJudgment]:  # noqa: ANN001
    rows = []
    for pair_id, _split, new, _sec, _old, spec, _gold in plan:
        if spec is None:
            continue
        if pair_id == "p4":
            rows.append(judgment(pair_id, f"key-{new}", "none", 0.9))  # 被后一行覆盖
        status = spec[2] if len(spec) > 2 else "ok"
        rows.append(judgment(pair_id, f"key-{new}", spec[0], spec[1], status))
    return rows


def write_jsonl(path: Path, records) -> Path:  # noqa: ANN001
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(record.model_dump_json() + "\n" for record in records), encoding="utf-8")
    return path


def ratio(k: int, n: int) -> dict:
    return {"k": k, "n": n, "rate": round(k / n, 4) if n else None}


def gold(link=0, none=0, merge=0, supersede=0, unlabeled=0) -> dict:  # noqa: ANN001
    return {"link": link, "none": none, "merge": merge, "supersede": supersede, "unlabeled": unlabeled}


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def write_inputs(self, plan=PLAN) -> tuple[Path, Path, Path]:  # noqa: ANN001
        return (
            write_jsonl(self.root / "pairs.jsonl", build_pairs(plan)),
            write_jsonl(self.root / "labels.primary.jsonl", build_labels(plan)),
            write_jsonl(self.root / "runs" / RUN_DIR / "judgments.jsonl", build_judgments(plan)),
        )

    def run_cli(self, *argv: str) -> tuple[int, str, str]:
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = lr.main(list(argv), code_version=lambda: "abc1234", worktree_dirty=lambda: False)
        return code, stdout.getvalue(), stderr.getvalue()

    def cli_args(self, paths: tuple[Path, Path, Path], *extra: str) -> list[str]:
        pairs, labels, judgments = paths
        return ["--pairs", str(pairs), "--labels", str(labels), "--judgments", str(judgments), *extra]


class EvaluateTests(_Base):
    def figures(self, plan=PLAN, **kwargs):  # noqa: ANN001
        return lr.evaluate(build_pairs(plan), build_labels(plan), build_judgments(plan), **kwargs)

    def stage(self, figures: dict, name: str, split: str) -> dict:
        return next(stage for stage in figures["stages"] if stage["name"] == name)["splits"][split]

    def test_samples_and_denominators(self) -> None:
        figures = self.figures()
        self.assertEqual(figures["samples"], {
            "all": {"pairs": 13, "new_sections": 4},
            "dev": {"pairs": 9, "new_sections": 3},
            "test": {"pairs": 4, "new_sections": 1},
        })
        self.assertEqual(figures["min_confidence"], 0.6)
        self.assertEqual([stage["name"] for stage in figures["stages"]], ["original", "p1", "p2", "p3", "p4"])

    def test_every_stage_count_and_gold_composition(self) -> None:
        figures = self.figures()
        expected = {
            # 阶段: {切分: (互链建议数, 金标构成, 金标互链占比, 组合还留着, 每个新章节)}
            "original": {
                "dev": (7, gold(link=4, none=2, unlabeled=1), ratio(4, 7), ratio(2, 3), round(7 / 3, 4)),
                "test": (2, gold(link=1, supersede=1), ratio(1, 2), ratio(1, 2), 2.0),
                "all": (9, gold(link=5, none=2, supersede=1, unlabeled=1), ratio(5, 9), ratio(3, 5), 2.25),
            },
            "p1": {
                "dev": (5, gold(link=3, none=1, unlabeled=1), ratio(3, 5), ratio(2, 3), round(5 / 3, 4)),
                "test": (2, gold(link=1, supersede=1), ratio(1, 2), ratio(1, 2), 2.0),
                "all": (7, gold(link=4, none=1, supersede=1, unlabeled=1), ratio(4, 7), ratio(3, 5), 1.75),
            },
            "p2": {
                "dev": (4, gold(link=2, none=1, unlabeled=1), ratio(2, 4), ratio(2, 3), round(4 / 3, 4)),
                "test": (1, gold(supersede=1), ratio(0, 1), ratio(0, 2), 1.0),
                "all": (5, gold(link=2, none=1, supersede=1, unlabeled=1), ratio(2, 5), ratio(2, 5), 1.25),
            },
            "p3": {
                "dev": (3, gold(link=2, unlabeled=1), ratio(2, 3), ratio(2, 3), 1.0),
                "test": (1, gold(supersede=1), ratio(0, 1), ratio(0, 2), 1.0),
                "all": (4, gold(link=2, supersede=1, unlabeled=1), ratio(2, 4), ratio(2, 5), 1.0),
            },
            "p4": {
                "dev": (2, gold(link=1, unlabeled=1), ratio(1, 2), ratio(2, 3), round(2 / 3, 4)),
                "test": (1, gold(supersede=1), ratio(0, 1), ratio(0, 2), 1.0),
                "all": (3, gold(link=1, supersede=1, unlabeled=1), ratio(1, 3), ratio(2, 5), 0.75),
            },
        }
        for name, splits in expected.items():
            for split, (count, composition, share, combos, per_section) in splits.items():
                with self.subTest(stage=name, split=split):
                    got = self.stage(figures, name, split)
                    self.assertEqual(got["suggestions"], count)
                    self.assertEqual(got["gold"], composition)
                    self.assertEqual(got["gold_link_share"], share)
                    self.assertEqual(got["unlinked_gold_combos_kept"], combos)
                    self.assertEqual(got["per_new_section"], per_section)

    def test_rule_hits_alone_ignore_the_order(self) -> None:
        figures = self.figures()
        self.assertEqual(figures["rule_hits_alone"], {
            "all": {"already_linked": 2, "low_confidence": 2, "diary": 1, "same_old_note": 2},
            "dev": {"already_linked": 2, "low_confidence": 1, "diary": 1, "same_old_note": 2},
            "test": {"already_linked": 0, "low_confidence": 1, "diary": 0, "same_old_note": 0},
        })

    def test_threshold_zero_turns_p2_off(self) -> None:
        figures = self.figures(min_confidence=0)
        self.assertEqual(figures["rule_hits_alone"]["all"]["low_confidence"], 0)
        # p3 和 p10 不再被 P2 去掉；p3 和 p4 同一组，P4 留下把握高的 p4。
        self.assertEqual(self.stage(figures, "p2", "all")["suggestions"], 7)
        self.assertEqual(self.stage(figures, "p4", "all")["suggestions"], 4)

    def test_a_split_with_no_samples_does_not_divide_by_zero(self) -> None:
        dev_only = [row for row in PLAN if row[1] == "dev"]
        figures = self.figures(dev_only)
        self.assertEqual(figures["samples"]["test"], {"pairs": 0, "new_sections": 0})
        for stage in figures["stages"]:
            got = stage["splits"]["test"]
            self.assertEqual(got["suggestions"], 0)
            self.assertEqual(got["gold_link_share"], ratio(0, 0))
            self.assertEqual(got["unlinked_gold_combos_kept"], ratio(0, 0))
            self.assertIsNone(got["per_new_section"])
        self.assertEqual(self.stage(figures, "p4", "dev"), self.stage(self.figures(), "p4", "dev"))

    def test_no_pairs_at_all(self) -> None:
        figures = lr.evaluate([], [], [])
        report = {"code_version": None, "worktree_dirty": None, "run_id": "r",
                  "inputs_sha256": {"pairs": "0", "labels": "0", "judgments": "0"}, **figures}
        text = "\n".join(lr.render_report(report))
        self.assertIn("all：互链建议 0 对", text)
        self.assertIn("金标是互链 无", text)
        self.assertIn("每个新章节 无 条", text)

    def test_invalid_threshold_raises(self) -> None:
        for value in (-0.1, 1.5):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.figures(min_confidence=value)


class CliTests(_Base):
    def test_text_output(self) -> None:
        paths = self.write_inputs()
        code, out, err = self.run_cli(*self.cli_args(paths))
        self.assertEqual((code, err), (0, ""))
        lines = out.splitlines()
        sha = [hashlib.sha256(path.read_bytes()).hexdigest()[:12] for path in paths]
        self.assertEqual(lines[1], "代码版本：abc1234；工作区有没有未提交的改动：没有")
        self.assertEqual(lines[2], f"输入的 sha256（前 12 位）：pairs {sha[0]}；labels {sha[1]}；judgments {sha[2]}")
        self.assertEqual(lines[3], f"判断运行：{RUN_DIR}")
        self.assertEqual(lines[4], "门槛：0.6")
        self.assertEqual(lines[5], "样本：all 13 对、4 个新章节；dev 9 对、3 个新章节；test 4 对、1 个新章节")
        self.assertIn(
            "  dev：互链建议 7 对（金标 互链 4、不动 2、合并 0、取代 0、没标 1）；金标是互链 4/7（57.1%）；"
            "金标是互链且没有链接的组合还留着 2/3（66.7%）；每个新章节 2.33 条",
            lines,
        )
        self.assertIn("【再加 P4 同一篇旧笔记只留一条】", lines)
        self.assertIn("  test：P1 已有链接 0；P2 把握低于门槛 1；P3 流水账之间 0；P4 同一篇旧笔记多出来的 0", lines)
        self.assertEqual(lines[-1], lr.SAMPLING_NOTE)

    def test_json_output_has_the_same_numbers(self) -> None:
        paths = self.write_inputs()
        code, out, _err = self.run_cli(*self.cli_args(paths, "--json", "--min-confidence", "0.6"))
        self.assertEqual(code, 0)
        data = json.loads(out)
        self.assertEqual(data["run_id"], RUN_DIR)
        self.assertEqual(data["inputs_sha256"]["pairs"], hashlib.sha256(paths[0].read_bytes()).hexdigest()[:12])
        self.assertEqual((data["code_version"], data["worktree_dirty"]), ("abc1234", False))
        expected = lr.evaluate(build_pairs(), build_labels(), build_judgments())
        for key, value in expected.items():
            self.assertEqual(data[key], value, key)

    def test_output_has_no_note_paths_titles_or_text(self) -> None:
        paths = self.write_inputs()
        outputs = [self.run_cli(*self.cli_args(paths))[1], self.run_cli(*self.cli_args(paths, "--json"))[1]]
        for output in outputs:
            for probe in (CONTENT_PROBE, TITLE_PROBE, *NOTE_PATHS):
                self.assertNotIn(probe, output)

    def test_missing_input_or_bad_threshold_exits_2(self) -> None:
        pairs, labels, judgments = self.write_inputs()
        missing = self.root / "nope" / "judgments.jsonl"
        code, out, err = self.run_cli(*self.cli_args((pairs, labels, missing)))
        self.assertEqual((code, out), (2, ""))
        self.assertIn("--judgments 指定的文件不存在", err)
        self.assertNotIn(str(missing), err)
        code, out, err = self.run_cli(*self.cli_args((pairs, labels, judgments), "--min-confidence", "1.5"))
        self.assertEqual((code, out), (2, ""))
        self.assertIn("--min-confidence 要在 0 到 1 之间", err)


if __name__ == "__main__":
    unittest.main()
