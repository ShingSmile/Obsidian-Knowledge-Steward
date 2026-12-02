"""操作文本：把条目里的模板渲染成定稿，校验定稿和用户的稿子（W2 卡 14.2）。

规则在后端和插件执行器两边都查；后端这边只会比插件严，不会比插件松，
所以通过这里校验的定稿不会在插件那边因为 `invalid_step` 被拒。
"""

from __future__ import annotations

import re

from app.contracts.writeback import (
    OpKind,
    OpPrimitive,
    ProposalItem,
    Relation,
    WritebackOp,
)
from app.writeback.fingerprint import (
    is_blank_line,
    is_marker_line,
    is_valid_op_id,
    marker_token,
    physical_lines,
)


DRAFT_PLACEHOLDER = "{{draft}}"
MARKER_PREFIX = "%%ks:op_"
MAX_OP_TEXT_CHARS = 20000
MAX_DRAFT_CHARS = 20000
# 比“不含 <script”更宽地拦：大小写不敏感，允许 < 和 script 之间有空白或 /。
SCRIPT_TAG_RE = re.compile(r"<\s*/?\s*script", re.IGNORECASE)

# 这几种操作只加标记，每个非空行都要带本操作的标记串，写进去不改变指纹。
MARKER_ONLY_KINDS = frozenset({OpKind.LINK, OpKind.SUPERSEDE_MARKER, OpKind.MERGED_MARKER})
# 种类和原语一一对应：只加标记的操作绝不能替换用户的正文。
PRIMITIVE_BY_KIND = {
    OpKind.LINK: OpPrimitive.INSERT_AFTER,
    OpKind.SUPERSEDE_MARKER: OpPrimitive.INSERT_AFTER,
    OpKind.MERGED_MARKER: OpPrimitive.INSERT_AFTER,
    OpKind.MERGE_BODY: OpPrimitive.REPLACE_LINES,
}


class WritebackValidationError(ValueError):
    """操作文本或稿子不满足规则。`rule` 是违反的那一条的短名，信息里写明原因。"""

    def __init__(self, rule: str, message: str, *, op_id: str | None = None) -> None:
        prefix = f"[{rule}]" if op_id is None else f"[{rule}] op {op_id}:"
        super().__init__(f"{prefix} {message}")
        self.rule = rule
        self.op_id = op_id


def text_length(text: str) -> int:
    """按 UTF-16 码元计长度，和插件里 JS 的 `string.length` 一致（BMP 之外的字符算 2）。"""
    return len(text.encode("utf-16-le", errors="surrogatepass")) // 2


def validate_draft(kind: Relation | OpKind | str, draft: str) -> None:
    """校验用户（或生成器）给的稿子：合并稿，或互链的那句区别说明。

    `kind` 可以是条目的 relation，也可以是操作的 kind；值为 `link` 时稿子只能是一行。
    规则：不含 `%%ks:op_`；不含 `{{draft}}`；不含 `<script`；`link` 的稿子不含换行（\\n、\\r）；
    长度（UTF-16 码元）不超过 20000。不满足抛 `WritebackValidationError`。
    """
    kind_value = getattr(kind, "value", kind)
    if MARKER_PREFIX in draft:
        raise WritebackValidationError(
            "draft_contains_marker", f"draft must not contain {MARKER_PREFIX!r}"
        )
    if DRAFT_PLACEHOLDER in draft:
        raise WritebackValidationError(
            "draft_contains_placeholder", f"draft must not contain {DRAFT_PLACEHOLDER!r}"
        )
    if SCRIPT_TAG_RE.search(draft):
        raise WritebackValidationError("draft_script_tag", "draft must not contain '<script'")
    if kind_value == Relation.LINK.value and ("\n" in draft or "\r" in draft):
        raise WritebackValidationError(
            "draft_link_multiline", "a link draft must be a single line"
        )
    length = text_length(draft)
    if length > MAX_DRAFT_CHARS:
        raise WritebackValidationError(
            "draft_too_long", f"draft is {length} chars, limit is {MAX_DRAFT_CHARS}"
        )


