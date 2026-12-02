from __future__ import annotations

import unittest

from app.contracts.workflow import RiskLevel
from app.contracts.writeback import (
    OpKind,
    OpPrimitive,
    OpStatus,
    ProposalItem,
    Relation,
    SectionSnapshot,
    WritebackOp,
)
from app.writeback.fingerprint import derive_op_id, fingerprint, marker_token
from app.writeback.ops import (
    MAX_DRAFT_CHARS,
    MAX_OP_TEXT_CHARS,
    WritebackValidationError,
    render_ops,
    text_length,
    validate_draft,
    validate_final_op,
)


PROPOSAL_ID = "prop_w3_ops"
ITEM_ID = "item_w3_ops_0"
NEW_NOTE = "读书/新笔记.md"
OLD_NOTE = "项目/旧笔记 v2.md"
NEW_OP = derive_op_id(PROPOSAL_ID, ITEM_ID, NEW_NOTE)
OLD_OP = derive_op_id(PROPOSAL_ID, ITEM_ID, OLD_NOTE)


def make_op(
    *,
    text: str,
    kind: OpKind = OpKind.LINK,
    primitive: OpPrimitive = OpPrimitive.INSERT_AFTER,
    op_id: str = NEW_OP,
    note_path: str = NEW_NOTE,
    line: int = 3,
    line_text: str = "新的结论 gamma。",
    end_line: int | None = None,
    end_text: str | None = None,
    item_id: str = ITEM_ID,
) -> WritebackOp:
    return WritebackOp(
        op_id=op_id,
        item_id=item_id,
        note_path=note_path,
        kind=kind,
        primitive=primitive,
        line=line,
        line_text=line_text,
        end_line=end_line,
        end_text=end_text,
        text=text,
    )


def make_item(
    *,
    relation: Relation,
    ops: list[WritebackOp],
    draft: str | None = None,
    draft_edited: str | None = None,
) -> ProposalItem:
    return ProposalItem(
        item_id=ITEM_ID,
        ordinal=0,
        relation=relation,
        risk_level=RiskLevel.MEDIUM,
        new_section=SectionSnapshot(
            note_path=NEW_NOTE, start_line=1, end_line=3, text="## 结论\n\n新的结论 gamma。\n"
        ),
        old_section=SectionSnapshot(
            note_path=OLD_NOTE, start_line=1, end_line=4, text="## 结论\n\n旧的结论 delta。\n- 依据一\n"
        ),
        ops=ops,
        draft=draft,
        draft_edited=draft_edited,
        dedup_key="dk1:test",
    )


def link_template(op_id: str, note_path: str, target: str) -> WritebackOp:
    return make_op(
        op_id=op_id,
        note_path=note_path,
        text=f"> [!info] 相关：[[{target}#结论]] —— {{{{draft}}}} {marker_token(op_id)}",
    )


