"""Tests for M4b: eval/small_model/bundle.py and the parts of
eval/small_model/train_reranker.py that need no torch.

Every pair and label here is made up; nothing under ``data/private/`` is read.
Fixture: four new notes (N0..N3), three candidate pairs each (p00..p32); the
teacher judged every pair except p32, with relations cycling none / link /
merge / supersede; a predict set ``dev`` of two other pairs.
"""
from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
import gzip
import importlib.util
import io
import json
from pathlib import Path
import sys
import tarfile
import tempfile
import unittest
from unittest import mock

from app.relations.contracts import CandidatePair, Materials, NoteVersion, RecallInfo, SectionRef

_SMALL_MODEL_DIR = Path(__file__).resolve().parents[2] / "eval" / "small_model"
if str(_SMALL_MODEL_DIR) not in sys.path:
    sys.path.insert(0, str(_SMALL_MODEL_DIR))

import bundle  # noqa: E402
import train_reranker as trainer  # noqa: E402

SECRET = "编造的正文SECRET_BODY"
CODE_VERSION = {"git_commit": "f" * 40, "git_dirty": False, "git_diff_sha256": None}
RELATIONS = ("none", "link", "merge", "supersede")


def _note(key: str, title: str, folder: str = "示例/文件夹") -> NoteVersion:
    return NoteVersion(
        note_key=key, path=f"编造/{key}.md", title=title, commit="c" * 40,
        first_add_time=datetime(2026, 1, 1, tzinfo=timezone.utc), folder=folder,
        content=f"{SECRET} 全文 {key}", char_count=10,
    )


def _section(section_id: str, heading: str, text: str) -> SectionRef:
    return SectionRef(section_id=section_id, heading_path=heading, start_line=1, end_line=3, text=text,
                      char_count=len(text))


def make_pair(pair_id: str, new_key: str, *, cand_key: str = "c0") -> CandidatePair:
    return CandidatePair(
        pair_id=pair_id, dataset_version="teacher-early-v1", source="replay", split="dev",
        snapshot_commit="c" * 40,
        new_note=_note(new_key, f"新笔记{new_key}"), candidate=_note(cand_key, f"候选{cand_key}", folder=""),
        new_section=_section(f"{new_key}-s", "一级 > 二级", f"{SECRET} 新的小节 {pair_id}"),
        candidate_section=_section(f"{cand_key}-s", "旧的小节", f"候选的小节 {pair_id}"),
        recall=RecallInfo(fused_rank=1, fused_score=1.0),
        materials=Materials(new_note_text="编造", new_note_truncated=False, candidate_summary="编造"),
    )


def teacher_line(pair_id: str, relation: str, **override: object) -> dict:
    record = {
        "pair_id": pair_id, "relation": relation, "class3": bundle.RELATION_TO_CLASS3[relation],
        "first_pass_relation": relation, "first_pass_confidence": 0.9, "verified": relation != "none",
        "run_id": "C-编造",
    }
    record.update(override)
    return record


def write_lines(path: Path, rows: list) -> Path:
    with path.open("w", encoding="utf-8") as handle:
        for row in rows:
            handle.write((row.model_dump_json() if isinstance(row, CandidatePair) else json.dumps(row, ensure_ascii=False)))
            handle.write("\n")
    return path


class Fixture:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.pairs = [make_pair(f"p{n}{c}", f"N{n}", cand_key=f"c{c}") for n in range(4) for c in range(3)]
        self.teacher = [teacher_line(pair.pair_id, RELATIONS[i % 4]) for i, pair in enumerate(self.pairs)
                        if pair.pair_id != "p32"]
        self.dev = [make_pair("q1", "M1"), make_pair("q2", "M2")]
        self.write()

    def write(self) -> None:
        write_lines(self.root / "pairs.jsonl", self.pairs)
        write_lines(self.root / "teacher_labels.jsonl", self.teacher)
        write_lines(self.root / "dev.jsonl", self.dev)

    def argv(self, out: str = "bundle.tar.gz", *extra: str) -> list[str]:
        return ["--pairs", str(self.root / "pairs.jsonl"), "--teacher-labels", str(self.root / "teacher_labels.jsonl"),
                "--predict", f"dev={self.root / 'dev.jsonl'}", "--out", str(self.root / out), *extra]


