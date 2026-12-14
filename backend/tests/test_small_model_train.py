"""Tests for M4b: eval/small_model/train_reranker.py end to end, with PyTorch.

Skipped where torch or transformers is not installed (the backend's own
environment has neither). To run them, use an environment with the pinned
``eval/small_model/requirements-train.txt`` (CPU build is enough) plus pydantic,
from ``backend/``::

    OMP_NUM_THREADS=1 <venv>/bin/python -m unittest tests.test_small_model_train -v

Nothing is downloaded: the "base model" is a tiny XLM-RoBERTa reranker built
here (random weights, about forty thousand parameters, a one-output head like
the real reranker's) with a tokenizer whose vocabulary is the characters of the
made-up texts below. Training loads it with the three-class head the same way
it loads ``BAAI/bge-reranker-v2-m3``.

The smoke tests use shorter made-up rows than the real smoke run (``repeat=3``):
the tokenizers library builds every combination of the two sides' overflow
pieces when it truncates a pair, so 2,000-character sides cut to 64 tokens cost
seconds per pair here. At the real lengths (512, 1024) that is a few pieces.
"""
from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import importlib.util
import io
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

_SMALL_MODEL_DIR = Path(__file__).resolve().parents[2] / "eval" / "small_model"
if str(_SMALL_MODEL_DIR) not in sys.path:
    sys.path.insert(0, str(_SMALL_MODEL_DIR))

import bundle  # noqa: E402
import train_reranker as trainer  # noqa: E402

HAS_TORCH = all(importlib.util.find_spec(name) is not None for name in ("torch", "transformers"))
MARKER = "编造正文MARKER"
TOPICS = ("咖啡", "番茄", "链条", "记账", "跑步", "修书", "花盆", "面包")


def _pair(pair_id: str, new_key: str, topic_a: str, topic_b: str) -> SimpleNamespace:
    """A stand-in with just the fields ``bundle.pair_texts`` reads (no pydantic needed)."""
    def note(key: str, title: str) -> SimpleNamespace:
        return SimpleNamespace(note_key=key, title=title, folder="示例")

    def section(heading: str, text: str) -> SimpleNamespace:
        return SimpleNamespace(heading_path=heading, text=text)

    return SimpleNamespace(
        pair_id=pair_id,
        new_note=note(new_key, f"编造的{topic_a}笔记"),
        candidate=note(f"c-{pair_id}", f"编造的{topic_b}笔记"),
        new_section=section(f"{topic_a}的小节", f"{MARKER}：关于{topic_a}的记录。" * 12),
        candidate_section=section(f"{topic_b}的小节", f"关于{topic_b}的另一段记录。" * 12),
    )


def make_bundle(path: Path) -> dict:
    """8 new notes x 3 pairs (labels 0, 1, 2 in every note) to train on; 5 pairs to predict."""
    train_pairs, teacher = [], {}
    relations = ("none", "link", "merge")
    for g in range(8):
        for i in range(3):
            pair = _pair(f"t{g}{i}", f"N{g}", TOPICS[g], TOPICS[(g + i) % len(TOPICS)])
            train_pairs.append(pair)
            teacher[pair.pair_id] = {"class3": bundle.RELATION_TO_CLASS3[relations[i]]}
    dev = [_pair(f"d{i}", f"M{i}", TOPICS[i], TOPICS[i + 1]) for i in range(5)]
    files, manifest = bundle.build_bundle(
        train_pairs, teacher, {"dev": dev}, input_hashes={}, code_version={"git_commit": "test"}
    )
    bundle.write_bundle(path, files)
    return manifest


def make_tiny_reranker(directory: Path, max_positions: int = 260) -> None:
    """A random tiny XLM-RoBERTa with a one-score head, and an XLM-R tokenizer.

    ``max_positions`` must exceed the longest padded input by 2 (XLM-R's
    position ids start after the padding id).
    """
    import torch
    from transformers import XLMRobertaConfig, XLMRobertaForSequenceClassification, XLMRobertaTokenizer

    texts = [row[key] for row in trainer.smoke_rows() for key in ("text_a", "text_b")]
    texts += [bundle.render_side("编造的笔记", "示例", "小节", "")]
    for topic in TOPICS:
        pair = _pair("x", "y", topic, topic)
        texts += list(bundle.pair_texts(pair))
    chars = sorted(set("".join(texts)) - {" ", "\n"})
    vocab = [("<s>", 0.0), ("<pad>", 0.0), ("</s>", 0.0), ("<unk>", 0.0), ("▁", -1.0)]
    vocab += [(char, -2.0) for char in chars] + [("<mask>", 0.0)]
    tokenizer = XLMRobertaTokenizer(vocab=vocab)
    tokenizer.save_pretrained(directory)
    config = XLMRobertaConfig(
        vocab_size=len(tokenizer), hidden_size=32, num_hidden_layers=2, num_attention_heads=2,
        intermediate_size=64, max_position_embeddings=max_positions, num_labels=1,
        pad_token_id=tokenizer.pad_token_id, bos_token_id=tokenizer.cls_token_id, eos_token_id=tokenizer.sep_token_id,
    )
    torch.manual_seed(0)
    XLMRobertaForSequenceClassification(config).save_pretrained(directory)


