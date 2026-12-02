from __future__ import annotations

import ast
import inspect
import json
from pathlib import Path
import tempfile
import unittest

from app.contracts.writeback import Relation
from app.writeback import fingerprint as fingerprint_module
from app.writeback.fingerprint import (
    BLANK_CHARS,
    MARKER_RE,
    NoteDecodeError,
    canonicalize,
    contains_marker,
    dedup_key,
    derive_op_id,
    fingerprint,
    fingerprint_file,
    is_blank_line,
    is_marker_line,
    logical_lines,
    marker_token,
    read_note_text,
)


VECTORS_PATH = Path(__file__).resolve().parent / "fixtures" / "writeback_vectors.json"


def _load_vectors() -> dict:
    return json.loads(VECTORS_PATH.read_text(encoding="utf-8"))


class FingerprintVectorTests(unittest.TestCase):
    """向量文件是两端共用的定义；这里逐条复现。"""

    @classmethod
    def setUpClass(cls) -> None:
        cls.vectors = _load_vectors()
        cls.cases = {case["name"]: case for case in cls.vectors["fingerprint_cases"]}

    def test_vector_file_rules_match_implementation_constants(self) -> None:
        rules = self.vectors["rules"]
        self.assertEqual(self.vectors["version"], 1)
        self.assertEqual(frozenset(rules["blank_chars"]), BLANK_CHARS)
        self.assertEqual(rules["marker_regex"], MARKER_RE.pattern)

    def test_fingerprint_cases_reproduce_logical_lines_canonical_and_fingerprint(self) -> None:
        self.assertGreaterEqual(len(self.cases), 19)
        for name, case in self.cases.items():
            with self.subTest(case=name):
                actual_lines = [
                    {"n": line.n, "physical": line.physical, "text": line.text}
                    for line in logical_lines(case["text"])
                ]
                self.assertEqual(actual_lines, case["logical_lines"])
                self.assertEqual(canonicalize(case["text"]), case["canonical"])
                self.assertEqual(fingerprint(case["text"]), case["fingerprint"])

    def test_equal_fingerprint_groups_are_equal_within_group(self) -> None:
        for group in self.vectors["equal_fingerprint_groups"]:
            with self.subTest(group=group):
                fingerprints = {fingerprint(self.cases[name]["text"]) for name in group}
                self.assertEqual(len(fingerprints), 1)

    def test_distinct_cases_differ_from_plain_lf(self) -> None:
        baseline = fingerprint(self.cases["plain_lf"]["text"])
        for name in self.vectors["distinct_from_plain_lf"]:
            with self.subTest(case=name):
                self.assertNotEqual(fingerprint(self.cases[name]["text"]), baseline)

    def test_op_id_cases(self) -> None:
        for case in self.vectors["op_id_cases"]:
            with self.subTest(note_path=case["note_path"]):
                op_id = derive_op_id(case["proposal_id"], case["item_id"], case["note_path"])
                self.assertEqual(op_id, case["op_id"])
                self.assertEqual(marker_token(op_id), case["marker"])
                self.assertTrue(contains_marker(f"> 行 {case['marker']}\n", op_id))
                self.assertFalse(contains_marker("> 行 %%ks:op_000000000000%%\n", op_id))

    def test_dedup_key_cases(self) -> None:
        cases = self.vectors["dedup_key_cases"]
        for index, case in enumerate(cases):
            with self.subTest(index=index):
                self.assertEqual(
                    dedup_key(
                        case["relation"],
                        case["new_note_path"],
                        case["new_text"],
                        case["old_note_path"],
                        case["old_text"],
                    ),
                    case["dedup_key"],
                )
        for left, right in self.vectors["equal_dedup_key_pairs"]:
            self.assertEqual(cases[left]["dedup_key"], cases[right]["dedup_key"])