class RenderOpsTests(unittest.TestCase):
    def test_link_templates_use_edited_draft_when_present(self) -> None:
        item = make_item(
            relation=Relation.LINK,
            ops=[
                link_template(NEW_OP, NEW_NOTE, "项目/旧笔记 v2"),
                link_template(OLD_OP, OLD_NOTE, "读书/新笔记"),
            ],
            draft="原稿的区别说明",
            draft_edited="用户改过的区别说明",
        )
        rendered = render_ops(item)
        self.assertEqual(len(rendered), 2)
        self.assertEqual(
            rendered[0].text,
            f"> [!info] 相关：[[项目/旧笔记 v2#结论]] —— 用户改过的区别说明 {marker_token(NEW_OP)}",
        )
        self.assertIn("用户改过的区别说明", rendered[1].text)
        self.assertEqual(rendered[1].op_id, OLD_OP)
        self.assertEqual(rendered[1].status, OpStatus.PLANNED)
        # 模板本身不变。
        self.assertIn("{{draft}}", item.ops[0].text)

    def test_falls_back_to_original_draft(self) -> None:
        item = make_item(
            relation=Relation.LINK,
            ops=[link_template(NEW_OP, NEW_NOTE, "项目/旧笔记 v2")],
            draft="原稿的区别说明",
        )
        self.assertIn("原稿的区别说明", render_ops(item)[0].text)

    def test_merge_body_draft_can_span_lines_and_template_without_placeholder_is_kept(self) -> None:
        merge_body = make_op(
            op_id=OLD_OP,
            note_path=OLD_NOTE,
            kind=OpKind.MERGE_BODY,
            primitive=OpPrimitive.REPLACE_LINES,
            line=2,
            line_text="旧的结论 delta。",
            end_line=3,
            end_text="- 依据一",
            text=f"> [!info] 已并入 [[读书/新笔记#结论]] 的内容 {marker_token(OLD_OP)}\n\n{{{{draft}}}}",
        )
        merged_marker = make_op(
            kind=OpKind.MERGED_MARKER,
            line=1,
            line_text="## 结论",
            text=f"> [!info] 这一节已合并到 [[项目/旧笔记 v2#结论]] {marker_token(NEW_OP)}",
        )
        item = make_item(
            relation=Relation.MERGE,
            ops=[merge_body, merged_marker],
            draft="合并后的第一段。\n\n- 依据一\n- 依据二",
        )
        rendered = render_ops(item)
        self.assertTrue(rendered[0].text.endswith("合并后的第一段。\n\n- 依据一\n- 依据二"))
        self.assertEqual(rendered[1].text, merged_marker.text)

    def test_missing_draft_is_rejected(self) -> None:
        item = make_item(relation=Relation.LINK, ops=[link_template(NEW_OP, NEW_NOTE, "x")])
        with self.assertRaises(WritebackValidationError) as raised:
            render_ops(item)
        self.assertEqual(raised.exception.rule, "missing_draft")

    def test_more_than_one_placeholder_is_rejected(self) -> None:
        op = make_op(text=f"> {{{{draft}}}} {{{{draft}}}} {marker_token(NEW_OP)}")
        item = make_item(relation=Relation.LINK, ops=[op], draft="说明")
        with self.assertRaises(WritebackValidationError) as raised:
            render_ops(item)
        self.assertEqual(raised.exception.rule, "placeholder_count")

    def test_draft_rules_are_applied_when_rendering(self) -> None:
        cases = {
            "draft_contains_marker": "说明 %%ks:op_0123456789ab%%",
            "draft_link_multiline": "第一行\n第二行",
        }
        for rule, draft in cases.items():
            with self.subTest(rule=rule):
                item = make_item(
                    relation=Relation.LINK,
                    ops=[link_template(NEW_OP, NEW_NOTE, "x")],
                    draft_edited=draft,
                )
                with self.assertRaises(WritebackValidationError) as raised:
                    render_ops(item)
                self.assertEqual(raised.exception.rule, rule)

    def test_rendered_ops_are_validated_as_final(self) -> None:
        # 模板漏了标记串：渲染后不满足定稿规则。
        op = make_op(text="> [!info] 相关：[[x]] —— {{draft}}")
        item = make_item(relation=Relation.LINK, ops=[op], draft="说明")
        with self.assertRaises(WritebackValidationError) as raised:
            render_ops(item)
        self.assertEqual(raised.exception.rule, "missing_marker")

    def test_op_of_another_item_is_rejected(self) -> None:
        op = link_template(NEW_OP, NEW_NOTE, "x").model_copy(update={"item_id": "item_other"})
        item = make_item(relation=Relation.LINK, ops=[op], draft="说明")
        with self.assertRaises(WritebackValidationError) as raised:
            render_ops(item)
        self.assertEqual(raised.exception.rule, "item_mismatch")