def run(argv: list[str]) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = trainer.main(argv)
    return code, out.getvalue(), err.getvalue()


@unittest.skipUnless(HAS_TORCH, "torch / transformers not installed")
class TrainEndToEndTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        import torch

        torch.set_num_threads(1)
        cls._tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls._tmp.name)
        cls.model_dir = cls.root / "tiny-reranker"
        make_tiny_reranker(cls.model_dir)
        cls.bundle_path = cls.root / "bundle.tar.gz"
        cls.manifest = make_bundle(cls.bundle_path)

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmp.cleanup()

    def base_args(self, command: str, run_id: str) -> list[str]:
        return [command, "--bundle", str(self.bundle_path), "--base-model", str(self.model_dir), "--device", "cpu",
                "--out-dir", str(self.root / "out"), "--run-id", run_id, "--batch-size", "4", "--eval-batch-size", "8"]

    def train_args(self, run_id: str, *extra: str) -> list[str]:
        return [*self.base_args("train", run_id), "--epochs", "2", "--grad-accum", "2", "--max-length", "128",
                "--val-fraction", "0.25", "--log-every", "2", *extra]

    def read_predictions(self, path: Path) -> list[dict]:
        rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        for row in rows:
            self.assertEqual(list(row), ["pair_id", "logits"])
            self.assertEqual(len(row["logits"]), 3)
            self.assertTrue(all(isinstance(value, float) for value in row["logits"]))
        return rows

    def test_train_select_predict_write(self) -> None:
        code, stdout, stderr = run(self.train_args("r1"))
        self.assertEqual(code, 0, stderr[-2000:])
        run_dir = self.root / "out" / "r1"
        self.assertTrue(run_dir.is_dir())
        self.assertFalse((self.root / "out" / "r1.partial").exists())
        self.assertEqual(
            sorted(p.name for p in run_dir.iterdir()),
            ["model", "predictions-dev.jsonl", "predictions-val.jsonl", "train_log.json"],
        )
        log = json.loads((run_dir / "train_log.json").read_text(encoding="utf-8"))
        _, files, manifest_sha = bundle.read_bundle(self.bundle_path)
        train_rows, val_rows = trainer.split_by_group(files["train.jsonl"], 0.25, 42)

        # predictions: one line per pair, in the bundle's order, three raw scores each
        val_pred = self.read_predictions(run_dir / "predictions-val.jsonl")
        dev_pred = self.read_predictions(run_dir / "predictions-dev.jsonl")
        self.assertEqual([row["pair_id"] for row in val_pred], [row["pair_id"] for row in val_rows])
        self.assertEqual([row["pair_id"] for row in dev_pred], [f"d{i}" for i in range(5)])
        self.assertEqual(len(val_rows), 6)  # 2 of 8 notes held out, 3 pairs each

        # the log
        self.assertEqual(log["data"]["train_rows"], 18)
        self.assertEqual(log["data"]["val_rows"], 6)
        self.assertEqual(log["data"]["val_groups"], 2)
        self.assertEqual(log["data"]["train_class_counts"], {"none": 6, "link": 6, "handover": 6})
        self.assertEqual(log["bundle"]["manifest_sha256"], manifest_sha)
        self.assertEqual(log["bundle"]["sha256"], bundle.sha256_file(self.bundle_path))
        self.assertEqual(log["device"], "cpu")
        self.assertEqual(log["seed"], 42)
        self.assertEqual(log["label_names"], ["none", "link", "handover"])
        self.assertEqual(set(log["versions"]), {"python", "torch", "transformers", "platform", "machine"})
        self.assertEqual([entry["epoch"] for entry in log["epochs"]], [1, 2])
        for entry in log["epochs"]:
            self.assertEqual(set(entry), {"epoch", "train_loss", "val_loss", "val_loss_unweighted", "val_macro_f1",
                                          "seconds"})
        best = min(log["epochs"], key=lambda entry: entry["val_loss"])
        self.assertEqual(log["best_epoch"], best["epoch"])
        self.assertEqual(log["char_cut"], {"chars_per_token": 8, "chars_per_side": 128 * 8})
        self.assertEqual(log["optimizer_steps"], 2 * 3)  # 18 rows / batch 4 = 5 batches, accum 2 -> 3 per epoch
        self.assertEqual(log["outputs"]["predictions-dev.jsonl"]["rows"], 5)
        self.assertEqual(log["outputs"]["predictions-val.jsonl"]["sha256"],
                         bundle.sha256_file(run_dir / "predictions-val.jsonl"))
        self.assertGreater(log["seconds_total"], 0)

        # no note text leaves in the files meant to be copied back
        for name in ("train_log.json", "predictions-val.jsonl", "predictions-dev.jsonl"):
            self.assertNotIn(MARKER, (run_dir / name).read_text(encoding="utf-8"))
            self.assertNotIn("编造的", (run_dir / name).read_text(encoding="utf-8"))
        self.assertIn("不要上传、不要提交", stdout)
        self.assertIn("predictions-dev.jsonl", stdout)

        # the saved model is the three-class one and loads back
        from transformers import AutoModelForSequenceClassification

        reloaded = AutoModelForSequenceClassification.from_pretrained(run_dir / "model")
        self.assertEqual(reloaded.config.num_labels, 3)
        self.assertEqual(reloaded.config.id2label, {0: "none", 1: "link", 2: "handover"})
        self.assertEqual(reloaded.classifier.out_proj.out_features, 3)

    def test_character_cut_keeps_what_the_tokenizer_would_keep(self) -> None:
        from transformers import AutoTokenizer

        tokenizer = AutoTokenizer.from_pretrained(self.model_dir)
        long_a = "关于咖啡的另一段记录。" * 140  # 1,540 characters, one token each here
        long_b = "关于番茄的记录。" * 190  # 1,520 (kept short: the uncut call below is the slow path)
        rows = [{"text_a": long_a, "text_b": long_b}, {"text_a": "短的一段。", "text_b": long_b}]
        for max_length in (128,):
            self.assertLess(trainer.char_limit(max_length), len(long_b))  # the cut does happen
            cut = trainer.encode(tokenizer, rows, max_length, "cpu")
            uncut = tokenizer([r["text_a"] for r in rows], [r["text_b"] for r in rows], truncation="longest_first",
                              max_length=max_length, padding="longest", pad_to_multiple_of=64, return_tensors="pt")
            self.assertEqual(cut["input_ids"].tolist(), uncut["input_ids"].tolist())

    def test_earlier_epoch_is_reloaded_for_predictions(self) -> None:
        losses = iter([1.0, 2.0])  # epoch 1 is best, so prediction must reload model/
        real_evaluate = trainer.evaluate

        def fake_evaluate(logits, labels, weights):  # noqa: ANN001, ANN202
            metrics = real_evaluate(logits, labels, weights)
            metrics["val_loss"] = next(losses)
            return metrics

        with mock.patch.object(trainer, "evaluate", side_effect=fake_evaluate), \
                mock.patch.object(trainer, "load_model", wraps=trainer.load_model) as load:
            code, stdout, stderr = run(self.train_args("r2"))
        self.assertEqual(code, 0, stderr[-2000:])
        self.assertEqual(load.call_count, 2)
        self.assertEqual(load.call_args_list[1].args[0], str(self.root / "out" / "r2.partial" / "model"))
        log = json.loads((self.root / "out" / "r2" / "train_log.json").read_text(encoding="utf-8"))
        self.assertEqual(log["best_epoch"], 1)
        self.assertEqual(len(self.read_predictions(self.root / "out" / "r2" / "predictions-dev.jsonl")), 5)

    def test_existing_run_is_refused(self) -> None:
        code, _, stderr = run(self.train_args("r3", "--epochs", "1"))
        self.assertEqual(code, 0, stderr[-2000:])
        code, _, stderr = run(self.train_args("r3", "--epochs", "1"))
        self.assertEqual(code, trainer.EXIT_INPUT)
        self.assertIn("输出目录已存在", stderr)

    def test_failure_leaves_only_a_partial_directory(self) -> None:
        with mock.patch.object(trainer, "write_predictions", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                run(self.train_args("r4", "--epochs", "1"))
        self.assertFalse((self.root / "out" / "r4").exists())
        self.assertTrue((self.root / "out" / "r4.partial").is_dir())

    def test_out_of_memory_gives_advice_and_exit_3(self) -> None:
        with mock.patch.object(trainer, "build_optimizer",
                               side_effect=RuntimeError("MPS backend out of memory (MPS allocated: 20 GB)")):
            code, _, stderr = run(self.train_args("r5"))
        self.assertEqual(code, trainer.EXIT_OOM)
        self.assertIn("--batch-size 2 --grad-accum 4", stderr)
        self.assertIn("--activation-checkpointing", stderr)

    def test_unloadable_base_model_gives_advice_and_exit_4(self) -> None:
        argv = self.train_args("r6")
        argv[argv.index("--base-model") + 1] = str(self.root / "no-such-model")
        code, _, stderr = run(argv)
        self.assertEqual(code, trainer.EXIT_LOAD)
        self.assertIn("HF_ENDPOINT", stderr)

    def run_smoke(self, argv: list[str]) -> tuple[int, str, str]:
        short_rows = trainer.smoke_rows(repeat=3)
        with mock.patch.object(trainer, "smoke_rows", return_value=short_rows):
            return run(argv)

    def test_smoke_measures_each_length_and_estimates_the_full_run(self) -> None:
        argv = [*self.base_args("smoke", "s1"), "--max-lengths", "64,128", "--smoke-steps", "3", "--batch-size", "2",
                "--activation-checkpointing"]
        code, stdout, stderr = self.run_smoke(argv)
        self.assertEqual(code, 0, stderr[-2000:])
        report = json.loads((self.root / "out" / "smoke-s1.json").read_text(encoding="utf-8"))
        self.assertEqual(report["device"], "cpu")
        self.assertTrue(report["activation_checkpointing"])
        self.assertEqual(sorted(report["lengths"]), ["128", "64"])
        for entry in report["lengths"].values():
            self.assertEqual(len(entry["step_seconds"]), 3)
            self.assertGreater(entry["train_seconds_per_pair"], 0)
        self.assertEqual(report["bundle"]["train_rows"], 21)  # val-fraction 0.1 of 8 notes -> 1 held out
        self.assertEqual(sorted(report["bundle"]["estimates"]), ["128", "64"])
        self.assertIn("share_over_128", report["bundle"]["token_lengths"])
        self.assertIn("全量", stdout)
        self.assertNotIn(MARKER, json.dumps(report, ensure_ascii=False))

    def test_smoke_out_of_memory_keeps_what_it_measured(self) -> None:
        real_measure = trainer._measure_length

        def measure(args, model, tokenizer, optimizer, loss_fn, rows, max_length, device):  # noqa: ANN001, ANN202
            if max_length == 128:
                raise RuntimeError("MPS backend out of memory (MPS allocated: 20 GB)")
            return real_measure(args, model, tokenizer, optimizer, loss_fn, rows, max_length, device)

        argv = [*self.base_args("smoke", "s3"), "--max-lengths", "64,128", "--smoke-steps", "2", "--batch-size", "2"]
        with mock.patch.object(trainer, "_measure_length", side_effect=measure):
            code, _, stderr = self.run_smoke(argv)
        self.assertEqual(code, trainer.EXIT_OOM)
        self.assertIn("--batch-size 1", stderr)
        report = json.loads((self.root / "out" / "smoke-s3.json").read_text(encoding="utf-8"))
        self.assertEqual(len(report["lengths"]["64"]["step_seconds"]), 2)
        self.assertTrue(report["lengths"]["128"]["oom"])
        self.assertEqual(sorted(report["bundle"]["estimates"]), ["64"])

    def test_smoke_without_bundle(self) -> None:
        argv = ["smoke", "--base-model", str(self.model_dir), "--device", "cpu", "--out-dir", str(self.root / "out"),
                "--run-id", "s2", "--max-lengths", "64", "--smoke-steps", "2", "--batch-size", "2"]
        code, stdout, stderr = self.run_smoke(argv)
        self.assertEqual(code, 0, stderr[-2000:])
        self.assertIn("冒烟通过", stdout)
        self.assertNotIn("bundle", json.loads((self.root / "out" / "smoke-s2.json").read_text(encoding="utf-8")))


if __name__ == "__main__":
    unittest.main()
