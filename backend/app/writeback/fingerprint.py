"""笔记指纹、操作编号、去重指纹（W2 卡 14.1）。

和插件的 TypeScript 实现必须逐字节一致，由 `backend/tests/fixtures/writeback_vectors.json` 锁住。
两条容易写错的地方：
- 切行只认 "\\n"（`text.split("\\n")`），不能用 `splitlines()`——后者会在 \\r、U+2028、U+0085、\\x0c 等处切行；
- “空行”只认 " "、"\\t"、"\\u3000" 三个字符组成的行（含空串），不能用 `isspace()` / `strip()`。
"""

from __future__ import annotations

import hashlib
from pathlib import Path
import re
from typing import NamedTuple

from app.contracts.writeback import Relation


FINGERPRINT_PREFIX = "fp1:"
DEDUP_KEY_PREFIX = "dk1:"
DEDUP_KEY_VERSION = "v1"
DEDUP_KEY_SEPARATOR = "\x1f"
OP_ID_PREFIX = "op_"
OP_ID_HEX_LENGTH = 12

BLANK_CHARS = frozenset((" ", "\t", "　"))
BOM = "﻿"
# 显式写 [0-9a-f]：只认小写 ASCII 十六进制，不受 re 的 Unicode 规则影响。
MARKER_RE = re.compile(r"%%ks:op_[0-9a-f]{12}%%")
OP_ID_RE = re.compile(r"op_[0-9a-f]{12}")


class LogicalLine(NamedTuple):
    """一个逻辑行：逻辑行号 `n`、物理行号 `physical`（都从 1 起）、去掉行尾 \\r / 首行 BOM 后的文本。"""

    n: int
    physical: int
    text: str


class NoteDecodeError(ValueError):
    """笔记文件不是合法的 UTF-8。这样的笔记不出提案，记原因。"""

    def __init__(self, path: Path, reason: str) -> None:
        super().__init__(f"note is not valid UTF-8: {path} ({reason})")
        self.path = path
        self.reason = reason


def is_blank_line(line: str) -> bool:
    """只由 " "、"\\t"、"\\u3000" 组成的行（含空串）。"""
    return all(char in BLANK_CHARS for char in line)


def is_marker_line(line: str) -> bool:
    """行内任何位置含 `%%ks:op_` + 12 位小写十六进制 + `%%`。"""
    return MARKER_RE.search(line) is not None


def physical_lines(text: str) -> list[str]:
    """按 "\\n" 切出的物理行；每行去掉行尾的一个 "\\r"，第 1 行去掉开头的一个 U+FEFF。"""
    lines = text.split("\n")
    result: list[str] = []
    for index, line in enumerate(lines):
        if line.endswith("\r"):
            line = line[:-1]
        if index == 0 and line.startswith(BOM):
            line = line[1:]
        result.append(line)
    return result


def logical_lines(text: str) -> list[LogicalLine]:
    """既不是空行也不是标记行的物理行，按出现顺序从 1 编号。"""
    result: list[LogicalLine] = []
    for physical_index, line in enumerate(physical_lines(text), start=1):
        if is_blank_line(line) or is_marker_line(line):
            continue
        result.append(LogicalLine(n=len(result) + 1, physical=physical_index, text=line))
    return result


def canonicalize(text: str) -> str:
    """逻辑行用 "\\n" 连接。"""
    return "\n".join(line.text for line in logical_lines(text))


def fingerprint(text: str) -> str:
    """`"fp1:" + sha256(canonical 的 UTF-8 字节)` 的十六进制。"""
    digest = hashlib.sha256(canonicalize(text).encode("utf-8")).hexdigest()
    return f"{FINGERPRINT_PREFIX}{digest}"


def read_note_text(path: Path) -> str:
    """读文件字节，按 UTF-8 严格解码（BOM 保留为 U+FEFF）；不合法抛 `NoteDecodeError`。"""
    data = Path(path).read_bytes()
    try:
        return data.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise NoteDecodeError(Path(path), str(exc)) from exc


def fingerprint_file(path: Path) -> str:
    """对磁盘上的笔记算指纹；不是合法 UTF-8 时抛 `NoteDecodeError`。"""
    return fingerprint(read_note_text(path))


def derive_op_id(proposal_id: str, item_id: str, note_path: str) -> str:
    """`"op_" + sha256("{proposal_id}:{item_id}:{note_path}")` 的前 12 位十六进制。"""
    seed = ":".join((proposal_id, item_id, note_path))
    digest = hashlib.sha256(seed.encode("utf-8")).hexdigest()
    return f"{OP_ID_PREFIX}{digest[:OP_ID_HEX_LENGTH]}"


def is_valid_op_id(op_id: str) -> bool:
    """`op_` + 12 位小写十六进制。"""
    return OP_ID_RE.fullmatch(op_id) is not None


def marker_token(op_id: str) -> str:
    """写进笔记的标记串 `%%ks:op_…%%`；`op_id` 格式不对时抛 `ValueError`。"""
    if not is_valid_op_id(op_id):
        raise ValueError(f"invalid op_id: {op_id!r}")
    return f"%%ks:{op_id}%%"


def contains_marker(text: str, op_id: str) -> bool:
    """`text` 里是否出现这个操作的标记串（不看位置）。"""
    return marker_token(op_id) in text


def dedup_key(
    relation: Relation | str,
    new_note_path: str,
    new_text: str,
    old_note_path: str,
    old_text: str,
) -> str:
    """去重指纹：`"dk1:" + sha256("\\x1f".join(["v1", 关系, 新笔记路径, fp(新章节), 旧笔记路径, fp(旧章节)]))`。"""
    relation_value = Relation(relation).value
    seed = DEDUP_KEY_SEPARATOR.join(
        (
            DEDUP_KEY_VERSION,
            relation_value,
            new_note_path,
            fingerprint(new_text),
            old_note_path,
            fingerprint(old_text),
        )
    )
    digest = hashlib.sha256(seed.encode("utf-8")).hexdigest()
    return f"{DEDUP_KEY_PREFIX}{digest}"