class ValidateFinalOpTests(unittest.TestCase):
    def assertRule(self, op: WritebackOp, rule: str) -> None:
        with self.assertRaises(WritebackValidationError) as raised:
            validate_final_op(op)
        self.assertEqual(raised.exception.rule, rule)
        self.assertIn(f"[{rule}]", str(raised.exception))

    def test_valid_ops_pass(self) -> None:
        token = marker_token(NEW_OP)
        valid = [
            make_op(text=f"> [!info] 相关：[[x#y]] —— 口径不同 {token}"),
            make_op(text=f"\n> [!info] 相关：[[x]] {token}\n\n", line=0, line_text=""),
            make_op(kind=OpKind.SUPERSEDE_MARKER, text=f"> [!warning] 这一节已被 [[新#结论]] 取代 {token}"),
            make_op(
                kind=OpKind.MERGED_MARKER,
                text=f"> [!info] 第一行 {token}\n> 第二行也带 {token}",
            ),
            make_op(
                kind=OpKind.MERGE_BODY,
                primitive=OpPrimitive.REPLACE_LINES,
                line=2,
                line_text="旧的结论 delta。",
                end_line=2,
                end_text="旧的结论 delta。",
                text=f"\n> [!info] 已并入 [[新#结论]] 的内容 {token}\n合并稿第一段\n\n合并稿第二段",
            ),
        ]
        for op in valid:
            with self.subTest(text=op.text[:30]):
                validate_final_op(op)

    def test_marker_only_ops_do_not_change_fingerprint(self) -> None:
        note = "# 标题\n\n新的结论 gamma。\n"
        token = marker_token(NEW_OP)
        op = make_op(text=f"\n> [!info] 相关：[[x]] —— 口径不同 {token}\n> 第二行 {token}")
        validate_final_op(op)
        self.assertEqual(fingerprint(note + op.text + "\n"), fingerprint(note))

    def test_text_must_contain_own_marker(self) -> None:
        self.assertRule(make_op(text="> [!info] 相关：[[x]]"), "missing_marker")
        self.assertRule(make_op(text=f"> 相关 {marker_token(OLD_OP)}"), "missing_marker")

    def test_marker_only_kinds_need_marker_on_every_non_blank_line(self) -> None:
        token = marker_token(NEW_OP)
        for kind in (OpKind.LINK, OpKind.SUPERSEDE_MARKER, OpKind.MERGED_MARKER):
            with self.subTest(kind=kind.value):
                self.assertRule(
                    make_op(kind=kind, text=f"> [!info] 第一行 {token}\n> 第二行没有标记"),
                    "marker_on_every_line",
                )
        # 全角空格行算空行，不要求带标记；不换行空格行不算空行。
        validate_final_op(make_op(text=f"> 行 {token}\n　\n \t"))
        self.assertRule(make_op(text=f"> 行 {token}\n "), "marker_on_every_line")

    def test_merge_body_needs_marker_on_first_non_blank_line(self) -> None:
        token = marker_token(NEW_OP)
        self.assertRule(
            make_op(
                kind=OpKind.MERGE_BODY,
                primitive=OpPrimitive.REPLACE_LINES,
                line=2,
                line_text="a",
                end_line=3,
                end_text="b",
                text=f"合并稿第一段\n> [!info] 已并入 {token}",
            ),
            "marker_on_first_line",
        )

    def test_length_limit_counts_utf16_code_units(self) -> None:
        token = marker_token(NEW_OP)
        self.assertEqual(text_length("😀"), 2)
        self.assertEqual(text_length("中a"), 2)
        prefix = "> "
        filler = MAX_OP_TEXT_CHARS - len(prefix) - len(token) - 1
        at_limit = make_op(text=f"{prefix}{'字' * filler} {token}")
        self.assertEqual(text_length(at_limit.text), MAX_OP_TEXT_CHARS)
        validate_final_op(at_limit)
        self.assertRule(make_op(text=f"{prefix}{'字' * (filler + 1)} {token}"), "text_too_long")
        # 码点数没超，UTF-16 码元数超了：按插件的算法拒绝。
        emoji_text = f"{prefix}{'😀' * (filler // 2 + 1)} {token}"
        self.assertLessEqual(len(emoji_text), MAX_OP_TEXT_CHARS)
        self.assertRule(make_op(text=emoji_text), "text_too_long")

    def test_script_tag_is_rejected(self) -> None:
        token = marker_token(NEW_OP)
        for snippet in ("<script>", "<SCRIPT src=x>", "< script", "</script>"):
            with self.subTest(snippet=snippet):
                self.assertRule(make_op(text=f"> {snippet} {token}"), "script_tag")

    def test_foreign_marker_and_leftover_placeholder_are_rejected(self) -> None:
        token = marker_token(NEW_OP)
        self.assertRule(make_op(text=f"> 行 {token} {marker_token(OLD_OP)}"), "foreign_marker")
        self.assertRule(make_op(text=f"> 行 {token} %%ks:op_xyz"), "foreign_marker")
        # 本操作标记串结尾的 %% 和后面的字拼出一个 "%%ks:op_"，也要拒绝。
        self.assertRule(make_op(text=f"> 行 {token}ks:op_zz"), "foreign_marker")
        validate_final_op(make_op(text=f"> 行 {token} 再一次 {token}"))
        self.assertRule(make_op(text=f"> {{{{draft}}}} {token}"), "unrendered_placeholder")

    def test_kind_and_primitive_must_correspond(self) -> None:
        token = marker_token(NEW_OP)
        # 只加标记的操作不能替换正文（即使字段和文本都合法）。
        for kind in (OpKind.LINK, OpKind.SUPERSEDE_MARKER, OpKind.MERGED_MARKER):
            with self.subTest(kind=kind.value):
                self.assertRule(
                    make_op(
                        kind=kind,
                        primitive=OpPrimitive.REPLACE_LINES,
                        line=2,
                        line_text="a",
                        end_line=3,
                        end_text="b",
                        text=f"> [!info] 标记 {token}",
                    ),
                    "kind_primitive",
                )
        self.assertRule(
            make_op(kind=OpKind.MERGE_BODY, primitive=OpPrimitive.INSERT_AFTER, text=f"> 已并入 {token}\n合并稿"),
            "kind_primitive",
        )
        # 渲染时同样拦下。
        bad_template = make_op(
            kind=OpKind.LINK,
            primitive=OpPrimitive.REPLACE_LINES,
            line=2,
            line_text="a",
            end_line=2,
            end_text="a",
            text=f"> 相关 {{{{draft}}}} {token}",
        )
        with self.assertRaises(WritebackValidationError) as raised:
            render_ops(make_item(relation=Relation.LINK, ops=[bad_template], draft="说明"))
        self.assertEqual(raised.exception.rule, "kind_primitive")

    def test_op_id_format(self) -> None:
        self.assertRule(make_op(op_id="op_ABC", text="> x %%ks:op_ABC%%"), "op_id_format")

    def test_insert_after_field_rules(self) -> None:
        token = marker_token(NEW_OP)
        self.assertRule(make_op(text=f"> {token}", end_line=4, end_text="x"), "insert_after_fields")
        self.assertRule(make_op(text=f"> {token}", line=0, line_text="# 标题"), "insert_after_fields")

    def test_replace_lines_field_rules(self) -> None:
        token = marker_token(NEW_OP)
        base = dict(kind=OpKind.MERGE_BODY, primitive=OpPrimitive.REPLACE_LINES, text=f"> {token}\nbody")
        self.assertRule(make_op(**base, line=2, line_text="a"), "replace_lines_fields")
        self.assertRule(
            make_op(**base, line=3, line_text="a", end_line=2, end_text="b"), "replace_lines_fields"
        )
        self.assertRule(
            make_op(**base, line=0, line_text="", end_line=2, end_text="b"), "replace_lines_fields"
        )
        self.assertRule(make_op(**base, line=2, line_text="a", end_line=3), "replace_lines_fields")

    def test_anchor_text_must_be_a_logical_line(self) -> None:
        token = marker_token(NEW_OP)
        self.assertRule(make_op(text=f"> {token}", line=2, line_text=" \t"), "anchor_text")
        self.assertRule(make_op(text=f"> {token}", line=2, line_text="a\nb"), "anchor_text")
        self.assertRule(
            make_op(text=f"> {token}", line=2, line_text="> x %%ks:op_0123456789ab%%"), "anchor_text"
        )
        self.assertRule(
            make_op(
                kind=OpKind.MERGE_BODY,
                primitive=OpPrimitive.REPLACE_LINES,
                text=f"> {token}",
                line=2,
                line_text="a",
                end_line=3,
                end_text="",
            ),
            "anchor_text",
        )