class FingerprintRuleTests(unittest.TestCase):
    def test_only_three_blank_characters_count_as_blank(self) -> None:
        for line in ("", " ", "\t", "　", " \t　 "):
            with self.subTest(line=repr(line)):
                self.assertTrue(is_blank_line(line))
        # 这些在 Python 的 isspace() / strip() 里都算空白，这里都不算空行。
        for line in (" ", "\x0b", "\x0c", " ", "\u0085", " ", "​", "﻿", "\r", "\x1c"):
            with self.subTest(line=repr(line)):
                self.assertTrue(line.isspace() or line in {"​", "﻿"})
                self.assertFalse(is_blank_line(line))

    def test_lines_are_split_on_lf_only(self) -> None:
        for separator in ("\r", " ", " ", "\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\u0085"):
            with self.subTest(separator=repr(separator)):
                text = f"a{separator}b\n"
                self.assertEqual(len(logical_lines(text)), 1)
                self.assertNotEqual(fingerprint(text), fingerprint("a\nb\n"))

    def test_marker_line_requires_exact_lowercase_twelve_hex(self) -> None:
        self.assertTrue(is_marker_line("x %%ks:op_0123456789ab%% y"))
        self.assertFalse(is_marker_line("x %%ks:op_0123456789AB%%"))
        self.assertFalse(is_marker_line("x %%ks:op_0123456789a%%"))
        self.assertFalse(is_marker_line("x %%ks:op_0123456789abc%%"))
        # 全角数字在 Unicode 里也是“数字”，不能被当成十六进制。
        self.assertFalse(is_marker_line("x %%ks:op_０１２３４５６７８９ab%%"))

    def test_fingerprint_module_does_not_call_splitlines_isspace_or_strip(self) -> None:
        tree = ast.parse(inspect.getsource(fingerprint_module))
        forbidden = {"splitlines", "isspace", "strip", "lstrip", "rstrip"}
        called = {
            node.func.attr
            for node in ast.walk(tree)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
        }
        self.assertFalse(called & forbidden, f"forbidden calls: {sorted(called & forbidden)}")

    def test_marker_token_rejects_malformed_op_id(self) -> None:
        for op_id in ("op_0123456789AB", "op_0123", "0123456789ab", "op_0123456789abc", ""):
            with self.subTest(op_id=op_id):
                with self.assertRaises(ValueError):
                    marker_token(op_id)

    def test_dedup_key_accepts_relation_enum_and_rejects_unknown_relation(self) -> None:
        args = ("新.md", "## A\n正文\n", "旧.md", "## B\n正文\n")
        self.assertEqual(dedup_key(Relation.LINK, *args), dedup_key("link", *args))
        self.assertNotEqual(dedup_key(Relation.LINK, *args), dedup_key(Relation.NONE, *args))
        with self.assertRaises(ValueError):
            dedup_key("related", *args)


class FingerprintFileTests(unittest.TestCase):
    def test_valid_utf8_file_matches_fingerprint_of_decoded_text(self) -> None:
        samples = [
            "﻿# 标题\r\n\r\n第一段 alpha。\r\n- 列表项\r\n\r\n## 小节\r\n正文 beta。\r\n",
            "记录 😀 完成\n第二行 𠮷\n",
            "",
        ]
        with tempfile.TemporaryDirectory() as temp_dir:
            for index, text in enumerate(samples):
                with self.subTest(index=index):
                    path = Path(temp_dir) / f"note_{index}.md"
                    path.write_bytes(text.encode("utf-8"))
                    self.assertEqual(read_note_text(path), text)
                    self.assertEqual(fingerprint_file(path), fingerprint(text))
            vectors = _load_vectors()
            plain = next(c for c in vectors["fingerprint_cases"] if c["name"] == "bom_crlf")
            path = Path(temp_dir) / "bom_crlf.md"
            path.write_bytes(plain["text"].encode("utf-8"))
            self.assertEqual(fingerprint_file(path), plain["fingerprint"])

    def test_invalid_utf8_raises_dedicated_error(self) -> None:
        invalid_payloads = {
            "lone_continuation": b"# title\n\x80 body\n",
            "latin1_byte": b"caf\xe9\n",
            "truncated_sequence": "中".encode("utf-8")[:2],
            "encoded_surrogate": b"\xed\xa0\x80\n",
            "overlong": b"\xc0\xaf\n",
            "gbk": "中文".encode("gbk"),
        }
        with tempfile.TemporaryDirectory() as temp_dir:
            for name, payload in invalid_payloads.items():
                with self.subTest(payload=name):
                    path = Path(temp_dir) / f"{name}.md"
                    path.write_bytes(payload)
                    with self.assertRaises(NoteDecodeError) as raised:
                        fingerprint_file(path)
                    self.assertEqual(raised.exception.path, path)
                    self.assertIsInstance(raised.exception, ValueError)
                    self.assertIsInstance(raised.exception.__cause__, UnicodeDecodeError)


if __name__ == "__main__":
    unittest.main()