def run_bundle(argv: list[str]) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with mock.patch.object(bundle, "code_version", return_value=CODE_VERSION), redirect_stdout(out), redirect_stderr(err):
        code = bundle.main(argv)
    return code, out.getvalue(), err.getvalue()


def members(path: Path) -> dict[str, bytes]:
    with tarfile.open(path, "r:gz") as tar:
        return {m.name: tar.extractfile(m).read() for m in tar.getmembers()}  # type: ignore[union-attr]


def rewrite_bundle(path: Path, change) -> None:  # noqa: ANN001
    """Rewrite a bundle in place with ``change(files)`` applied to its members."""
    files = members(path)
    change(files)
    path.unlink()
    bundle.write_bundle(path, files)


class BundleTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.fx = Fixture(self.root)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def build(self, out: str = "bundle.tar.gz") -> Path:
        code, stdout, stderr = run_bundle(self.fx.argv(out))
        self.assertEqual(code, 0, stderr)
        self.assertNotIn(SECRET, stdout + stderr)
        return self.root / out

    def assert_refused(self, needle: str, argv: list[str] | None = None) -> str:
        code, stdout, stderr = run_bundle(argv or self.fx.argv())
        self.assertEqual(code, 1)
        self.assertIn(needle, stderr)
        self.assertNotIn(SECRET, stdout + stderr)
        self.assertFalse((self.root / "bundle.tar.gz").exists())
        self.assertEqual([p.name for p in self.root.iterdir() if ".tmp" in p.name], [])
        return stderr

    def test_same_inputs_give_the_same_bytes(self) -> None:
        first, second = self.build("a.tar.gz"), self.build("b.tar.gz")
        self.assertEqual(first.read_bytes(), second.read_bytes())
        # gzip header carries no time and no file name
        with gzip.open(first) as handle:
            handle.read()
        self.assertEqual(first.read_bytes()[4:8], b"\x00\x00\x00\x00")
        with tarfile.open(first, "r:gz") as tar:
            self.assertEqual([m.name for m in tar.getmembers()], ["manifest.json", "train.jsonl", "predict-dev.jsonl"])
            self.assertTrue(all(m.mtime == 0 and m.uid == 0 and m.uname == "" for m in tar.getmembers()))

    def test_predict_files_carry_no_label(self) -> None:
        manifest, files, _ = bundle.read_bundle(self.build())
        rows = files["predict-dev.jsonl"]
        self.assertEqual([row["pair_id"] for row in rows], ["q1", "q2"])
        for row in rows:
            self.assertEqual(list(row), ["pair_id", "text_a", "text_b"])
        raw = members(self.root / "bundle.tar.gz")["predict-dev.jsonl"].decode("utf-8")
        for key in ("label", "relation", "class3", "verified", "confidence"):
            self.assertNotIn(f'"{key}"', raw)
        self.assertEqual(bundle.predict_sets_of(files), {"dev": rows})

    def test_train_rows_carry_only_the_teachers_three_class_label(self) -> None:
        _, files, _ = bundle.read_bundle(self.build())
        rows = files["train.jsonl"]
        self.assertEqual([row["pair_id"] for row in rows], [p.pair_id for p in self.fx.pairs if p.pair_id != "p32"])
        expected = {"none": 0, "link": 1, "merge": 2, "supersede": 2}
        for index, row in enumerate(rows):
            self.assertEqual(list(row), ["pair_id", "group", "text_a", "text_b", "label"])
            self.assertEqual(row["label"], expected[RELATIONS[index % 4]])
        raw = members(self.root / "bundle.tar.gz")["train.jsonl"].decode("utf-8")
        for key in ("relation", "class3", "first_pass", "verified", "run_id"):
            self.assertNotIn(key, raw)
        # the group is a hash of the new note's key, the same for one note's pairs
        self.assertEqual(rows[0]["group"], bundle.group_of("N0"))
        self.assertEqual(len({row["group"] for row in rows[:3]}), 1)
        self.assertNotIn("N0", rows[0]["group"])

    def test_manifest_lists_rows_and_sha256_of_every_file(self) -> None:
        path = self.build()
        manifest, _, manifest_sha = bundle.read_bundle(path)
        raw = members(path)
        self.assertEqual(manifest_sha, bundle.sha256_bytes(raw["manifest.json"]))
        self.assertEqual(manifest["bundle_format"], bundle.BUNDLE_FORMAT)
        self.assertEqual(manifest["text_template"], "v1")
        self.assertEqual(manifest["label_names"], ["none", "link", "handover"])
        self.assertEqual(manifest["files"], {
            "train.jsonl": {"rows": 11, "sha256": bundle.sha256_bytes(raw["train.jsonl"])},
            "predict-dev.jsonl": {"rows": 2, "sha256": bundle.sha256_bytes(raw["predict-dev.jsonl"])},
        })
        # relations cycle none/link/merge/supersede over 11 judged pairs: 3 none, 3 link, 5 handover
        self.assertEqual(manifest["train_class_counts"], {"none": 3, "link": 3, "handover": 5})
        self.assertEqual(manifest["skipped_unlabeled_pairs"], 1)
        self.assertEqual(manifest["train_groups"], 4)
        self.assertEqual(set(manifest["inputs"]), {"pairs", "teacher_labels", "predict:dev"})
        self.assertEqual(manifest["inputs"]["pairs"], bundle.sha256_file(self.root / "pairs.jsonl"))
        self.assertEqual(manifest["code_version"], CODE_VERSION)

    def test_duplicate_pair_id_is_refused(self) -> None:
        self.fx.pairs.append(make_pair("p00", "N9"))
        self.fx.write()
        self.assert_refused("pair_id 重复：p00")

    def test_duplicate_teacher_line_is_refused(self) -> None:
        self.fx.teacher.append(teacher_line("p00", "link"))
        self.fx.write()
        self.assert_refused("pair_id 重复：p00")

    def test_missing_pair_field_is_refused_without_printing_its_text(self) -> None:
        lines = (self.root / "pairs.jsonl").read_text(encoding="utf-8").splitlines()
        broken = json.loads(lines[2])
        del broken["new_note"]["title"]
        lines[2] = json.dumps(broken, ensure_ascii=False)
        (self.root / "pairs.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
        stderr = self.assert_refused("第 3 行不符合章节对契约")
        self.assertIn("new_note.title", stderr)

    def test_whole_note_pair_is_refused(self) -> None:
        self.fx.pairs[1] = self.fx.pairs[1].model_copy(update={"candidate_section": None})
        self.fx.write()
        self.assert_refused("不是章节对")

    def test_missing_teacher_key_is_refused(self) -> None:
        del self.fx.teacher[0]["class3"]
        self.fx.write()
        self.assert_refused("缺字段：class3")

    def test_class3_must_match_relation(self) -> None:
        self.fx.teacher[2]["class3"] = "link"  # relation merge
        self.fx.write()
        self.assert_refused("对不上")

    def test_class3_rule(self) -> None:
        allowed = [
            ("merge", "merge", "handover"), ("supersede", "link", "handover"), ("merge", None, "handover"),
            ("none", "none", "none"), ("link", "link", "link"), ("link", None, "link"),
            ("none", "merge", "handover"), ("link", "supersede", "handover"),
            ("link", "merge", "link"),  # relation itself is always allowed for none/link
        ]
        refused = [
            ("merge", "merge", "link"), ("supersede", "none", "none"),
            ("none", "link", "handover"), ("link", None, "handover"), ("none", "none", "link"),
        ]
        for relation, first_pass, class3 in allowed:
            self.assertTrue(bundle.class3_matches(relation, first_pass, class3), (relation, first_pass, class3))
        for relation, first_pass, class3 in refused:
            self.assertFalse(bundle.class3_matches(relation, first_pass, class3), (relation, first_pass, class3))

    def test_first_pass_merge_reverted_by_checking_trains_as_handover(self) -> None:
        # p01 is link in the fixture; its first pass said merge, so the teacher file marks it handover
        self.fx.teacher[1].update(first_pass_relation="merge", class3="handover")
        self.fx.write()
        code, _, stderr = run_bundle(self.fx.argv())
        self.assertEqual(code, 0, stderr)
        manifest, files, _ = bundle.read_bundle(self.root / "bundle.tar.gz")
        self.assertEqual(files["train.jsonl"][1]["label"], 2)
        self.assertEqual(manifest["train_class_counts"], {"none": 3, "link": 2, "handover": 6})

    def test_handover_without_a_merge_anywhere_is_refused(self) -> None:
        self.fx.teacher[0]["class3"] = "handover"  # relation none, first pass none
        self.fx.write()
        self.assert_refused("first_pass_relation=none 对不上")

    def test_teacher_line_for_an_unknown_pair_is_refused(self) -> None:
        self.fx.teacher.append(teacher_line("p99", "none"))
        self.fx.write()
        self.assert_refused("不在章节对文件里")

    def test_pair_both_trained_and_predicted_is_refused(self) -> None:
        self.fx.dev.append(self.fx.pairs[0])
        self.fx.write()
        self.assert_refused("同一对不能既训练又预测")

    def test_predict_name_val_and_bad_names_are_refused(self) -> None:
        argv = self.fx.argv()
        argv[argv.index("--predict") + 1] = f"val={self.root / 'dev.jsonl'}"
        self.assert_refused("不能是 val", argv)
        argv[argv.index("--predict") + 1] = f"../x={self.root / 'dev.jsonl'}"
        self.assert_refused("只能用字母", argv)

    def test_existing_output_is_not_overwritten(self) -> None:
        path = self.build()
        before = path.read_bytes()
        code, _, stderr = run_bundle(self.fx.argv())
        self.assertEqual(code, 1)
        self.assertIn("拒绝覆盖", stderr)
        self.assertEqual(path.read_bytes(), before)

    def test_unlabeled_pairs_only_is_refused(self) -> None:
        self.fx.teacher = []
        self.fx.write()
        self.assert_refused("训练集是空的")


class ReadBundleTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.fx = Fixture(self.root)
        code, _, stderr = run_bundle(self.fx.argv())
        self.assertEqual(code, 0, stderr)
        self.path = self.root / "bundle.tar.gz"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_other_format_version_is_refused_with_a_hint(self) -> None:
        def bump(files: dict[str, bytes]) -> None:
            manifest = json.loads(files["manifest.json"])
            manifest["bundle_format"] = 99
            files["manifest.json"] = json.dumps(manifest).encode()

        rewrite_bundle(self.path, bump)
        with self.assertRaisesRegex(bundle.BundleError, "格式版本是 99，这份脚本只认 1"):
            bundle.read_bundle(self.path)
        # the training script turns it into exit 2 before importing torch
        err = io.StringIO()
        with redirect_stderr(err), redirect_stdout(io.StringIO()):
            code = trainer.main(["train", "--bundle", str(self.path), "--out-dir", str(self.root / "out")])
        self.assertEqual(code, trainer.EXIT_INPUT)
        self.assertIn("格式版本", err.getvalue())

    def test_changed_file_is_caught_by_its_sha256(self) -> None:
        def tamper(files: dict[str, bytes]) -> None:
            files["train.jsonl"] = files["train.jsonl"].replace(b'"label":0', b'"label":1', 1)

        rewrite_bundle(self.path, tamper)
        with self.assertRaisesRegex(bundle.BundleError, "sha256 和清单对不上"):
            bundle.read_bundle(self.path)

    def test_truncated_copy_is_caught(self) -> None:
        data = self.path.read_bytes()
        self.path.write_bytes(data[: len(data) // 2])
        with self.assertRaisesRegex(bundle.BundleError, "打不开训练包|拷完整"):
            bundle.read_bundle(self.path)

    def test_missing_bundle_gives_exit_2(self) -> None:
        err = io.StringIO()
        with redirect_stderr(err), redirect_stdout(io.StringIO()):
            code = trainer.main(["train", "--bundle", str(self.root / "nope.tar.gz")])
        self.assertEqual(code, trainer.EXIT_INPUT)
        self.assertIn("找不到训练包", err.getvalue())

    @unittest.skipIf(importlib.util.find_spec("torch") is not None, "torch is installed here")
    def test_without_torch_the_advice_is_to_use_the_wrapper(self) -> None:
        err = io.StringIO()
        with redirect_stderr(err), redirect_stdout(io.StringIO()):
            code = trainer.main(["train", "--bundle", str(self.path), "--out-dir", str(self.root / "out")])
        self.assertEqual(code, trainer.EXIT_INPUT)
        self.assertIn("scripts/small_model_train.sh", err.getvalue())
        self.assertFalse((self.root / "out").exists())

    def test_line_separator_inside_text_survives(self) -> None:
        self.fx.pairs[0].new_section.text += " a b\x0cc"
        self.fx.write()
        code, _, stderr = run_bundle(self.fx.argv("other.tar.gz"))
        self.assertEqual(code, 0, stderr)
        _, files, _ = bundle.read_bundle(self.root / "other.tar.gz")
        self.assertTrue(files["train.jsonl"][0]["text_a"].endswith(" a b\x0cc"))


class TemplateTests(unittest.TestCase):
    def test_template_v1_is_fixed(self) -> None:
        self.assertEqual(bundle.TEXT_TEMPLATE_VERSION, "v1")
        self.assertEqual(
            bundle.render_side("标题甲", "文件夹/子", "一级 > 二级", "正文第一行\n第二行"),
            "标题：标题甲\n文件夹：文件夹/子\n小节：一级 > 二级\n\n正文第一行\n第二行",
        )

    def test_pair_texts_are_new_side_then_candidate_side(self) -> None:
        text_a, text_b = bundle.pair_texts(make_pair("p1", "N1", cand_key="c7"))
        self.assertEqual(text_a, f"标题：新笔记N1\n文件夹：示例/文件夹\n小节：一级 > 二级\n\n{SECRET} 新的小节 p1")
        self.assertEqual(text_b, "标题：候选c7\n文件夹：\n小节：旧的小节\n\n候选的小节 p1")
        self.assertEqual(bundle.pair_texts(make_pair("p1", "N1", cand_key="c7")), (text_a, text_b))


def _rows(groups: int, per_group: int = 3) -> list[dict]:
    return [{"pair_id": f"g{g}-{i}", "group": f"g{g}", "label": i % 3} for g in range(groups) for i in range(per_group)]


class SplitTests(unittest.TestCase):
    def test_a_note_is_never_on_both_sides(self) -> None:
        train, val = trainer.split_by_group(_rows(20), 0.2, seed=7)
        self.assertEqual(len({r["group"] for r in val}), 4)
        self.assertFalse({r["group"] for r in train} & {r["group"] for r in val})
        self.assertEqual(len(train) + len(val), 60)

    def test_split_depends_on_seed_not_on_row_order(self) -> None:
        rows = _rows(20)
        _, val = trainer.split_by_group(rows, 0.2, seed=7)
        _, val_reversed = trainer.split_by_group(list(reversed(rows)), 0.2, seed=7)
        self.assertEqual({r["group"] for r in val}, {r["group"] for r in val_reversed})
        other_seeds = [{r["group"] for r in trainer.split_by_group(rows, 0.2, seed=s)[1]} for s in range(8, 14)]
        self.assertTrue(any(groups != {r["group"] for r in val} for groups in other_seeds))

    def test_small_or_bad_inputs(self) -> None:
        train, val = trainer.split_by_group(_rows(2), 0.01, seed=1)
        self.assertEqual((len({r["group"] for r in train}), len({r["group"] for r in val})), (1, 1))
        _, val = trainer.split_by_group(_rows(3), 0.99, seed=1)
        self.assertEqual(len({r["group"] for r in val}), 2)
        with self.assertRaises(trainer.InputError):
            trainer.split_by_group(_rows(1), 0.1, seed=1)
        for fraction in (0, 1, -0.5):
            with self.assertRaises(trainer.InputError):
                trainer.split_by_group(_rows(5), fraction, seed=1)


class WeightAndMetricTests(unittest.TestCase):
    def test_class_weights_are_balanced(self) -> None:
        # counts 3 / 1 / 2 of 6: weight = 6 / (3 * count)
        weights = trainer.class_weights([0, 0, 0, 1, 2, 2])
        for got, want in zip(weights, [6 / 9, 2.0, 1.0]):
            self.assertAlmostEqual(got, want)
        self.assertEqual(trainer.class_weights([0, 1, 2]), [1.0, 1.0, 1.0])

    def test_class_weights_need_every_class(self) -> None:
        with self.assertRaisesRegex(trainer.InputError, "handover"):
            trainer.class_weights([0, 1, 1])

    def test_macro_f1(self) -> None:
        self.assertEqual(trainer.macro_f1([0, 1, 2], [0, 1, 2]), 1.0)
        # class 0: tp1 fp1 fn0 -> 2/3; class 1: tp0 fp0 fn1 -> 0; class 2 absent -> left out
        self.assertAlmostEqual(trainer.macro_f1([0, 1], [0, 0]), (2 / 3 + 0) / 2)
        self.assertEqual(trainer.macro_f1([], []), 0.0)

    def test_schedule_warms_up_then_decays(self) -> None:
        factors = [trainer.lr_factor(step, 2, 10) for step in range(11)]
        self.assertEqual(factors[:3], [0.0, 0.5, 1.0])
        self.assertAlmostEqual(factors[6], 0.5)
        self.assertEqual(factors[10], 0.0)
        self.assertEqual(trainer.optimizer_steps_per_epoch(n_rows=33, batch_size=2, grad_accum=8), 3)

    def test_estimate(self) -> None:
        seconds = trainer.estimate_seconds(n_train=100, n_val=10, n_predict=50, epochs=3,
                                           train_per_pair=2.0, predict_per_pair=0.5)
        self.assertEqual(seconds, 3 * (200 + 5) + 25)

    def test_smoke_rows_are_made_up_long_and_cover_every_class(self) -> None:
        rows = trainer.smoke_rows()
        self.assertEqual(len(rows), 48)
        self.assertEqual(set(trainer.class_counts([r["label"] for r in rows])), {16})
        self.assertTrue(all("编造" in r["text_a"] and len(r["text_a"]) > 1500 for r in rows))
        self.assertEqual(len({r["group"] for r in rows}), 16)

    def test_character_cut_is_eight_characters_per_token(self) -> None:
        self.assertEqual(trainer.CHARS_PER_TOKEN_CAP, 8)
        self.assertEqual(trainer.char_limit(1024), 8192)

    def test_trainer_uses_the_bundle_constants(self) -> None:
        self.assertIs(trainer.LABEL_NAMES, bundle.LABEL_NAMES)
        self.assertEqual(trainer.N_CLASSES, 3)
        self.assertIn(trainer.VAL_NAME, bundle.RESERVED_PREDICT_NAMES)


class ShellScriptTests(unittest.TestCase):
    """Every shell script under scripts/ runs under macOS's own bash 3.2 (M4d: all of them, found by a glob, so a
    new script is covered without anyone adding it here)."""

    def test_no_bare_variable_runs_into_a_non_ascii_character(self) -> None:
        # bash 3.2 takes the first byte of a following non-ASCII character as part of the
        # name: "$PY（" is read as the variable "PY\xef" and fails under `set -u`
        # (2026-12-14, the author's Mac: "PY?: unbound variable"). Such variables need braces.
        import re

        scripts = sorted((Path(__file__).resolve().parents[2] / "scripts").glob("*.sh"))
        self.assertIn("small_model_train.sh", [script.name for script in scripts])
        for script in scripts:
            with self.subTest(script=script.name):
                text = script.read_text(encoding="utf-8")
                bare = re.findall(r"\$[A-Za-z_][A-Za-z0-9_]*(?=[^\x00-\x7f])", text)
                self.assertEqual(bare, [])

    def test_install_backend_takes_only_the_small_model_option(self) -> None:
        # Refused before anything is checked or installed.
        import subprocess

        script = Path(__file__).resolve().parents[2] / "scripts" / "install_backend.sh"
        completed = subprocess.run(["bash", str(script), "--bogus"], capture_output=True, text=True, timeout=30)
        self.assertEqual(completed.returncode, 2)
        self.assertIn("不认识的参数：--bogus", completed.stderr)
        self.assertEqual(completed.stdout, "")


if __name__ == "__main__":
    unittest.main()