class ValidateDraftTests(unittest.TestCase):
    def assertRule(self, kind, draft: str, rule: str) -> None:
        with self.assertRaises(WritebackValidationError) as raised:
            validate_draft(kind, draft)
        self.assertEqual(raised.exception.rule, rule)

    def test_valid_drafts(self) -> None:
        validate_draft(Relation.LINK, "这两节口径不同：一个按月，一个按季度。")
        validate_draft(Relation.MERGE, "第一段\n\n第二段\r\n- 列表")
        validate_draft(OpKind.MERGE_BODY, "第一段\n第二段")
        validate_draft("supersede", "")
        validate_draft(Relation.LINK, "字" * MAX_DRAFT_CHARS)

    def test_marker_prefix_is_rejected_even_without_full_marker(self) -> None:
        for draft in ("%%ks:op_", "说明 %%ks:op_0123456789ab%%", "x%%ks:op_zz"):
            with self.subTest(draft=draft):
                self.assertRule(Relation.MERGE, draft, "draft_contains_marker")

    def test_link_draft_must_be_single_line(self) -> None:
        for kind in (Relation.LINK, OpKind.LINK, "link"):
            for draft in ("第一行\n第二行", "第一行\r第二行", "结尾换行\n"):
                with self.subTest(kind=kind, draft=draft):
                    self.assertRule(kind, draft, "draft_link_multiline")

    def test_length_placeholder_and_script(self) -> None:
        self.assertRule(Relation.MERGE, "字" * (MAX_DRAFT_CHARS + 1), "draft_too_long")
        self.assertRule(Relation.MERGE, "😀" * (MAX_DRAFT_CHARS // 2 + 1), "draft_too_long")
        self.assertRule(Relation.MERGE, "保留 {{draft}}", "draft_contains_placeholder")
        self.assertRule(Relation.MERGE, "<Script>alert(1)</Script>", "draft_script_tag")


if __name__ == "__main__":
    unittest.main()