def validate_final_op(op: WritebackOp) -> None:
    """校验一个定稿操作；不满足抛 `WritebackValidationError`，`rule` 指明是哪一条。

    文本规则（W2 卡 14.2）：含本操作的标记串；`link` / `supersede_marker` / `merged_marker`
    的每个非空行都含标记串；`merge_body` 的第一个非空行含标记串；长度不超过 20000；不含 `<script`。
    另外（本卡补充）：除本操作的标记串外不含 `%%ks:op_`；不含没替换的 `{{draft}}`。
    种类和原语对应（主控 2026-12-01 补充）：`link` / `supersede_marker` / `merged_marker` 只能用
    `insert_after`，`merge_body` 只能用 `replace_lines`。
    字段规则（W2 卡 14.2 / 14.3 第 1 步“字段和原语相符”）：`insert_after` 不带 `end_line` /
    `end_text`，`line = 0` 时 `line_text` 是空串；`replace_lines` 要求 `1 <= line <= end_line`
    且带 `end_text`；定位行原文是单行，`line >= 1` 时不能是空行或标记行（逻辑行不会是）。
    """
    op_id = op.op_id
    if not is_valid_op_id(op_id):
        raise WritebackValidationError("op_id_format", f"invalid op_id {op_id!r}")
    if not op.note_path:
        raise WritebackValidationError("note_path_empty", "note_path is empty", op_id=op_id)
    expected_primitive = PRIMITIVE_BY_KIND[op.kind]
    if op.primitive != expected_primitive:
        raise WritebackValidationError(
            "kind_primitive",
            f"a {op.kind.value} op must use {expected_primitive.value}, got {op.primitive.value}",
            op_id=op_id,
        )

    _validate_anchor_fields(op)

    text = op.text
    token = marker_token(op_id)
    length = text_length(text)
    if length > MAX_OP_TEXT_CHARS:
        raise WritebackValidationError(
            "text_too_long", f"text is {length} chars, limit is {MAX_OP_TEXT_CHARS}", op_id=op_id
        )
    if SCRIPT_TAG_RE.search(text):
        raise WritebackValidationError("script_tag", "text must not contain '<script'", op_id=op_id)
    if DRAFT_PLACEHOLDER in text:
        raise WritebackValidationError(
            "unrendered_placeholder",
            f"final text still contains {DRAFT_PLACEHOLDER!r}",
            op_id=op_id,
        )
    if token not in text:
        raise WritebackValidationError(
            "missing_marker", f"text must contain its marker {token!r}", op_id=op_id
        )
    if not _every_marker_prefix_is_own_token(text, token):
        raise WritebackValidationError(
            "foreign_marker",
            f"text must not contain {MARKER_PREFIX!r} other than its own marker",
            op_id=op_id,
        )

    non_blank_lines = [line for line in physical_lines(text) if not is_blank_line(line)]
    if op.kind in MARKER_ONLY_KINDS:
        for line in non_blank_lines:
            if token not in line:
                raise WritebackValidationError(
                    "marker_on_every_line",
                    f"every non-blank line of a {op.kind.value} op must contain {token!r}; "
                    f"offending line: {line[:80]!r}",
                    op_id=op_id,
                )
    elif op.kind == OpKind.MERGE_BODY:
        if not non_blank_lines or token not in non_blank_lines[0]:
            raise WritebackValidationError(
                "marker_on_first_line",
                f"the first non-blank line of a merge_body op must contain {token!r}",
                op_id=op_id,
            )


def render_ops(item: ProposalItem) -> list[WritebackOp]:
    """把条目里的模板操作渲染成定稿：`{{draft}}` 换成修改稿，没有修改稿用原稿。

    每个模板最多一个占位符；用到占位符时稿子先过 `validate_draft(item.relation, ...)`；
    渲染结果逐个过 `validate_final_op`。不满足抛 `WritebackValidationError`。返回新的对象，不改 `item`。
    """
    draft = item.draft_edited if item.draft_edited is not None else item.draft
    draft_checked = False
    rendered: list[WritebackOp] = []
    for template in item.ops:
        if template.item_id != item.item_id:
            raise WritebackValidationError(
                "item_mismatch",
                f"op belongs to item {template.item_id!r}, not {item.item_id!r}",
                op_id=template.op_id,
            )
        placeholder_count = template.text.count(DRAFT_PLACEHOLDER)
        if placeholder_count > 1:
            raise WritebackValidationError(
                "placeholder_count",
                f"template contains {placeholder_count} {DRAFT_PLACEHOLDER!r}, at most 1 allowed",
                op_id=template.op_id,
            )
        text = template.text
        if placeholder_count == 1:
            if draft is None:
                raise WritebackValidationError(
                    "missing_draft",
                    f"template uses {DRAFT_PLACEHOLDER!r} but the item has no draft",
                    op_id=template.op_id,
                )
            if not draft_checked:
                validate_draft(item.relation, draft)
                draft_checked = True
            text = text.replace(DRAFT_PLACEHOLDER, draft)
        final_op = template.model_copy(update={"text": text})
        validate_final_op(final_op)
        rendered.append(final_op)
    return rendered


def _every_marker_prefix_is_own_token(text: str, token: str) -> bool:
    # 每一处 "%%ks:op_"（含相互重叠的）都必须是本操作标记串的开头；
    # 否则别的步骤会在笔记里“找到自己的编号”而误判成已经写过。
    position = text.find(MARKER_PREFIX)
    while position >= 0:
        if not text.startswith(token, position):
            return False
        position = text.find(MARKER_PREFIX, position + 1)
    return True


def _validate_anchor_fields(op: WritebackOp) -> None:
    op_id = op.op_id
    if op.primitive == OpPrimitive.INSERT_AFTER:
        if op.end_line is not None or op.end_text is not None:
            raise WritebackValidationError(
                "insert_after_fields",
                "insert_after must not carry end_line / end_text",
                op_id=op_id,
            )
        if op.line < 0:
            raise WritebackValidationError(
                "insert_after_fields", "insert_after requires line >= 0", op_id=op_id
            )
        if op.line == 0 and op.line_text != "":
            raise WritebackValidationError(
                "insert_after_fields",
                "insert_after with line = 0 requires an empty line_text",
                op_id=op_id,
            )
    elif op.primitive == OpPrimitive.REPLACE_LINES:
        if op.end_line is None or op.end_text is None:
            raise WritebackValidationError(
                "replace_lines_fields",
                "replace_lines requires end_line and end_text",
                op_id=op_id,
            )
        if not (1 <= op.line <= op.end_line):
            raise WritebackValidationError(
                "replace_lines_fields",
                f"replace_lines requires 1 <= line <= end_line, got {op.line}..{op.end_line}",
                op_id=op_id,
            )

    anchors = [("line_text", op.line, op.line_text)]
    if op.end_line is not None and op.end_text is not None:
        anchors.append(("end_text", op.end_line, op.end_text))
    for field_name, line_number, anchor_text in anchors:
        if line_number == 0:
            continue
        if "\n" in anchor_text:
            raise WritebackValidationError(
                "anchor_text", f"{field_name} must be a single line", op_id=op_id
            )
        if is_blank_line(anchor_text) or is_marker_line(anchor_text):
            raise WritebackValidationError(
                "anchor_text",
                f"{field_name} must be a logical line (not blank, not a marker line)",
                op_id=op_id,
            )
