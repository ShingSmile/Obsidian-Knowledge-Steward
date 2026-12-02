"""W6a：关系 → 补丁的编译（纯 Python）。用例名里的数字是 W6a 卡“任务方案与取舍”的规则编号。

笔记全部是编造的。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest

from app.contracts.workflow import RiskLevel
from app.contracts.writeback import (
    ItemEvidence,
    ItemStatus,
    NoteRole,
    OpKind,
    OpPrimitive,
    ProposalStatus,
    Relation,
)
from app.indexing.parser import parse_markdown_note
from app.indexing.store import connect_sqlite, initialize_index_db
from app.writeback.compile import (
    BLOCKING_DEDUP_STATUSES,
    JudgedPair,
    SectionInput,
    _NoteView,
    build_merge_draft,
    build_relation_proposal,
    filter_new_pairs,
    item_id_for,
    pair_dedup_key,
)
from app.writeback.fingerprint import dedup_key, derive_op_id, fingerprint, marker_token
from app.writeback.ops import render_ops
from app.writeback.store import load_relation_proposal, save_relation_proposal, update_item


T0 = datetime(2026, 12, 1, 9, 30, tzinfo=timezone.utc)
PROPOSAL_ID = "prop_w6a"
NEW = "收件箱/新笔记.md"
OLD = "项目/指标.md"
OLD_B = "流程/发布.md"
FOREIGN_MARKER = "%%ks:op_0123456789ab%%"

NEW_TEXT = (
    "# 新笔记\n"
    "\n"
    "## 指标口径\n"
    "\n"
    "本周把留存的口径改成按自然周统计。\n"
    "旧口径按滚动 7 天。\n"
    "\n"
    "## 发布流程\n"
    "\n"
    "发布前先在预发环境跑一遍冒烟测试。\n"
    "\n"
    "需要两个人复核变更单。\n"
    "\n"
    "## 结论\n"
    "\n"
    "所有数据看板统一用新口径。\n"
)
OLD_TEXT = (
    "# 指标\n"
    "\n"
    "## 留存口径\n"
    "\n"
    "留存按滚动 7 天计算。\n"
    "每周一更新。\n"
    "\n"
    "## 看板\n"
    "\n"
    "看板用旧口径。\n"
)
OLD_B_TEXT = (
    "# 发布\n"
    "\n"
    "## 发布检查\n"
    "\n"
    "发布前先在预发环境跑一遍冒烟测试。\n"
    "\n"
    "## 回滚\n"
    "回滚按手册执行。\n"
)

NEW_METRIC = SectionInput(NEW, "## 指标口径\n\n本周把留存的口径改成按自然周统计。\n旧口径按滚动 7 天。", "新笔记 > 指标口径", "s_new_1", 3, 6)
NEW_RELEASE = SectionInput(NEW, "## 发布流程\n\n发布前先在预发环境跑一遍冒烟测试。\n\n需要两个人复核变更单。", "新笔记 > 发布流程", "s_new_2", 8, 12)
NEW_CONCLUSION = SectionInput(NEW, "## 结论\n\n所有数据看板统一用新口径。", "新笔记 > 结论", "s_new_3", 14, 16)
OLD_RETENTION = SectionInput(OLD, "## 留存口径\n\n留存按滚动 7 天计算。\n每周一更新。", "指标 > 留存口径", "s_old_1", 3, 6)
OLD_BOARD = SectionInput(OLD, "## 看板\n\n看板用旧口径。", "指标 > 看板", "s_old_2", 8, 10)
OLD_CHECK = SectionInput(OLD_B, "## 发布检查\n\n发布前先在预发环境跑一遍冒烟测试。", "发布 > 发布检查", "s_old_3", 3, 5)

TEXTS = {NEW: NEW_TEXT, OLD: OLD_TEXT, OLD_B: OLD_B_TEXT}


def compile_pairs(pairs, texts=None, *, new_note_path: str = NEW, proposal_id: str = PROPOSAL_ID, **kwargs):
    return build_relation_proposal(
        proposal_id=proposal_id,
        new_note_path=new_note_path,
        note_texts=TEXTS if texts is None else texts,
        pairs=pairs,
        created_at=kwargs.pop("created_at", T0),
        **kwargs,
    )


def only_item(pairs, texts=None, **kwargs):
    proposal = compile_pairs(pairs, texts, **kwargs)
    assert len(proposal.items) == 1
    return proposal.items[0]


def sec(path: str, text: str, heading_path: str | None = None, start_line: int = 0) -> SectionInput:
    return SectionInput(note_path=path, text=text, heading_path=heading_path, start_line=start_line)


def ops_by_note(item):
    return {op.note_path: op for op in item.ops}


class ItemRulesTests(unittest.TestCase):
    def test_1_1_items_follow_pairs_order_with_derived_ids(self) -> None:
        pairs = [
            JudgedPair(Relation.SUPERSEDE, NEW_CONCLUSION, OLD_BOARD),
            JudgedPair("none", NEW_METRIC, OLD_BOARD),
            JudgedPair(Relation.LINK, NEW_METRIC, OLD_RETENTION),
        ]
        proposal = compile_pairs(pairs)
        self.assertEqual([item.ordinal for item in proposal.items], [0, 1, 2])
        self.assertEqual(
            [item.item_id for item in proposal.items],
            ["prop_w6a_i000", "prop_w6a_i001", "prop_w6a_i002"],
        )
        self.assertEqual(item_id_for("p", 12), "p_i012")
        self.assertEqual(
            [item.relation for item in proposal.items], [Relation.SUPERSEDE, Relation.NONE, Relation.LINK]
        )

    def test_1_2_none_is_recorded_without_ops_or_draft(self) -> None:
        evidence = [ItemEvidence(side=NoteRole.NEW, quote="按自然周统计", verified=True)]
        item = only_item(
            [JudgedPair(Relation.NONE, NEW_METRIC, OLD_BOARD, confidence=0.4, reason="谈的不是一件事", evidence=evidence)]
        )
        self.assertEqual(item.status, ItemStatus.RECORDED)
        self.assertIsNone(item.status_detail)
        self.assertEqual(item.ops, [])
        self.assertIsNone(item.draft)
        self.assertEqual(item.new_section.text, NEW_METRIC.text)
        self.assertEqual(item.old_section.text, OLD_BOARD.text)
        self.assertEqual(item.old_section.section_id, "s_old_2")
        self.assertEqual(item.dedup_key, dedup_key("none", NEW, NEW_METRIC.text, OLD, OLD_BOARD.text))
        self.assertEqual(item.reason, "谈的不是一件事")
        self.assertEqual(item.evidence, evidence)
        # 不动的条目即使笔记缺了也照样记录（不需要定位）。
        recorded = only_item([JudgedPair(Relation.NONE, NEW_METRIC, OLD_BOARD)], {NEW: NEW_TEXT})
        self.assertEqual(recorded.status, ItemStatus.RECORDED)

    def test_1_3_sections_in_the_same_note_fail(self) -> None:
        other_new = sec(NEW, "## 结论\n\n所有数据看板统一用新口径。", "新笔记 > 结论")
        item = only_item([JudgedPair(Relation.LINK, NEW_METRIC, other_new)])
        self.assertEqual(item.status, ItemStatus.FAILED)
        self.assertEqual(item.status_detail, "same_note")
        self.assertEqual(item.ops, [])

    def test_1_4_missing_note_fails_items_that_touch_it(self) -> None:
        pairs = [
            JudgedPair(Relation.LINK, NEW_METRIC, OLD_RETENTION),
            JudgedPair(Relation.MERGE, NEW_RELEASE, OLD_CHECK),
        ]
        proposal = compile_pairs(pairs, {NEW: NEW_TEXT, OLD: OLD_TEXT})
        self.assertEqual(proposal.items[0].status, ItemStatus.PENDING)
        self.assertEqual(proposal.items[1].status, ItemStatus.FAILED)
        self.assertEqual(proposal.items[1].status_detail, "note_missing")
        self.assertEqual(proposal.items[1].ops, [])

        # 新笔记缺了：所有要动笔的条目都 note_missing；提案没有待审条目，新笔记也算不出指纹，不列。
        missing_new = compile_pairs(pairs, {OLD: OLD_TEXT, OLD_B: OLD_B_TEXT})
        self.assertEqual([item.status_detail for item in missing_new.items], ["note_missing", "note_missing"])
        self.assertEqual(missing_new.notes, [])
        self.assertEqual(missing_new.status, ProposalStatus.DONE)

    def test_1_5_failed_items_carry_no_ops_and_no_draft(self) -> None:
        missing = sec(OLD, "## 不存在的一节\n\n这段话不在笔记里。")
        proposal = compile_pairs(
            [
                JudgedPair(Relation.MERGE, NEW_RELEASE, missing),
                JudgedPair(Relation.LINK, NEW_METRIC, missing, reason="有关"),
            ]
        )
        for item in proposal.items:
            with self.subTest(item=item.item_id):
                self.assertEqual(item.status, ItemStatus.FAILED)
                self.assertEqual(item.status_detail, "locate_failed:old")
                self.assertEqual(item.ops, [])
                self.assertIsNone(item.draft)
                # 原文和去重指纹照常存，只展示。
                self.assertEqual(item.old_section.text, missing.text)
                self.assertTrue(item.dedup_key.startswith("dk1:"))

    def test_1_6_risk_level_and_judgement_fields(self) -> None:
        evidence = [
            ItemEvidence(side=NoteRole.NEW, quote="按自然周统计", verified=True),
            {"side": "old", "quote": "滚动 7 天", "verified": False, "note": "旧口径"},
        ]
        proposal = compile_pairs(
            [
                JudgedPair(Relation.MERGE, NEW_RELEASE, OLD_CHECK, confidence=0.91, reason="重复", evidence=evidence),
                JudgedPair(Relation.SUPERSEDE, NEW_CONCLUSION, OLD_BOARD, confidence=0.8),
                JudgedPair(Relation.LINK, NEW_METRIC, OLD_RETENTION),
                JudgedPair(Relation.NONE, NEW_METRIC, OLD_BOARD),
            ]
        )
        self.assertEqual(
            [item.risk_level for item in proposal.items],
            [RiskLevel.HIGH, RiskLevel.HIGH, RiskLevel.LOW, RiskLevel.LOW],
        )
        merge = proposal.items[0]
        self.assertEqual(merge.confidence, 0.91)
        self.assertEqual(merge.reason, "重复")
        self.assertEqual(merge.evidence[0], evidence[0])
        self.assertEqual(merge.evidence[1], ItemEvidence(side=NoteRole.OLD, quote="滚动 7 天", verified=False, note="旧口径"))
        self.assertIsNone(proposal.items[2].confidence)
        # 编译失败的条目风险也按关系定。
        failed = only_item([JudgedPair(Relation.MERGE, NEW_RELEASE, OLD_CHECK)], {NEW: NEW_TEXT})
        self.assertEqual((failed.status, failed.risk_level), (ItemStatus.FAILED, RiskLevel.HIGH))

    def test_1_7_dedup_key_uses_relation_paths_and_section_texts(self) -> None:
        pair = JudgedPair(Relation.LINK, NEW_METRIC, OLD_RETENTION)
        item = only_item([pair])
        expected = dedup_key(Relation.LINK, NEW, NEW_METRIC.text, OLD, OLD_RETENTION.text)
        self.assertEqual(item.dedup_key, expected)
        self.assertEqual(pair_dedup_key(pair), expected)
        # 关系不同，指纹不同；章节只差空行，指纹相同（同一套规范化）。
        self.assertNotEqual(pair_dedup_key(JudgedPair(Relation.MERGE, NEW_METRIC, OLD_RETENTION)), expected)
        respaced = sec(OLD, "## 留存口径\n留存按滚动 7 天计算。\n\n\n每周一更新。\n")
        self.assertEqual(pair_dedup_key(JudgedPair(Relation.LINK, NEW_METRIC, respaced)), expected)

    def test_1_8_notes_list_new_note_and_old_notes_with_pending_items(self) -> None:
        other = "其他/别的.md"
        texts = {**TEXTS, other: "## 别的\n\n无关内容。\n"}
        proposal = compile_pairs(
            [
                JudgedPair(Relation.SUPERSEDE, NEW_CONCLUSION, OLD_BOARD),
                JudgedPair(Relation.NONE, NEW_METRIC, sec(other, "## 别的\n\n无关内容。")),
                JudgedPair(Relation.LINK, NEW_METRIC, sec(OLD_B, "## 不存在\n\n找不到。")),
                JudgedPair(Relation.LINK, NEW_METRIC, OLD_RETENTION),
            ],
            texts,
        )
        self.assertEqual(
            [(note.note_path, note.role) for note in proposal.notes],
            [(NEW, NoteRole.NEW), (OLD, NoteRole.OLD)],
        )
        self.assertEqual(proposal.notes[0].base_fingerprint, fingerprint(NEW_TEXT))
        self.assertEqual(proposal.notes[1].base_fingerprint, fingerprint(OLD_TEXT))
        # 只有取代（新笔记上没有操作）也列出新笔记。
        supersede_only = compile_pairs([JudgedPair(Relation.SUPERSEDE, NEW_CONCLUSION, OLD_BOARD)])
        self.assertEqual([note.role for note in supersede_only.notes], [NoteRole.NEW, NoteRole.OLD])

    def test_1_9_proposal_status_pending_or_done(self) -> None:
        pending = compile_pairs([JudgedPair(Relation.LINK, NEW_METRIC, OLD_RETENTION)])
        self.assertEqual(pending.status, ProposalStatus.PENDING)
        self.assertIsNone(pending.finished_at)
        self.assertEqual(pending.created_at, T0)

        done = compile_pairs(
            [
                JudgedPair(Relation.NONE, NEW_METRIC, OLD_RETENTION),
                JudgedPair(Relation.LINK, NEW_METRIC, OLD_RETENTION),
            ],
            {NEW: NEW_TEXT},
            summary="手写摘要",
            analysis_run_id="run_1",
        )
        self.assertEqual(done.status, ProposalStatus.DONE)
        self.assertEqual(done.finished_at, T0)
        self.assertEqual(done.summary, "手写摘要")
        self.assertEqual(done.analysis_run_id, "run_1")
        self.assertEqual(compile_pairs([]).status, ProposalStatus.DONE)

    def test_default_summary_counts_items(self) -> None:
        proposal = compile_pairs(
            [
                JudgedPair(Relation.LINK, NEW_METRIC, OLD_RETENTION),
                JudgedPair(Relation.NONE, NEW_METRIC, OLD_BOARD),
                JudgedPair(Relation.LINK, NEW_METRIC, NEW_CONCLUSION),
            ]
        )
        self.assertEqual(proposal.summary, f"{NEW}：待审 1 条，不动 1 条，无法自动修改 1 条")

    def test_new_section_outside_the_new_note_fails(self) -> None:
        item = only_item([JudgedPair(Relation.LINK, OLD_RETENTION, OLD_CHECK)])
        self.assertEqual((item.status, item.status_detail), (ItemStatus.FAILED, "new_note_mismatch"))

    def test_same_input_gives_same_output(self) -> None:
        pairs = [
            JudgedPair(Relation.LINK, NEW_METRIC, OLD_RETENTION, reason="口径不同"),
            JudgedPair(Relation.MERGE, NEW_RELEASE, OLD_CHECK),
            JudgedPair(Relation.SUPERSEDE, NEW_CONCLUSION, OLD_BOARD),
        ]
        first = compile_pairs(pairs)
        second = compile_pairs(list(pairs), dict(TEXTS))
        self.assertEqual(first.model_dump(mode="json"), second.model_dump(mode="json"))

    def test_proposal_survives_store_round_trip(self) -> None:
        proposal = compile_pairs(
            [
                JudgedPair(Relation.LINK, NEW_METRIC, OLD_RETENTION, reason="口径不同"),
                JudgedPair(Relation.MERGE, NEW_RELEASE, OLD_CHECK),
                JudgedPair(Relation.NONE, NEW_METRIC, OLD_BOARD),
            ]
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "steward.sqlite3"
            initialize_index_db(db_path)
            connection = connect_sqlite(db_path)
            try:
                with connection:
                    save_relation_proposal(connection, proposal=proposal, thread_id="job_w6a")
                self.assertEqual(load_relation_proposal(connection, PROPOSAL_ID), proposal)
            finally:
                connection.close()


class LocateTests(unittest.TestCase):
    def test_2_1_lines_are_compared_after_stripping_whitespace(self) -> None:
        note = "## 小节\n\n  缩进的一行  \n\t第二行\n\n\n第三行\n"
        texts = {NEW: NEW_TEXT, OLD: note}
        # 章节正文的空行数量、缩进都和原文不同（解析器会把段落重新拼起来）。
        old = sec(OLD, "## 小节\n缩进的一行\n\n第二行\n第三行", "小节")
        item = only_item([JudgedPair(Relation.LINK, NEW_METRIC, old)], texts)
        self.assertEqual(item.status, ItemStatus.PENDING)
        self.assertEqual(ops_by_note(item)[OLD].line, 4)

    def test_2_2_section_not_found_or_empty_fails(self) -> None:
        cases = [
            (JudgedPair(Relation.LINK, sec(NEW, "## 指标口径\n\n这一句改过了。"), OLD_RETENTION), "locate_failed:new"),
            (JudgedPair(Relation.LINK, NEW_METRIC, sec(OLD, "## 留存口径\n\n留存按滚动 30 天计算。")), "locate_failed:old"),
            (JudgedPair(Relation.LINK, sec(NEW, "\n \n"), OLD_RETENTION), "locate_failed:new"),
            # 只有标记行的“章节”没有逻辑行。
            (JudgedPair(Relation.LINK, NEW_METRIC, sec(OLD, f"> 旧标记 {FOREIGN_MARKER}")), "locate_failed:old"),
            # 顺序不对也不算（要连续的一段）。
            (JudgedPair(Relation.LINK, NEW_METRIC, sec(OLD, "每周一更新。\n留存按滚动 7 天计算。")), "locate_failed:old"),
        ]
        for pair, detail in cases:
            with self.subTest(detail=detail, text=pair.old_section.text[:10]):
                item = only_item([pair])
                self.assertEqual((item.status, item.status_detail), (ItemStatus.FAILED, detail))

    def test_2_3_multiple_matches_pick_the_one_nearest_start_line(self) -> None:
        note = "## 周报\n\n同一段话。\n\n## 月报\n\n同一段话。\n\n## 季报\n\n同一段话。\n"
        texts = {NEW: NEW_TEXT, OLD: note}
        for start_line, expected_line in ((3, 2), (6, 4), (12, 6), (1, 2)):
            with self.subTest(start_line=start_line):
                item = only_item([JudgedPair(Relation.LINK, NEW_METRIC, sec(OLD, "同一段话。", start_line=start_line))], texts)
                self.assertEqual(ops_by_note(item)[OLD].line, expected_line)
        # 物理行 3 和 7 离 5 一样近：不猜。
        tie = only_item([JudgedPair(Relation.LINK, NEW_METRIC, sec(OLD, "同一段话。", start_line=5))], texts)
        self.assertEqual((tie.status, tie.status_detail), (ItemStatus.FAILED, "locate_failed:old"))

    def test_6_5_4_multiple_matches_without_line_hint_fail(self) -> None:
        note = "## 周报\n\n同一段话。\n\n## 月报\n\n同一段话。\n"
        texts = {NEW: NEW_TEXT, OLD: note}
        for start_line in (0, -3):
            with self.subTest(start_line=start_line):
                item = only_item([JudgedPair(Relation.LINK, NEW_METRIC, sec(OLD, "同一段话。", start_line=start_line))], texts)
                self.assertEqual((item.status, item.status_detail), (ItemStatus.FAILED, "locate_failed:old"))
        # 只有一处时不需要行号。
        unique = only_item([JudgedPair(Relation.LINK, NEW_METRIC, sec(OLD, "## 月报\n\n同一段话。"))], texts)
        self.assertEqual((unique.status, ops_by_note(unique)[OLD].line), (ItemStatus.PENDING, 4))

    def test_2_4_own_heading_detection(self) -> None:
        # heading_path 为空：第一个逻辑行是标题行就算自己的标题（6.5.1 第二种情况）；标题行的判定照 2.4。
        def supersede_line(old_note: str, old_text: str) -> tuple[int, str]:
            item = only_item(
                [JudgedPair(Relation.SUPERSEDE, NEW_CONCLUSION, sec(OLD, old_text))], {NEW: NEW_TEXT, OLD: old_note}
            )
            self.assertEqual(item.status, ItemStatus.PENDING, item.status_detail)
            op = item.ops[0]
            return op.line, op.line_text

        # 最多 3 个空格缩进的是标题：标记插在标题行之后。
        self.assertEqual(supersede_line("前言。\n\n   ### 小节 ##\n正文。\n", "   ### 小节 ##\n正文。"), (2, "   ### 小节 ##"))
        self.assertEqual(supersede_line("前言。\n\n#\t制表符\n正文。\n", "#\t制表符\n正文。"), (2, "#\t制表符"))
        # 不是标题：4 个空格、#后面直接跟字、7 个 #。标记插在这段内容第一行的上方（前一个逻辑行之后）。
        for first_line in ("    ## 代码缩进", "#标签", "####### 七个井号"):
            with self.subTest(first_line=first_line):
                self.assertEqual(supersede_line(f"前言。\n\n{first_line}\n正文。\n", f"{first_line}\n正文。"), (1, "前言。"))
        # 代码围栏里的 # 行不是标题。
        fenced = "前言。\n```\n# 注释\n```\n"
        item = only_item([JudgedPair(Relation.SUPERSEDE, NEW_CONCLUSION, sec(OLD, "# 注释\n```"))], {NEW: NEW_TEXT, OLD: fenced})
        self.assertEqual((item.status, item.status_detail), (ItemStatus.FAILED, "no_safe_position"))

    def test_2_4_heading_text_strips_hashes_and_whitespace(self) -> None:
        note = "## 小节 ##  \n正文。\n"
        item = only_item(
            [JudgedPair(Relation.SUPERSEDE, sec(NEW, "## 结论\n\n所有数据看板统一用新口径。", "新笔记 > 结论"), sec(OLD, "## 小节 ##\n正文。"))],
            {NEW: NEW_TEXT, OLD: note},
        )
        self.assertIn("[[收件箱/新笔记#结论]]", item.ops[0].text)
        # heading_path 用解析器的写法（不去结尾的 #）或规则 2.4 的写法都对得上；链接里用 2.4 的写法。
        for heading_path in ("小节 ##", "指标 > 小节"):
            with self.subTest(heading_path=heading_path):
                link = only_item(
                    [JudgedPair(Relation.LINK, NEW_METRIC, sec(OLD, "## 小节 ##\n正文。", heading_path))], {NEW: NEW_TEXT, OLD: note}
                )
                self.assertIn("[[项目/指标#小节]]", ops_by_note(link)[NEW].text)

    def test_2_5_anchor_text_comes_from_the_note(self) -> None:
        note = "## 小节   \n\n   正文第一行。  \n正文第二行。\t\n"
        texts = {NEW: NEW_TEXT, OLD: note}
        old = sec(OLD, "## 小节\n正文第一行。\n正文第二行。")
        link = only_item([JudgedPair(Relation.LINK, NEW_METRIC, old)], texts)
        self.assertEqual(ops_by_note(link)[OLD].line_text, "正文第二行。\t")
        merge = only_item([JudgedPair(Relation.MERGE, NEW_RELEASE, old)], texts)
        body = ops_by_note(merge)[OLD]
        self.assertEqual((body.line, body.line_text, body.end_line, body.end_text), (2, "   正文第一行。  ", 3, "正文第二行。\t"))
        supersede = only_item([JudgedPair(Relation.SUPERSEDE, NEW_CONCLUSION, old)], texts)
        self.assertEqual(supersede.ops[0].line_text, "## 小节   ")

    def test_existing_marker_lines_do_not_shift_logical_lines(self) -> None:
        note = (
            "## 留存口径\n"
            f"> [!info] 相关：[[别处]] —— 旧的 {FOREIGN_MARKER}\n"
            "\n"
            "留存按滚动 7 天计算。\n"
            "每周一更新。\n"
            f"> [!warning] 别的标记 {FOREIGN_MARKER.replace('0123', '4567')}\n"
        )
        # 解析器给的章节正文里也带着这些标记行：定位时不算它们。
        old = sec(OLD, note.strip())
        item = only_item([JudgedPair(Relation.LINK, NEW_METRIC, old)], {NEW: NEW_TEXT, OLD: note})
        op = ops_by_note(item)[OLD]
        self.assertEqual((op.line, op.line_text), (3, "每周一更新。"))

    def test_6_5_1_own_heading_after_a_prefix_from_the_real_parser(self) -> None:
        # 真实解析器：一级标题和导语被拼到第一个二级章节前面，heading_path 是二级标题的路径。
        # 第一节写够 300 字，免得解析器把它和下一节并成一个。
        body = "留存按滚动 7 天计算。" * 40
        note = f"# 指标\n\n导语：记录口径。\n\n## 留存口径\n\n{body}\n\n## 看板\n\n看板的说明。\n"
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "指标.md"
            path.write_text(note, encoding="utf-8")
            sections = parse_markdown_note(path).sections_v2
        first = sections[0]
        self.assertTrue(first.text.startswith("# 指标\n\n导语"))
        self.assertEqual(first.heading_path, "指标 > 留存口径")
        old = SectionInput(OLD, first.text, first.heading_path, first.section_id, first.start_line, first.end_line)
        texts = {NEW: NEW_TEXT, OLD: note}
        # 自己的标题是逻辑行 3（## 留存口径），前缀是逻辑行 1–2。
        supersede = only_item([JudgedPair(Relation.SUPERSEDE, NEW_CONCLUSION, old)], texts)
        self.assertEqual((supersede.ops[0].line, supersede.ops[0].line_text), (3, "## 留存口径"))
        link = only_item([JudgedPair(Relation.LINK, NEW_METRIC, old)], texts)
        self.assertEqual((ops_by_note(link)[OLD].line, ops_by_note(link)[OLD].line_text), (4, body))
        self.assertIn("[[项目/指标#留存口径]]", ops_by_note(link)[NEW].text)
        merge = only_item([JudgedPair(Relation.MERGE, NEW_RELEASE, old)], texts)
        merge_body = ops_by_note(merge)[OLD]
        self.assertEqual((merge_body.line, merge_body.end_line), (4, 4))
        self.assertTrue(merge.draft.startswith(body))
        self.assertNotIn("导语", merge.draft)

        # 新笔记一侧同样：“已合并到”写在自己的标题下，前缀不进合并稿。
        new_note = "# 新笔记\n\n新笔记的导语。\n\n## 发布流程\n\n需要两个人复核变更单。\n"
        new = sec(NEW, new_note.strip(), "新笔记 > 发布流程", start_line=1)
        merge = only_item([JudgedPair(Relation.MERGE, new, OLD_CHECK)], {NEW: new_note, OLD_B: OLD_B_TEXT})
        merged_marker = ops_by_note(merge)[NEW]
        self.assertEqual((merged_marker.line, merged_marker.line_text), (3, "## 发布流程"))
        self.assertNotIn("导语", merge.draft)
        self.assertTrue(merge.draft.endswith("以下并入自 [[收件箱/新笔记#发布流程]]：\n\n需要两个人复核变更单。"))

    def test_6_5_1_heading_path_matching_rules(self) -> None:
        def own_heading_line(note: str, text: str, heading_path: str | None) -> tuple[int, str]:
            item = only_item([JudgedPair(Relation.SUPERSEDE, NEW_CONCLUSION, sec(OLD, text, heading_path))], {NEW: NEW_TEXT, OLD: note})
            self.assertEqual(item.status, ItemStatus.PENDING, item.status_detail)
            return item.ops[0].line, item.ops[0].line_text

        merged = "# 合集\n\n## 甲\n\n甲很短。\n\n## 乙\n\n乙也短。\n"
        # 并成一个的小章节：heading_path 是第一个小标题的；== 和 “以 ' > t' 结尾” 都算。
        self.assertEqual(own_heading_line(merged, merged.strip(), "合集 > 甲"), (2, "## 甲"))
        self.assertEqual(own_heading_line(merged, merged.strip(), "甲"), (2, "## 甲"))
        self.assertEqual(own_heading_line(merged, merged.strip(), "合集 > 乙"), (4, "## 乙"))
        # 只是末尾几个字相同不算（要有 " > " 隔开）。
        self.assertEqual(own_heading_line("前言。\n\n## 甲\n正文。\n", "## 甲\n正文。", "乙甲"), (1, "前言。"))
        # 代码围栏里的同名行不算，往后找真正的标题。
        fenced = "前言。\n\n```\n## 甲\n```\n## 甲\n正文。\n"
        self.assertEqual(own_heading_line(fenced, "```\n## 甲\n```\n## 甲\n正文。", "甲"), (5, "## 甲"))
        # 找不到（比如伪章节的后半段以五级标题开头）：没有自己的标题，标记写在这段第一行的上方。
        pseudo = "## 长章节\n\n第一段。\n\n##### 小注\n\n第二段。\n"
        self.assertEqual(own_heading_line(pseudo, "##### 小注\n\n第二段。", "长章节"), (2, "第一段。"))
        link = only_item([JudgedPair(Relation.LINK, NEW_METRIC, sec(OLD, "##### 小注\n\n第二段。", "长章节"))], {NEW: NEW_TEXT, OLD: pseudo})
        self.assertIn("相关：[[项目/指标]]{{draft}} ", ops_by_note(link)[NEW].text)
        # heading_path 为空（只有一级标题的笔记）：第一行的标题算自己的标题，但链接只指到笔记。
        only_h1 = "# 唯一标题\n\n第一段。\n"
        for empty in (None, ""):
            with self.subTest(heading_path=empty):
                self.assertEqual(own_heading_line(only_h1, only_h1.strip(), empty), (1, "# 唯一标题"))
                link = only_item([JudgedPair(Relation.LINK, NEW_METRIC, sec(OLD, only_h1.strip(), empty))], {NEW: NEW_TEXT, OLD: only_h1})
                self.assertIn("相关：[[项目/指标]]{{draft}} ", ops_by_note(link)[NEW].text)
        # 不再有 heading_mismatch：对不上的 heading_path 只是“没有自己的标题”。
        item = only_item([JudgedPair(Relation.LINK, NEW_METRIC, sec(OLD, "## 甲\n正文。", "完全不同"))], {NEW: NEW_TEXT, OLD: "## 甲\n正文。\n"})
        self.assertEqual(item.status, ItemStatus.PENDING)


class SafePositionTests(unittest.TestCase):
    def test_3_1_fence_detection_matches_the_executor_rules(self) -> None:
        # 每一例：笔记、插入点（逻辑行号）→ 是否安全。注释写的是执行器的哪条规则。
        cases = [
            # 开头允许缩进、引用块前缀、列表标记；没闭合就一直算到文件尾。
            ("a\n  ```py\nb\n", 1, True),
            ("a\n  ```py\nb\n", 2, False),
            ("a\n> ```\n> b\n> ```\nc\n", 3, False),
            ("a\n> ```\n> b\n> ```\nc\n", 4, True),
            ("a\n- ```\n  b\n  ```\nc\n", 3, False),
            ("a\n12) ~~~\nb\n~~~\nc\n", 3, False),
            ("a\n12) ~~~\nb\n~~~\nc\n", 4, True),
            # 配对按“同一种符号、长度不短于开头”。
            ("````\nb\n```\nc\n````\nd\n", 3, False),
            ("````\nb\n`````\nc\n", 3, True),
            ("```\nb\n~~~\nc\n", 3, False),
            # 反引号围栏的 info string 里有反引号：不是围栏。
            ("```js`x\nb\n", 2, True),
            # 波浪线围栏的 info string 可以有反引号。
            ("~~~ a`b\nc\n", 2, False),
            # 结尾行后面只能有空白。
            ("```\nb\n``` x\nc\n", 3, False),
        ]
        for note, line, safe in cases:
            with self.subTest(note=note, line=line):
                self.assertEqual(_NoteView(note).insert_is_safe(line), safe)

    def test_3_1_properties_detection_matches_the_executor_rules(self) -> None:
        # 开头允许 "---" 后面有空格，结尾只认正好 "---"；没闭合时所有位置都不安全。
        note = "---   \ntitle: x\n--- \nmore: y\n---\n\n正文。\n"
        view = _NoteView(note)
        self.assertEqual([view.insert_is_safe(line) for line in range(0, 7)], [False, False, False, False, False, True, True])
        unclosed = _NoteView("---\ntitle: x\n\n正文。\n")
        self.assertEqual([unclosed.insert_is_safe(line) for line in range(0, 4)], [False] * 4)
        # 开头前面有空行、标记行也认（执行器看第一个逻辑行）。
        leading = _NoteView(f"\n> {FOREIGN_MARKER}\n---\na: 1\n---\n正文。\n")
        self.assertEqual([leading.insert_is_safe(line) for line in range(0, 5)], [False, False, False, True, True])
        # 属性区里的 ``` 不开围栏（围栏从属性区之后开始算）。
        fm_fence = _NoteView("---\nx: ```\n---\n正文。\n")
        self.assertTrue(fm_fence.insert_is_safe(3))

    def test_3_1_insertion_after_trailing_marker_lines_is_checked_too(self) -> None:
        # 执行器的插入点会挪到紧跟的标记行之后；那个标记行要是开了围栏，插入点就在围栏里。
        note = f"正文。\n```{FOREIGN_MARKER}\n后面。\n"
        self.assertFalse(_NoteView(note).insert_is_safe(1))

    def test_3_2_insert_inside_fence_or_properties_has_no_safe_position(self) -> None:
        unclosed = "## 小节\n\n正文。\n\n```python\nprint(1)\n"
        item = only_item([JudgedPair(Relation.LINK, NEW_METRIC, sec(OLD, unclosed.strip()))], {NEW: NEW_TEXT, OLD: unclosed})
        self.assertEqual((item.status, item.status_detail, item.ops), (ItemStatus.FAILED, "no_safe_position", []))
        # 属性区没闭合：执行器认为整篇都不安全（起点也不挪，没有“结尾”可挪）。
        unclosed_props = "---\ntitle: 指标\n--- \n\n## 小节\n正文。\n"
        in_props = sec(OLD, "## 小节\n正文。")
        for relation in (Relation.LINK, Relation.SUPERSEDE):
            with self.subTest(relation=relation.value):
                item = only_item([JudgedPair(relation, NEW_CONCLUSION, in_props)], {NEW: NEW_TEXT, OLD: unclosed_props})
                self.assertEqual(item.status_detail, "no_safe_position")

    def test_3_3_replace_range_must_avoid_properties_and_partial_fences(self) -> None:
        # 范围里有属性区的行：只会在属性区没闭合时出现（闭合的会按 6.5.3 挪开起点）。
        unclosed_props = "---\ntitle: 指标\n开头的一段。\n\n## 小节\n正文。\n"
        whole = sec(OLD, "---\ntitle: 指标\n开头的一段。")
        item = only_item([JudgedPair(Relation.MERGE, NEW_RELEASE, whole)], {NEW: NEW_TEXT, OLD: unclosed_props})
        self.assertEqual(item.status_detail, "no_safe_position")
        # 正文范围结尾落在围栏中间（解析器把围栏里的 "# 注释" 当成了下一节的标题）。
        split_fence = "## 脚本\n说明。\n```bash\necho 1\n# 注释\necho 2\n```\n"
        partial = sec(OLD, "## 脚本\n说明。\n```bash\necho 1")
        item = only_item([JudgedPair(Relation.MERGE, NEW_RELEASE, partial)], {NEW: NEW_TEXT, OLD: split_fence})
        self.assertEqual(item.status_detail, "no_safe_position")
        # 完整的围栏块在范围里：可以。
        full = sec(OLD, "## 脚本\n说明。\n```bash\necho 1\n# 注释\necho 2\n```")
        item = only_item([JudgedPair(Relation.MERGE, NEW_RELEASE, full)], {NEW: NEW_TEXT, OLD: split_fence})
        self.assertEqual(item.status, ItemStatus.PENDING, item.status_detail)
        self.assertEqual((item.ops[0].line, item.ops[0].end_line), (2, 7))
        # 直接查范围：开头在围栏里、结尾在围栏里、跨过属性区都不行。
        view = _NoteView("---\na: 1\n---\n正文。\n```\ncode\n```\n尾。\n")
        self.assertTrue(view.replace_is_safe(4, 8))
        self.assertTrue(view.replace_is_safe(5, 7))
        self.assertFalse(view.replace_is_safe(6, 8))
        self.assertFalse(view.replace_is_safe(4, 6))
        self.assertFalse(view.replace_is_safe(3, 4))

    def test_3_4_no_insert_before_a_leading_properties_block(self) -> None:
        # 属性区没闭合时起点不挪：没有标题的一段要插在第一个逻辑行 "---" 之前（line = 0），执行器不接受。
        note = "---\ntitle: 指标\n\n开头的介绍。\n"
        preamble = sec(OLD, note.strip(), start_line=1)
        item = only_item([JudgedPair(Relation.SUPERSEDE, NEW_CONCLUSION, preamble)], {NEW: NEW_TEXT, OLD: note})
        self.assertEqual(item.status_detail, "no_safe_position")
        self.assertFalse(_NoteView(note).insert_is_safe(0))
        self.assertFalse(_NoteView("---\na: 1\n---\n正文。\n").insert_is_safe(0))

    def test_6_5_3_properties_block_is_not_section_content(self) -> None:
        # 解析器给的“第一个标题之前的那段”带着属性区：起点挪到属性区结尾之后。
        note = "---\ntitle: 指标\n---\n\n开头的介绍。\n介绍第二行。\n\n## 小节\n\n正文。\n"
        preamble = sec(OLD, "---\ntitle: 指标\n---\n\n开头的介绍。\n介绍第二行。", start_line=1)
        texts = {NEW: NEW_TEXT, OLD: note}
        supersede = only_item([JudgedPair(Relation.SUPERSEDE, NEW_CONCLUSION, preamble)], texts)
        self.assertEqual(supersede.status, ItemStatus.PENDING, supersede.status_detail)
        self.assertEqual((supersede.ops[0].line, supersede.ops[0].line_text), (3, "---"))
        merge = only_item([JudgedPair(Relation.MERGE, NEW_RELEASE, preamble)], texts)
        body = ops_by_note(merge)[OLD]
        self.assertEqual((body.line, body.line_text, body.end_line, body.end_text), (4, "开头的介绍。", 5, "介绍第二行。"))
        self.assertTrue(merge.draft.startswith("开头的介绍。\n介绍第二行。"))
        self.assertNotIn("title", merge.draft)
        link = only_item([JudgedPair(Relation.LINK, NEW_METRIC, preamble)], texts)
        self.assertEqual(ops_by_note(link)[OLD].line_text, "介绍第二行。")
        self.assertIn("[[项目/指标]]{{draft}} ", ops_by_note(link)[NEW].text)
        # 只有属性区的“章节”：挪完没有内容。
        only_props = sec(OLD, "---\ntitle: 指标\n---", start_line=1)
        item = only_item([JudgedPair(Relation.SUPERSEDE, NEW_CONCLUSION, only_props)], texts)
        self.assertEqual((item.status, item.status_detail), (ItemStatus.FAILED, "locate_failed:old"))
        # 有属性区、只有一级标题：属性区去掉后第一行是一级标题，算自己的标题（链接只指到笔记）。
        only_h1 = "---\ntags: [a]\n---\n# 唯一标题\n\n第一段。\n"
        whole = sec(OLD, only_h1.strip(), start_line=1)
        supersede = only_item([JudgedPair(Relation.SUPERSEDE, NEW_CONCLUSION, whole)], {NEW: NEW_TEXT, OLD: only_h1})
        self.assertEqual((supersede.ops[0].line, supersede.ops[0].line_text), (4, "# 唯一标题"))
        merge = only_item([JudgedPair(Relation.MERGE, NEW_RELEASE, whole)], {NEW: NEW_TEXT, OLD: only_h1})
        self.assertEqual((ops_by_note(merge)[OLD].line, ops_by_note(merge)[OLD].end_line), (5, 5))
        self.assertIn("这一节已合并到 [[项目/指标]] ", ops_by_note(merge)[NEW].text)
        # 新笔记一侧同理：“已合并到”写在属性区之后。
        new_note = "---\ntags: [x]\n---\n新的介绍：需要两个人复核变更单。\n"
        new_preamble = sec(NEW, new_note.strip())
        merge = only_item([JudgedPair(Relation.MERGE, new_preamble, OLD_CHECK)], {NEW: new_note, OLD_B: OLD_B_TEXT})
        self.assertEqual(merge.status, ItemStatus.PENDING, merge.status_detail)
        self.assertEqual((ops_by_note(merge)[NEW].line, ops_by_note(merge)[NEW].line_text), (3, "---"))
        self.assertTrue(merge.draft.endswith("：\n\n新的介绍：需要两个人复核变更单。"))


class OpTemplateTests(unittest.TestCase):
    def test_link_target_uses_full_path_without_md_and_heading(self) -> None:
        item = only_item([JudgedPair(Relation.LINK, NEW_METRIC, OLD_RETENTION, reason="口径不同")])
        ops = ops_by_note(item)
        self.assertIn("[[收件箱/新笔记#指标口径]]", ops[OLD].text)
        self.assertIn("[[项目/指标#留存口径]]", ops[NEW].text)
        # 不是 .md 结尾的路径原样用。
        texts = {NEW: NEW_TEXT, "a/b.markdown": "## 甲\n乙。\n"}
        item = only_item([JudgedPair(Relation.LINK, NEW_METRIC, sec("a/b.markdown", "## 甲\n乙。", "甲"))], texts)
        self.assertIn("[[a/b.markdown#甲]]", ops_by_note(item)[NEW].text)

    def test_link_target_falls_back_to_the_note(self) -> None:
        # 每例都给了对得上的 heading_path（自己的标题找得到），退化成只链到笔记是因为标题本身。
        cases = {
            "no heading": ("前言。\n\n正文一行。\n", "正文一行。", "前言"),
            "[x] in heading": ("## 任务 [x] 完成\n正文。\n", "## 任务 [x] 完成\n正文。", "任务 [x] 完成"),
            "# in heading": ("## C# 入门\n正文。\n", "## C# 入门\n正文。", "C# 入门"),
            "| in heading": ("## 甲|乙\n正文。\n", "## 甲|乙\n正文。", "甲|乙"),
            "^ in heading": ("## 版本^2\n正文。\n", "## 版本^2\n正文。", "版本^2"),
            "duplicate heading": ("## 小结\n正文。\n\n## 其他\n\n### 小结\n别的。\n", "## 小结\n正文。", "小结"),
            "duplicate up to case and spaces": ("## Weekly  Notes\n正文。\n\n## weekly notes\n别的。\n", "## Weekly  Notes\n正文。", "Weekly  Notes"),
            "empty heading_path": ("## 小节\n正文。\n", "## 小节\n正文。", None),
            "empty heading": ("##\n正文。\n", "##\n正文。", None),
        }
        for label, (note, old_text, heading_path) in cases.items():
            with self.subTest(case=label):
                item = only_item([JudgedPair(Relation.LINK, NEW_METRIC, sec(OLD, old_text, heading_path))], {NEW: NEW_TEXT, OLD: note})
                self.assertEqual(item.status, ItemStatus.PENDING, item.status_detail)
                self.assertIn("相关：[[项目/指标]]{{draft}} ", ops_by_note(item)[NEW].text)
        # 代码围栏里的同名 # 行不算重名。
        fenced = "## 小结\n正文。\n\n```\n## 小结\n```\n"
        item = only_item([JudgedPair(Relation.LINK, NEW_METRIC, sec(OLD, "## 小结\n正文。", "小结"))], {NEW: NEW_TEXT, OLD: fenced})
        self.assertIn("[[项目/指标#小结]]", ops_by_note(item)[NEW].text)

    def test_unlinkable_note_path_fails(self) -> None:
        for bad_path in ("项目/C#.md", "项目/[草稿].md", "项目/a|b.md", "项目/^x.md", ".md"):
            with self.subTest(path=bad_path):
                old = sec(bad_path, "## 小节\n正文。")
                item = only_item([JudgedPair(Relation.LINK, NEW_METRIC, old)], {NEW: NEW_TEXT, bad_path: "## 小节\n正文。\n"})
                self.assertEqual((item.status, item.status_detail), (ItemStatus.FAILED, "unlinkable_path"))
        # 取代只链接新章节：旧笔记的路径怪一点不影响。
        odd = "项目/[草稿].md"
        item = only_item([JudgedPair(Relation.SUPERSEDE, NEW_CONCLUSION, sec(odd, "## 小节\n正文。"))], {NEW: NEW_TEXT, odd: "## 小节\n正文。\n"})
        self.assertEqual(item.status, ItemStatus.PENDING)
        # 新笔记路径不能链接时，取代也不行。
        odd_new = "收件箱/#新.md"
        item = only_item(
            [JudgedPair(Relation.SUPERSEDE, sec(odd_new, "## 结论\n正文。"), OLD_BOARD)],
            {odd_new: "## 结论\n正文。\n", OLD: OLD_TEXT},
            new_note_path=odd_new,
        )
        self.assertEqual(item.status_detail, "unlinkable_path")

    def test_heading_position(self) -> None:
        # 有标题：标题行之后。
        item = only_item([JudgedPair(Relation.SUPERSEDE, NEW_CONCLUSION, OLD_BOARD)])
        self.assertEqual((item.ops[0].line, item.ops[0].line_text), (5, "## 看板"))
        # 没有标题（长章节的后半段）：这段第一个逻辑行的前一个逻辑行之后。
        note = "## 长章节\n\n第一段。\n\n第二段。\n\n第三段。\n"
        pseudo = sec(OLD, "第二段。\n\n第三段。", "长章节", start_line=5)
        item = only_item([JudgedPair(Relation.SUPERSEDE, NEW_CONCLUSION, pseudo)], {NEW: NEW_TEXT, OLD: note})
        self.assertEqual((item.ops[0].line, item.ops[0].line_text), (2, "第一段。"))
        # 是全文第一个逻辑行：line = 0。
        preamble = sec(OLD, "开头没有标题的一段。")
        item = only_item([JudgedPair(Relation.SUPERSEDE, NEW_CONCLUSION, preamble)], {NEW: NEW_TEXT, OLD: "\n开头没有标题的一段。\n\n## 小节\n"})
        self.assertEqual((item.ops[0].line, item.ops[0].line_text), (0, ""))

    def test_link_ops(self) -> None:
        item = only_item([JudgedPair(Relation.LINK, NEW_METRIC, OLD_RETENTION, reason="口径不同")])
        old_op_id = derive_op_id(PROPOSAL_ID, item.item_id, OLD)
        new_op_id = derive_op_id(PROPOSAL_ID, item.item_id, NEW)
        self.assertEqual([op.note_path for op in item.ops], [OLD, NEW])
        old_op, new_op = item.ops
        self.assertEqual(
            (old_op.op_id, old_op.kind, old_op.primitive, old_op.line, old_op.line_text, old_op.end_line, old_op.end_text),
            (old_op_id, OpKind.LINK, OpPrimitive.INSERT_AFTER, 4, "每周一更新。", None, None),
        )
        self.assertEqual(old_op.text, f"> [!info] 相关：[[收件箱/新笔记#指标口径]]{{{{draft}}}} {marker_token(old_op_id)}")
        self.assertEqual((new_op.op_id, new_op.line, new_op.line_text), (new_op_id, 4, "旧口径按滚动 7 天。"))
        self.assertEqual(new_op.text, f"> [!info] 相关：[[项目/指标#留存口径]]{{{{draft}}}} {marker_token(new_op_id)}")
        self.assertEqual(item.draft, "")
        self.assertIsNone(item.draft_edited)
        self.assertEqual(render_ops(item)[0].text, f"> [!info] 相关：[[收件箱/新笔记#指标口径]] {marker_token(old_op_id)}")

    def test_supersede_op(self) -> None:
        item = only_item([JudgedPair(Relation.SUPERSEDE, NEW_CONCLUSION, OLD_BOARD, reason="新结论取代旧看板")])
        self.assertEqual(len(item.ops), 1)
        op = item.ops[0]
        op_id = derive_op_id(PROPOSAL_ID, item.item_id, OLD)
        self.assertEqual((op.note_path, op.kind, op.primitive, op.op_id), (OLD, OpKind.SUPERSEDE_MARKER, OpPrimitive.INSERT_AFTER, op_id))
        self.assertEqual(op.text, f"> [!warning] 这一节已被 [[收件箱/新笔记#结论]] 取代 {marker_token(op_id)}")

    def test_merge_ops(self) -> None:
        item = only_item([JudgedPair(Relation.MERGE, NEW_RELEASE, OLD_CHECK)])
        old_op_id = derive_op_id(PROPOSAL_ID, item.item_id, OLD_B)
        new_op_id = derive_op_id(PROPOSAL_ID, item.item_id, NEW)
        body, marker = item.ops
        self.assertEqual(
            (body.note_path, body.kind, body.primitive, body.line, body.line_text, body.end_line, body.end_text),
            (OLD_B, OpKind.MERGE_BODY, OpPrimitive.REPLACE_LINES, 3, "发布前先在预发环境跑一遍冒烟测试。", 3, "发布前先在预发环境跑一遍冒烟测试。"),
        )
        self.assertEqual(body.text, f"> [!info] 已并入 [[收件箱/新笔记#发布流程]] 的内容 {marker_token(old_op_id)}\n\n{{{{draft}}}}")
        self.assertEqual(
            (marker.note_path, marker.kind, marker.primitive, marker.line, marker.line_text),
            (NEW, OpKind.MERGED_MARKER, OpPrimitive.INSERT_AFTER, 5, "## 发布流程"),
        )
        self.assertEqual(marker.text, f"> [!info] 这一节已合并到 [[流程/发布#发布检查]] {marker_token(new_op_id)}")
        self.assertEqual(
            item.draft,
            "发布前先在预发环境跑一遍冒烟测试。\n\n以下并入自 [[收件箱/新笔记#发布流程]]：\n\n需要两个人复核变更单。",
        )

    def test_4_1_merge_body_range_and_empty_old_section(self) -> None:
        note = "## 有正文\n第一行。\n\n第二行。\n## 只有标题\n\n## 下一节\n内容。\n\n开头无标题的一段。\n"
        texts = {NEW: NEW_TEXT, OLD: note}
        with_heading = only_item([JudgedPair(Relation.MERGE, NEW_RELEASE, sec(OLD, "## 有正文\n第一行。\n\n第二行。"))], texts)
        self.assertEqual((with_heading.ops[0].line, with_heading.ops[0].end_line), (2, 3))
        empty = only_item([JudgedPair(Relation.MERGE, NEW_RELEASE, sec(OLD, "## 只有标题"))], texts)
        self.assertEqual((empty.status, empty.status_detail), (ItemStatus.FAILED, "empty_old_section"))
        # 没有标题：整段都是正文范围。
        no_heading = only_item([JudgedPair(Relation.MERGE, NEW_RELEASE, sec(OLD, "内容。\n\n开头无标题的一段。"))], texts)
        self.assertEqual((no_heading.ops[0].line, no_heading.ops[0].end_line), (6, 7))
        # 只有标题的章节可以互链、取代（不需要正文）。
        self.assertEqual(only_item([JudgedPair(Relation.SUPERSEDE, NEW_CONCLUSION, sec(OLD, "## 只有标题"))], texts).status, ItemStatus.PENDING)

    def test_4_2_op_ids_and_order_old_note_first(self) -> None:
        proposal = compile_pairs(
            [
                JudgedPair(Relation.MERGE, NEW_RELEASE, OLD_CHECK),
                JudgedPair(Relation.LINK, NEW_METRIC, OLD_RETENTION),
            ],
            proposal_id="prop_order",
        )
        for item in proposal.items:
            with self.subTest(item=item.item_id):
                self.assertEqual([op.note_path for op in item.ops], [item.old_section.note_path, NEW])
                for op in item.ops:
                    self.assertEqual(op.op_id, derive_op_id("prop_order", item.item_id, op.note_path))
                    self.assertEqual(op.item_id, item.item_id)
                    self.assertIn(marker_token(op.op_id), op.text)
        all_ids = [op.op_id for item in proposal.items for op in item.ops]
        self.assertEqual(len(set(all_ids)), len(all_ids))

    def test_6_6_1_link_draft_starts_empty_and_reason_stays_on_the_item(self) -> None:
        # 替换规则 4.3：判断依据不再进稿子（它是写给审查的人看的），只留在条目上。
        import app.writeback.compile as compile_module

        self.assertFalse(hasattr(compile_module, "link_draft_from_reason"))
        reasons = (None, "", "所以判 link，不判 merge 或 supersede", "见 %%ks:op_zz", "<script>x</script>", "保留 {{draft}}", "第一行\n第二行")
        for reason in reasons:
            with self.subTest(reason=reason):
                item = only_item([JudgedPair(Relation.LINK, NEW_METRIC, OLD_RETENTION, reason=reason)])
                self.assertEqual((item.status, item.draft, item.reason), (ItemStatus.PENDING, "", reason))
                for op in item.ops:
                    self.assertNotIn(" —— ", op.text)
                    if reason:
                        self.assertNotIn(reason, op.text)
        item = only_item([JudgedPair(Relation.LINK, NEW_METRIC, OLD_RETENTION, reason="所以判 link")])
        old_op, new_op = item.ops
        # 稿子为空：链接和标记之间正好一个空格。
        rendered = render_ops(item)
        self.assertEqual(rendered[0].text, f"> [!info] 相关：[[收件箱/新笔记#指标口径]] {marker_token(old_op.op_id)}")
        self.assertEqual(rendered[1].text, f"> [!info] 相关：[[项目/指标#留存口径]] {marker_token(new_op.op_id)}")
        # 面板拼的 " —— 说明"：照原样接在链接后面。编译器不校验这个约定。
        edited = render_ops(item.model_copy(update={"draft_edited": " —— 两边口径不同"}))
        self.assertEqual(edited[0].text, f"> [!info] 相关：[[收件箱/新笔记#指标口径]] —— 两边口径不同 {marker_token(old_op.op_id)}")
        self.assertEqual(edited[1].text, f"> [!info] 相关：[[项目/指标#留存口径]] —— 两边口径不同 {marker_token(new_op.op_id)}")
        loose = render_ops(item.model_copy(update={"draft_edited": "不按约定写的"}))
        self.assertEqual(loose[0].text, f"> [!info] 相关：[[收件箱/新笔记#指标口径]]不按约定写的 {marker_token(old_op.op_id)}")

    def test_4_4_supersede_has_no_draft_and_merge_has_one(self) -> None:
        supersede = only_item([JudgedPair(Relation.SUPERSEDE, NEW_CONCLUSION, OLD_BOARD, reason="取代")])
        self.assertIsNone(supersede.draft)
        self.assertNotIn("{{draft}}", supersede.ops[0].text)
        merge = only_item([JudgedPair(Relation.MERGE, NEW_RELEASE, OLD_CHECK, reason="不该进稿子")])
        self.assertNotIn("不该进稿子", merge.draft)

    def test_4_5_items_that_fail_render_ops_are_marked_invalid(self) -> None:
        # 标题会进链接：标题里的 <script、{{draft}} 让定稿过不了校验。
        script_note = "## 注意 <script>\n正文。\n"
        placeholder_note = "## 保留 {{draft}}\n正文。\n"
        # 取代的标记里旧标题只在“从…到…这几节”里出现。
        grouped_script_note = "## 注意 <script>\n正文。\n\n## 乙\n乙。\n"
        cases = [
            (Relation.LINK, script_note, "注意 <script>", "invalid_op:script_tag"),
            (Relation.SUPERSEDE, grouped_script_note, "注意 <script>", "invalid_op:script_tag"),
            (Relation.LINK, placeholder_note, "保留 {{draft}}", "invalid_op:placeholder_count"),
        ]
        for relation, note, heading_path, detail in cases:
            with self.subTest(relation=relation.value, detail=detail):
                old = sec(OLD, note.strip(), heading_path)
                new = NEW_METRIC if relation == Relation.LINK else NEW_CONCLUSION
                item = only_item([JudgedPair(relation, new, old)], {NEW: NEW_TEXT, OLD: note})
                self.assertEqual((item.status, item.status_detail, item.ops, item.draft), (ItemStatus.FAILED, detail, [], None))
        # 只有一个标题时取代的标记里没有旧标题，照常出补丁。
        item = only_item([JudgedPair(Relation.SUPERSEDE, NEW_CONCLUSION, sec(OLD, script_note.strip(), "注意 <script>"))], {NEW: NEW_TEXT, OLD: script_note})
        self.assertEqual(item.status, ItemStatus.PENDING)
        # 新标题里有 {{draft}} 时取代的模板里多出一个占位符，取代又没有稿子。
        new_note = "## 结论 {{draft}}\n正文。\n"
        item = only_item(
            [JudgedPair(Relation.SUPERSEDE, sec(NEW, new_note.strip(), "结论 {{draft}}"), OLD_BOARD)], {NEW: new_note, OLD: OLD_TEXT}
        )
        self.assertEqual(item.status_detail, "invalid_op:missing_draft")
        # 合并稿太长：稿子本身不到 20000（新段落旧的里都有，稿子就是旧正文），加上“已并入”那一行就超了。
        paragraphs = "发布前先在预发环境跑一遍冒烟测试。\n需要两个人复核变更单。"
        filler = "长" * (19990 - len(paragraphs) - 1)
        long_note = f"## 旧\n{filler}\n{paragraphs}\n"
        item = only_item([JudgedPair(Relation.MERGE, NEW_RELEASE, sec(OLD, long_note.strip()))], {NEW: NEW_TEXT, OLD: long_note})
        self.assertEqual(item.status_detail, "invalid_op:text_too_long")
        # 稿子本身超了 20000：draft_too_long。
        longer_note = f"## 旧\n{'长' * 20001}\n"
        item = only_item([JudgedPair(Relation.MERGE, NEW_RELEASE, sec(OLD, longer_note.strip()))], {NEW: NEW_TEXT, OLD: longer_note})
        self.assertEqual(item.status_detail, "invalid_op:draft_too_long")
        # 旧正文里有 <script：合并稿过不了校验。
        script_note = "## 旧\n<SCRIPT src=x>\n"
        item = only_item([JudgedPair(Relation.MERGE, NEW_RELEASE, sec(OLD, script_note.strip()))], {NEW: NEW_TEXT, OLD: script_note})
        self.assertEqual(item.status_detail, "invalid_op:draft_script_tag")

    def test_6_6_2_grouped_sections_name_their_range(self) -> None:
        # 解析器把同级相邻的小章节并成一个：取代和“已合并到”写明范围，位置和链接不变。
        grouped = "# 合集\n\n## 甲 ##\n\n甲很短。\n\n### 甲的小节\n\n更细。\n\n## 乙\n\n乙也短。\n\n## “丙”\n\n丙还是短。\n"
        old = sec(OLD, grouped.strip(), "合集 > 甲 ##", start_line=1)
        texts = {NEW: NEW_TEXT, OLD: grouped}
        supersede = only_item([JudgedPair(Relation.SUPERSEDE, NEW_CONCLUSION, old)], texts)
        op = supersede.ops[0]
        self.assertEqual((op.line, op.line_text), (2, "## 甲 ##"))
        # 标题文本用规则 2.4 的写法（去掉结尾的 #）；三级标题不算；引号照原样放。
        self.assertEqual(op.text, f"> [!warning] 从“甲”到““丙””这几节已被 [[收件箱/新笔记#结论]] 取代 {marker_token(op.op_id)}")
        # 互链那一行、旧笔记一侧的“已并入”不变；链接仍指到第一个标题。
        link = only_item([JudgedPair(Relation.LINK, NEW_METRIC, old)], texts)
        self.assertEqual(ops_by_note(link)[NEW].text, f"> [!info] 相关：[[项目/指标#甲]]{{{{draft}}}} {marker_token(ops_by_note(link)[NEW].op_id)}")
        merge = only_item([JudgedPair(Relation.MERGE, NEW_RELEASE, old)], texts)
        self.assertTrue(ops_by_note(merge)[OLD].text.startswith("> [!info] 已并入 [[收件箱/新笔记#发布流程]] 的内容 %%ks:op_"))
        self.assertEqual(ops_by_note(merge)[NEW].text, f"> [!info] 这一节已合并到 [[项目/指标#甲]] {marker_token(ops_by_note(merge)[NEW].op_id)}")

        # 新笔记一侧是一组：“已合并到”写明范围。
        new_grouped = "## 新甲\n\n发布前先在预发环境跑一遍冒烟测试。\n\n## 新乙\n\n需要两个人复核变更单。\n"
        new = sec(NEW, new_grouped.strip(), "新甲", start_line=1)
        merge = only_item([JudgedPair(Relation.MERGE, new, OLD_CHECK)], {NEW: new_grouped, OLD_B: OLD_B_TEXT})
        marker = ops_by_note(merge)[NEW]
        self.assertEqual((marker.line, marker.line_text), (1, "## 新甲"))
        self.assertEqual(marker.text, f"> [!info] 从“新甲”到“新乙”这几节已合并到 [[流程/发布#发布检查]] {marker_token(marker.op_id)}")
        self.assertIn("## 新乙", merge.draft)

        def phrase(note: str, text: str, heading_path: str | None) -> str:
            item = only_item([JudgedPair(Relation.SUPERSEDE, NEW_CONCLUSION, sec(OLD, text, heading_path))], {NEW: NEW_TEXT, OLD: note})
            self.assertEqual(item.status, ItemStatus.PENDING, item.status_detail)
            return item.ops[0].text.split("已被", 1)[0]

        # 只有 1 个同级标题：措辞不变（下级标题、围栏里的同级 # 行、前缀里的上级标题都不算）。
        deeper = "## 甲\n\n正文。\n\n### 子\n\n更细。\n"
        self.assertEqual(phrase(deeper, deeper.strip(), "甲"), "> [!warning] 这一节")
        fenced = "## 甲\n\n```\n## 假标题\n```\n"
        self.assertEqual(phrase(fenced, fenced.strip(), "甲"), "> [!warning] 这一节")
        prefixed = "# 总\n\n导语。\n\n## 甲\n\n正文。\n"
        self.assertEqual(phrase(prefixed, prefixed.strip(), "总 > 甲"), "> [!warning] 这一节")
        # 没有自己的标题按 1 个算。
        pseudo = "## 长\n\n第一段。\n\n第二段。\n\n## 下一节\n正文。\n"
        self.assertEqual(phrase(pseudo, "第二段。", "长"), "> [!warning] 这一节")
        # heading_path 为空、两个一级标题：同样写明范围（链接只指到笔记）。
        two_h1 = "# 一\n\n甲。\n\n# 二\n\n乙。\n"
        item = only_item([JudgedPair(Relation.SUPERSEDE, NEW_CONCLUSION, sec(OLD, two_h1.strip()))], {NEW: NEW_TEXT, OLD: two_h1})
        self.assertTrue(item.ops[0].text.startswith("> [!warning] 从“一”到“二”这几节已被 [[收件箱/新笔记#结论]] 取代 "))

    def test_pending_items_always_render(self) -> None:
        proposal = compile_pairs(
            [
                JudgedPair(Relation.LINK, NEW_METRIC, OLD_RETENTION, reason="口径不同"),
                JudgedPair(Relation.MERGE, NEW_RELEASE, OLD_CHECK),
                JudgedPair(Relation.SUPERSEDE, NEW_CONCLUSION, OLD_BOARD),
            ]
        )
        for item in proposal.items:
            self.assertEqual(item.status, ItemStatus.PENDING)
            self.assertEqual(len(render_ops(item)), len(item.ops))


class MergeDraftTests(unittest.TestCase):
    LINK = "[[新#节]]"

    def test_5_1_old_body_drops_marker_lines_and_blank_edges(self) -> None:
        old_body = f"\n \n第一段。\r\n> 旧标记 {FOREIGN_MARKER}\n\n第二段。\n\n"
        draft = build_merge_draft(old_body=old_body, new_body="", source_link=self.LINK)
        self.assertEqual(draft, "第一段。\n\n第二段。")
        self.assertNotIn("%%ks:", draft)

    def test_5_2_new_paragraphs_split_on_blank_lines_but_not_inside_fences(self) -> None:
        new_body = (
            "第一段第一行\n第一段第二行\n"
            "\n\n"
            "```python\nx = 1\n\ny = 2\n```\n"
            "\n"
            f"> 新笔记里的旧标记 {FOREIGN_MARKER}\n"
            "第三段\n"
        )
        draft = build_merge_draft(old_body="旧的。", new_body=new_body, source_link=self.LINK)
        self.assertEqual(
            draft,
            "旧的。\n\n以下并入自 [[新#节]]：\n\n"
            "第一段第一行\n第一段第二行\n\n"
            "```python\nx = 1\n\ny = 2\n```\n\n"
            "第三段",
        )
        # 没闭合的围栏：后面都算一段，空行不切。
        open_fence = build_merge_draft(old_body="旧的。", new_body="~~~\na\n\nb\n", source_link=self.LINK)
        self.assertTrue(open_fence.endswith("：\n\n~~~\na\n\nb"))

    def test_5_3_paragraphs_already_in_old_body_or_repeated_are_skipped(self) -> None:
        old_body = "发布前 先在预发环境\n跑一遍冒烟测试。\n\nRollback 按手册。"
        new_body = (
            "发布前先在预发环境跑一遍  冒烟测试。\n\n"  # 只差空白：已有
            "rollback 按手册。\n\n"  # 只差大小写：已有
            "需要两个人复核。\n\n"
            "需要两个人  复核。\n\n"  # 和上一段重复：只留第一次
            "冒烟测试。"  # 是旧正文的一部分：已有
        )
        draft = build_merge_draft(old_body=old_body, new_body=new_body, source_link=self.LINK)
        self.assertEqual(draft, old_body + "\n\n以下并入自 [[新#节]]：\n\n需要两个人复核。")

    def test_5_4_nothing_new_returns_the_old_body(self) -> None:
        self.assertEqual(build_merge_draft(old_body="甲。\n\n乙。", new_body="乙。\n\n甲。", source_link=self.LINK), "甲。\n\n乙。")
        self.assertEqual(build_merge_draft(old_body="甲。", new_body="", source_link=self.LINK), "甲。")

    def test_5_5_source_is_marked_once_before_the_new_paragraphs(self) -> None:
        draft = build_merge_draft(old_body="旧。", new_body="一。\n\n二。\n\n三。", source_link=self.LINK)
        self.assertEqual(draft.count("以下并入自"), 1)
        self.assertEqual(draft, "旧。\n\n以下并入自 [[新#节]]：\n\n一。\n\n二。\n\n三。")

    def test_5_6_same_input_same_draft(self) -> None:
        kwargs = dict(old_body="旧。\n\n乙。", new_body="甲。\n\n乙。\n\n丙。", source_link=self.LINK)
        self.assertEqual(build_merge_draft(**kwargs), build_merge_draft(**kwargs))
        first = only_item([JudgedPair(Relation.MERGE, NEW_RELEASE, OLD_CHECK)])
        second = only_item([JudgedPair(Relation.MERGE, NEW_RELEASE, OLD_CHECK)])
        self.assertEqual(first.draft, second.draft)

    def test_merge_item_draft_uses_the_notes_original_lines(self) -> None:
        old_note = (
            "## 发布检查\r\n"
            "\r\n"
            "  发布前先在预发环境跑一遍冒烟测试。\r\n"
            f"> [!info] 相关：[[别处]] —— x {FOREIGN_MARKER}\r\n"
            "\r\n"
            "回滚看手册。\r\n"
        )
        new_note = (
            "## 发布流程\n"
            f"> [!info] 这一节已合并到 [[别处]] {FOREIGN_MARKER.replace('0123', '9999')}\n"
            "\n"
            "发布前先在预发环境跑一遍冒烟测试。\n"
            "\n"
            "需要两个人复核变更单。\n"
        )
        old = sec(OLD, "## 发布检查\n发布前先在预发环境跑一遍冒烟测试。\n回滚看手册。")
        new = sec(NEW, "## 发布流程\n发布前先在预发环境跑一遍冒烟测试。\n需要两个人复核变更单。", "发布流程")
        item = only_item([JudgedPair(Relation.MERGE, new, old)], {NEW: new_note, OLD: old_note})
        self.assertEqual(item.status, ItemStatus.PENDING, item.status_detail)
        # 旧正文取原文（保留缩进、去掉 \r 和标记行），新段落不含标题行和标记行。
        self.assertEqual(
            item.draft,
            "  发布前先在预发环境跑一遍冒烟测试。\n\n回滚看手册。\n\n以下并入自 [[收件箱/新笔记#发布流程]]：\n\n需要两个人复核变更单。",
        )

    def test_unclosed_fence_from_new_section_blocks_merge(self) -> None:
        new_note = "## 脚本\n\n说明。\n\n```bash\necho 1\n"
        new = sec(NEW, new_note.strip())
        item = only_item([JudgedPair(Relation.MERGE, new, OLD_CHECK)], {NEW: new_note, OLD_B: OLD_B_TEXT})
        self.assertEqual((item.status, item.status_detail), (ItemStatus.FAILED, "no_safe_position"))
        # 围栏闭合了就可以。
        closed_note = new_note + "```\n"
        closed = only_item([JudgedPair(Relation.MERGE, sec(NEW, closed_note.strip()), OLD_CHECK)], {NEW: closed_note, OLD_B: OLD_B_TEXT})
        self.assertEqual(closed.status, ItemStatus.PENDING)
        self.assertTrue(closed.draft.endswith("```bash\necho 1\n```"))


class DedupFilterTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self._temp_dir.name) / "steward.sqlite3"
        initialize_index_db(self.db_path)
        self.connection = connect_sqlite(self.db_path)

    def tearDown(self) -> None:
        self.connection.close()
        self._temp_dir.cleanup()

    def save(self, proposal) -> None:
        with self.connection:
            save_relation_proposal(self.connection, proposal=proposal, thread_id="job_w6a")

    def set_status(self, item_id: str, status: ItemStatus) -> None:
        with self.connection:
            update_item(self.connection, item_id, status=status)

    def row_counts(self) -> dict[str, int]:
        return {
            table: self.connection.execute(f"SELECT COUNT(*) FROM {table};").fetchone()[0]
            for table in ("proposal", "proposal_note", "proposal_item", "proposal_evidence", "writeback_step", "writeback_op")
        }

    def test_6_1_6_2_blocking_statuses_drop_pairs_and_others_do_not(self) -> None:
        self.assertEqual(
            set(BLOCKING_DEDUP_STATUSES),
            {ItemStatus.PENDING, ItemStatus.APPROVED, ItemStatus.APPLIED, ItemStatus.PARTIAL, ItemStatus.REJECTED, ItemStatus.RECORDED},
        )
        pair = JudgedPair(Relation.LINK, NEW_METRIC, OLD_RETENTION)
        statuses = list(ItemStatus)
        for index, status in enumerate(statuses):
            proposal = compile_pairs([pair], proposal_id=f"prop_{index}", created_at=T0 + timedelta(minutes=index))
            self.save(proposal)
            self.set_status(proposal.items[0].item_id, status)

        # 每次只留一个状态的条目，看它拦不拦。
        for index, status in enumerate(statuses):
            with self.subTest(status=status.value):
                with self.connection:
                    for other_index, other_status in enumerate(statuses):
                        self.connection.execute(
                            "UPDATE proposal_item SET dedup_key = ? WHERE item_id = ?;",
                            (pair_dedup_key(pair) if other_index == index else "dk1:parked", item_id_for(f"prop_{other_index}", 0)),
                        )
                kept, dropped = filter_new_pairs(self.connection, [pair])
                blocking = status in BLOCKING_DEDUP_STATUSES
                self.assertEqual(len(kept), 0 if blocking else 1)
                self.assertEqual(len(dropped), 1 if blocking else 0)
                if blocking:
                    hit = dropped[0].hits[0]
                    self.assertEqual(dropped[0].reason, "already_proposed")
                    self.assertEqual(dropped[0].dedup_key, pair_dedup_key(pair))
                    self.assertEqual((hit.item_id, hit.proposal_id, hit.status), (item_id_for(f"prop_{index}", 0), f"prop_{index}", status))

    def test_6_1_only_the_same_pair_and_relation_is_blocked(self) -> None:
        self.save(compile_pairs([JudgedPair(Relation.LINK, NEW_METRIC, OLD_RETENTION)], proposal_id="prop_old"))
        candidates = [
            JudgedPair(Relation.LINK, NEW_METRIC, OLD_RETENTION, reason="理由不同也一样"),
            JudgedPair(Relation.MERGE, NEW_METRIC, OLD_RETENTION),
            JudgedPair(Relation.LINK, NEW_METRIC, sec(OLD, "## 留存口径\n\n留存按滚动 30 天计算。\n每周一更新。")),
        ]
        kept, dropped = filter_new_pairs(self.connection, candidates)
        self.assertEqual(kept, candidates[1:])
        self.assertEqual([(d.index, d.reason) for d in dropped], [(0, "already_proposed")])
        self.assertEqual(dropped[0].hits[0].status, ItemStatus.PENDING)

    def test_6_3_duplicates_in_one_batch_keep_the_first(self) -> None:
        first = JudgedPair(Relation.LINK, NEW_METRIC, OLD_RETENTION, reason="第一次")
        again = JudgedPair(Relation.LINK, NEW_METRIC, sec(OLD, OLD_RETENTION.text + "\n\n"), reason="空行不同")
        other = JudgedPair(Relation.SUPERSEDE, NEW_CONCLUSION, OLD_BOARD)
        kept, dropped = filter_new_pairs(self.connection, [first, other, again])
        self.assertEqual(kept, [first, other])
        self.assertEqual([(d.index, d.reason, d.duplicate_of, d.hits) for d in dropped], [(2, "duplicate_in_batch", 0, ())])

    def test_6_4_filter_reads_only_and_runs_before_compiling(self) -> None:
        self.save(compile_pairs([JudgedPair(Relation.SUPERSEDE, NEW_CONCLUSION, OLD_BOARD)], proposal_id="prop_old"))
        before = self.row_counts()
        pairs = [
            JudgedPair(Relation.SUPERSEDE, NEW_CONCLUSION, OLD_BOARD),
            JudgedPair(Relation.LINK, NEW_METRIC, OLD_RETENTION),
            JudgedPair(Relation.MERGE, NEW_RELEASE, OLD_CHECK),
        ]
        kept, dropped = filter_new_pairs(self.connection, pairs)
        self.assertEqual(self.row_counts(), before)
        self.assertFalse(self.connection.in_transaction)
        self.assertEqual(len(dropped), 1)
        # 先过滤再编译：条目号和操作编号按留下的顺序连续推出来。
        proposal = compile_pairs(kept, proposal_id="prop_new")
        self.assertEqual([item.item_id for item in proposal.items], ["prop_new_i000", "prop_new_i001"])
        self.assertEqual([item.relation for item in proposal.items], [Relation.LINK, Relation.MERGE])
        self.save(proposal)
        kept_again, dropped_again = filter_new_pairs(self.connection, pairs)
        self.assertEqual(kept_again, [])
        self.assertEqual([d.hits[0].proposal_id for d in dropped_again], ["prop_old", "prop_new", "prop_new"])


if __name__ == "__main__":
    unittest.main()
