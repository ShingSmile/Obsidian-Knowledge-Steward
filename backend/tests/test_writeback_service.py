from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from app.contracts.workflow import Proposal, RiskLevel, WorkflowAction
from app.contracts.writeback import (
    Decision,
    ItemDecision,
    ItemStatus,
    NoteFingerprint,
    NoteRole,
    OpKind,
    OpPrimitive,
    OpStatus,
    ProposalDecisionRequest,
    ProposalItem,
    ProposalStatus,
    Relation,
    RelationProposal,
    SectionSnapshot,
    StepAckRequest,
    StepErrorCode,
    StepOutcome,
    StepStatus,
    WritebackOp,
    WritebackStep,
)
from app.indexing.store import connect_sqlite, initialize_index_db, save_proposal
from app.writeback.fingerprint import dedup_key, derive_op_id, fingerprint, logical_lines, marker_token
from app.writeback.ops import WritebackValidationError
from app.writeback.service import (
    WritebackConflict,
    WritebackNotFound,
    _terminal_status,
    ack_step,
    list_proposals,
    list_unconfirmed,
    next_step,
    step_id_for,
    submit_decision,
)
from app.writeback.store import (
    get_step,
    insert_steps,
    load_item_decided_at,
    load_relation_proposal,
    load_steps,
    save_relation_proposal,
    set_proposal_status,
    update_item,
)


# ---------------------------------------------------------------- 夹具（内容全部编造）

NEW_NOTE = "inbox/新想法.md"
OLD_METRIC = "notes/指标.md"
OLD_REVIEW = "notes/复盘方法.md"
OLD_ARCHIVE = "archive/旧复盘.md"
NOTE_TEXTS = {
    NEW_NOTE: "# 新想法\n\n## 指标口径\n\n本月改用滚动三十天统计。\n\n## 复盘\n\n每周五写复盘。\n",
    OLD_METRIC: "## 指标口径\n\n按自然月统计。\n- 来源：周报\n",
    OLD_REVIEW: "## 复盘\n\n每两周复盘一次。\n记录在纸上。\n",
    OLD_ARCHIVE: "## 复盘习惯\n周末随手记。\n",
}
T0 = datetime(2026, 12, 1, 9, 0, 0, tzinfo=timezone.utc)
LINK_DRAFT = "口径不同：一个滚动三十天，一个自然月"
MERGE_DRAFT = "每周五复盘一次。\n\n- 写在笔记里"
PRIMITIVE_FOR = {
    OpKind.LINK: OpPrimitive.INSERT_AFTER,
    OpKind.SUPERSEDE_MARKER: OpPrimitive.INSERT_AFTER,
    OpKind.MERGED_MARKER: OpPrimitive.INSERT_AFTER,
    OpKind.MERGE_BODY: OpPrimitive.REPLACE_LINES,
}
SNAPSHOT_TABLES = ("proposal", "proposal_item", "writeback_step", "writeback_op", "audit_log")


def line_of(text: str, line_text: str) -> int:
    """`line_text` 在 `text` 里的逻辑行号（必须唯一）。"""
    matches = [line.n for line in logical_lines(text) if line.text == line_text]
    if len(matches) != 1:
        raise AssertionError(f"{line_text!r} matches logical lines {matches}")
    return matches[0]


def write_notes(vault: Path, texts: Mapping[str, str]) -> None:
    for note_path, text in texts.items():
        path = vault / note_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode("utf-8"))


def written_fp(label: str) -> str:
    """一个编造的“写后指纹”。"""
    return fingerprint(f"written {label}")


class ProposalBuilder:
    """拼一份关系提案：条目的操作按“定位行原文”在笔记里找逻辑行号，操作编号默认用 `derive_op_id`。"""

    def __init__(
        self,
        proposal_id: str,
        texts: Mapping[str, str] = NOTE_TEXTS,
        *,
        new_note: str = NEW_NOTE,
        created_at: datetime = T0,
    ) -> None:
        self.proposal_id = proposal_id
        self.texts = dict(texts)
        self.new_note = new_note
        self.created_at = created_at
        self.items: list[ProposalItem] = []
        self.note_paths: list[str] = [new_note]

    def next_item_id(self) -> str:
        return f"item_{self.proposal_id}_{len(self.items)}"

    def op(
        self,
        item_id: str,
        note_path: str,
        kind: OpKind,
        anchor: str,
        template: str,
        *,
        end_anchor: str | None = None,
        op_id: str | None = None,
        primitive: OpPrimitive | None = None,
        line: int | None = None,
    ) -> WritebackOp:
        op_id = op_id or derive_op_id(self.proposal_id, item_id, note_path)
        if line is None:
            line = line_of(self.texts[note_path], anchor)
        end_line = None if end_anchor is None else line_of(self.texts[note_path], end_anchor)
        return WritebackOp(
            op_id=op_id,
            item_id=item_id,
            note_path=note_path,
            kind=kind,
            primitive=primitive or PRIMITIVE_FOR[kind],
            line=line,
            line_text=anchor,
            end_line=end_line,
            end_text=end_anchor,
            text=template.replace("<M>", marker_token(op_id)),
        )

    def add_item(
        self,
        relation: Relation,
        old_path: str,
        make_ops: Callable[[str], list[WritebackOp]] | None,
        *,
        draft: str | None = None,
        status: ItemStatus = ItemStatus.PENDING,
        new_path: str | None = None,
        record_old: bool = True,
    ) -> str:
        item_id = self.next_item_id()
        new_path = new_path or self.new_note
        new_text = self.texts.get(new_path, "x")
        old_text = self.texts.get(old_path, "x")
        self.items.append(
            ProposalItem(
                item_id=item_id,
                ordinal=len(self.items),
                relation=relation,
                confidence=0.8,
                risk_level=RiskLevel.MEDIUM,
                status=status,
                reason="编造的判断理由",
                new_section=SectionSnapshot(note_path=new_path, start_line=1, end_line=2, text=new_text),
                old_section=SectionSnapshot(note_path=old_path, start_line=1, end_line=2, text=old_text),
                ops=make_ops(item_id) if make_ops else [],
                draft=draft,
                dedup_key=dedup_key(relation, new_path, new_text, old_path, old_text),
            )
        )
        if record_old and old_path not in self.note_paths:
            self.note_paths.append(old_path)
        return item_id

    # 常用的几种条目
    def link(self, old_path: str, *, new_anchor: str, old_anchor: str, draft: str = LINK_DRAFT) -> str:
        return self.add_item(
            Relation.LINK,
            old_path,
            lambda item_id: [
                self.op(item_id, self.new_note, OpKind.LINK, new_anchor,
                        f"> [!info] 相关：[[{old_path}]] —— {{{{draft}}}} <M>"),
                self.op(item_id, old_path, OpKind.LINK, old_anchor,
                        f"> [!info] 相关：[[{self.new_note}]] —— {{{{draft}}}} <M>"),
            ],
            draft=draft,
        )

    def merge(self, old_path: str, *, start: str, end: str, marker_anchor: str | None,
              draft: str = MERGE_DRAFT) -> str:
        def make(item_id: str) -> list[WritebackOp]:
            ops = [
                self.op(item_id, old_path, OpKind.MERGE_BODY, start,
                        f"> [!info] 已并入 [[{self.new_note}]] 的内容 <M>\n\n{{{{draft}}}}", end_anchor=end)
            ]
            if marker_anchor is not None:
                ops.append(self.op(item_id, self.new_note, OpKind.MERGED_MARKER, marker_anchor,
                                   f"> [!info] 这一节已合并到 [[{old_path}]] <M>"))
            return ops

        return self.add_item(Relation.MERGE, old_path, make, draft=draft)

    def supersede(self, old_path: str, *, anchor: str) -> str:
        return self.add_item(
            Relation.SUPERSEDE,
            old_path,
            lambda item_id: [
                self.op(item_id, old_path, OpKind.SUPERSEDE_MARKER, anchor,
                        f"> [!warning] 这一节已被 [[{self.new_note}]] 取代 <M>")
            ],
        )

    def none(self, old_path: str) -> str:
        return self.add_item(Relation.NONE, old_path, None, status=ItemStatus.RECORDED)

    def build(self) -> RelationProposal:
        return RelationProposal(
            proposal_id=self.proposal_id,
            new_note_path=self.new_note,
            summary="编造的提案摘要",
            analysis_run_id=f"job_{self.proposal_id}",
            notes=[
                NoteFingerprint(
                    note_path=path,
                    role=NoteRole.NEW if path == self.new_note else NoteRole.OLD,
                    base_fingerprint=fingerprint(self.texts[path]),
                )
                for path in self.note_paths
                if path in self.texts
            ],
            items=list(self.items),
            created_at=self.created_at,
        )


def standard_builder(proposal_id: str = "prop_w5a") -> ProposalBuilder:
    """四个条目：0 互链（新笔记 ↔ 指标）、1 合并（复盘方法）、2 取代（旧复盘）、3 不动（recorded）。"""
    builder = ProposalBuilder(proposal_id)
    builder.link(OLD_METRIC, new_anchor="本月改用滚动三十天统计。", old_anchor="- 来源：周报")
    builder.merge(OLD_REVIEW, start="每两周复盘一次。", end="记录在纸上。", marker_anchor="## 复盘")
    builder.supersede(OLD_ARCHIVE, anchor="## 复盘习惯")
    builder.none(OLD_METRIC)
    return builder


# ---------------------------------------------------------------- 基类


class ServiceTestCase(unittest.TestCase):
    def setUp(self) -> None:
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        self.root = Path(temp_dir.name)
        self.vault = self.root / "vault"
        self.db_path = self.root / "knowledge_steward.sqlite3"
        initialize_index_db(self.db_path)
        self.connection = connect_sqlite(self.db_path)
        self.addCleanup(self.connection.close)
        write_notes(self.vault, NOTE_TEXTS)
        self._ticks = 0

    # 时间：每次调用往后走 1.5 秒，延迟是确定的。
    def tick(self) -> datetime:
        self._ticks += 1
        return T0 + timedelta(milliseconds=1500 * self._ticks)

    def save(self, proposal: RelationProposal, *, thread_id: str = "job_thread_w5a") -> RelationProposal:
        with self.connection:
            save_relation_proposal(self.connection, proposal=proposal, thread_id=thread_id)
        return proposal

    def save_standard(self, proposal_id: str = "prop_w5a") -> RelationProposal:
        return self.save(standard_builder(proposal_id).build())

    def decide(self, proposal_id: str, decisions, *, reviewer: str = "human", now: datetime | None = None):
        if isinstance(decisions, Mapping):
            decisions = [ItemDecision(item_id=key, decision=value) for key, value in decisions.items()]
        return submit_decision(
            self.connection,
            proposal_id=proposal_id,
            request=ProposalDecisionRequest(reviewer=reviewer, decisions=list(decisions)),
            vault_dir=self.vault,
            now=now or self.tick(),
        )

    def approve_all(self, proposal: RelationProposal):
        return self.decide(
            proposal.proposal_id,
            {item.item_id: Decision.APPROVE for item in proposal.items if item.status == ItemStatus.PENDING},
        )

    def next(self, proposal_id: str, *, now: datetime | None = None):
        return next_step(self.connection, proposal_id=proposal_id, now=now or self.tick())

    def ack(self, step_id: str, outcome: StepOutcome, *, now: datetime | None = None, **fields):
        return ack_step(
            self.connection,
            step_id=step_id,
            request=StepAckRequest(outcome=outcome, **fields),
            now=now or self.tick(),
        )

    def ack_applied(self, step: WritebackStep, **fields):
        return self.ack(
            step.step_id,
            StepOutcome.APPLIED,
            observed_fingerprint=step.base_fingerprint,
            after_fingerprint=written_fp(step.step_id),
            **fields,
        )

    def items(self, proposal_id: str) -> dict[str, ProposalItem]:
        proposal = load_relation_proposal(self.connection, proposal_id)
        return {item.item_id: item for item in proposal.items}

    def status_of(self, proposal_id: str) -> dict[str, tuple[ItemStatus, str | None]]:
        return {item_id: (item.status, item.status_detail) for item_id, item in self.items(proposal_id).items()}

    def proposal_status(self, proposal_id: str) -> ProposalStatus:
        return load_relation_proposal(self.connection, proposal_id).status

    def audit_rows(self, event: str | None = None) -> list[sqlite3.Row]:
        rows = self.connection.execute("SELECT * FROM audit_log ORDER BY created_at, rowid;").fetchall()
        if event is None:
            return rows
        return [row for row in rows if json.loads(row["model_info_json"]).get("event") == event]

    def snapshot(self) -> dict[str, list[tuple]]:
        return {
            table: [tuple(row) for row in self.connection.execute(f"SELECT * FROM {table} ORDER BY rowid;")]
            for table in SNAPSHOT_TABLES
        }

    def assertValidation(self, rule: str, call: Callable[[], object]) -> None:
        with self.assertRaises(WritebackValidationError) as context:
            call()
        self.assertEqual(context.exception.rule, rule)

    def run_to_end(self, proposal_id: str) -> list[WritebackStep]:
        """一直取下一步并回报“已写入”，直到没有步骤；返回下发过的步骤。"""
        dispatched: list[WritebackStep] = []
        while True:
            response = self.next(proposal_id)
            if response.step is None:
                return dispatched
            dispatched.append(response.step)
            self.ack_applied(response.step)


# ---------------------------------------------------------------- 提交决定：校验


class DecisionValidationTests(ServiceTestCase):
    def test_missing_or_non_relation_proposal_is_not_found(self) -> None:
        save_proposal(
            self.connection,
            thread_id="thread_legacy",
            proposal=Proposal(proposal_id="prop_legacy", action_type=WorkflowAction.INGEST_STEWARD,
                              target_note_path="a.md", summary="旧提案"),
            approval_required=True,
        )
        self.connection.commit()
        for proposal_id in ("prop_missing", "prop_legacy"):
            with self.subTest(proposal_id=proposal_id):
                with self.assertRaises(WritebackNotFound):
                    self.decide(proposal_id, {})
                with self.assertRaises(WritebackNotFound):
                    self.next(proposal_id)
        with self.assertRaises(WritebackNotFound):
            self.ack("step_missing", StepOutcome.STALE)
        self.assertFalse(self.connection.in_transaction)

    def test_decision_must_cover_exactly_the_pending_items(self) -> None:
        proposal = self.save_standard()
        link_id, merge_id, supersede_id, none_id = (item.item_id for item in proposal.items)
        before = self.snapshot()
        cases = {
            "missing_decision": {link_id: Decision.APPROVE, merge_id: Decision.APPROVE},
            "unknown_item": {link_id: Decision.APPROVE, merge_id: Decision.APPROVE,
                             supersede_id: Decision.APPROVE, "item_other": Decision.REJECT},
            "item_not_pending": {link_id: Decision.APPROVE, merge_id: Decision.APPROVE,
                                 supersede_id: Decision.APPROVE, none_id: Decision.REJECT},
        }
        for rule, decisions in cases.items():
            with self.subTest(rule=rule):
                self.assertValidation(rule, lambda: self.decide(proposal.proposal_id, decisions))
        duplicate = [
            ItemDecision(item_id=link_id, decision=Decision.APPROVE),
            ItemDecision(item_id=merge_id, decision=Decision.REJECT),
            ItemDecision(item_id=supersede_id, decision=Decision.SKIP),
            ItemDecision(item_id=link_id, decision=Decision.REJECT),
        ]
        self.assertValidation("duplicate_item", lambda: self.decide(proposal.proposal_id, duplicate))
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.proposal_status(proposal.proposal_id), ProposalStatus.PENDING)

    def test_only_approve_may_carry_an_edited_draft(self) -> None:
        proposal = self.save_standard()
        link_id, merge_id, supersede_id, _ = (item.item_id for item in proposal.items)
        before = self.snapshot()
        for decision in (Decision.REJECT, Decision.SKIP):
            with self.subTest(decision=decision):
                request = [
                    ItemDecision(item_id=link_id, decision=decision, draft_edited="改过的说明"),
                    ItemDecision(item_id=merge_id, decision=Decision.APPROVE),
                    ItemDecision(item_id=supersede_id, decision=Decision.APPROVE),
                ]
                self.assertValidation("draft_on_non_approve", lambda: self.decide(proposal.proposal_id, request))
        self.assertEqual(self.snapshot(), before)

    def test_invalid_draft_is_a_validation_error_and_nothing_is_written(self) -> None:
        proposal = self.save_standard()
        link_id, merge_id, supersede_id, _ = (item.item_id for item in proposal.items)
        before = self.snapshot()
        cases = {
            "draft_link_multiline": (link_id, "第一行\n第二行"),
            "draft_contains_marker": (merge_id, "合并稿 %%ks:op_0123456789ab%%"),
            "draft_script_tag": (merge_id, "合并稿 <script>alert(1)</script>"),
            "draft_contains_placeholder": (link_id, "说明 {{draft}}"),
        }
        for rule, (edited_item, draft) in cases.items():
            with self.subTest(rule=rule):
                request = [
                    ItemDecision(item_id=item_id, decision=Decision.APPROVE,
                                 draft_edited=draft if item_id == edited_item else None)
                    for item_id in (link_id, merge_id, supersede_id)
                ]
                self.assertValidation(rule, lambda: self.decide(proposal.proposal_id, request))
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(load_steps(self.connection, proposal.proposal_id), [])

    def test_edited_draft_on_item_without_placeholder_is_rejected(self) -> None:
        # 补定（多拒）：条目的操作里没有 {{draft}} 时改过的稿子不会被写进去，不接受。
        proposal = self.save_standard()
        link_id, merge_id, supersede_id, _ = (item.item_id for item in proposal.items)
        before = self.snapshot()
        request = [
            ItemDecision(item_id=link_id, decision=Decision.APPROVE),
            ItemDecision(item_id=merge_id, decision=Decision.APPROVE),
            ItemDecision(item_id=supersede_id, decision=Decision.APPROVE, draft_edited="写不进去的稿子"),
        ]
        self.assertValidation("draft_not_used", lambda: self.decide(proposal.proposal_id, request))
        self.assertEqual(self.snapshot(), before)

    def test_pending_proposal_with_already_decided_items_conflicts(self) -> None:
        proposal = self.save_standard()
        with self.connection:
            update_item(self.connection, proposal.items[0].item_id, status=ItemStatus.APPROVED)
        before = self.snapshot()
        with self.assertRaises(WritebackConflict):
            self.approve_all(proposal)
        self.assertEqual(self.snapshot(), before)


# ---------------------------------------------------------------- 提交决定：记录、幂等、冲突


class DecisionRecordingTests(ServiceTestCase):
    def test_reject_and_skip_are_recorded_with_time_and_duration(self) -> None:
        proposal = self.save_standard()
        link_id, merge_id, supersede_id, none_id = (item.item_id for item in proposal.items)
        decided_at = T0 + timedelta(minutes=3)
        response = self.decide(
            proposal.proposal_id,
            [
                ItemDecision(item_id=link_id, decision=Decision.REJECT, decision_ms=1200),
                ItemDecision(item_id=merge_id, decision=Decision.SKIP, decision_ms=800),
                ItemDecision(item_id=supersede_id, decision=Decision.APPROVE, decision_ms=0),
            ],
            now=decided_at,
        )
        self.assertEqual(response.proposal_status, ProposalStatus.EXECUTING)
        self.assertEqual(
            [(view.item_id, view.status, view.status_detail) for view in response.items],
            [
                (link_id, ItemStatus.REJECTED, None),
                (merge_id, ItemStatus.SKIPPED, None),
                (supersede_id, ItemStatus.APPROVED, None),
                (none_id, ItemStatus.RECORDED, None),
            ],
        )
        rows = {
            row["item_id"]: row
            for row in self.connection.execute("SELECT * FROM proposal_item WHERE proposal_id = ?;",
                                               (proposal.proposal_id,))
        }
        self.assertEqual((rows[link_id]["status"], rows[link_id]["decision_ms"]), ("rejected", 1200))
        self.assertEqual((rows[merge_id]["status"], rows[merge_id]["decision_ms"]), ("skipped", 800))
        self.assertEqual(rows[supersede_id]["decision_ms"], 0)
        for item_id in (link_id, merge_id, supersede_id):
            self.assertEqual(datetime.fromisoformat(rows[item_id]["decided_at"]), decided_at)
        # “不动”的条目不参与决定。
        self.assertIsNone(rows[none_id]["decided_at"])
        self.assertEqual(rows[none_id]["status"], "recorded")
        loaded = load_relation_proposal(self.connection, proposal.proposal_id)
        self.assertEqual((loaded.decided_at, loaded.finished_at), (decided_at, None))

    def test_edited_draft_goes_into_the_final_text(self) -> None:
        proposal = self.save_standard()
        link_id, merge_id, supersede_id, _ = (item.item_id for item in proposal.items)
        edited_link = "用户改过的区别说明"
        edited_merge = "用户改过的合并稿。\n\n- 第二段"
        self.decide(
            proposal.proposal_id,
            [
                ItemDecision(item_id=link_id, decision=Decision.APPROVE, draft_edited=edited_link),
                ItemDecision(item_id=merge_id, decision=Decision.APPROVE, draft_edited=edited_merge),
                ItemDecision(item_id=supersede_id, decision=Decision.APPROVE),
            ],
        )
        ops = {op.op_id: op for step in load_steps(self.connection, proposal.proposal_id) for op in step.ops}
        link_ops = [op for op in ops.values() if op.item_id == link_id]
        self.assertEqual(len(link_ops), 2)
        for op in link_ops:
            self.assertIn(edited_link, op.text)
            self.assertNotIn(LINK_DRAFT, op.text)
            self.assertNotIn("{{draft}}", op.text)
            self.assertIn(marker_token(op.op_id), op.text)
        merge_body = next(op for op in ops.values() if op.kind == OpKind.MERGE_BODY)
        self.assertTrue(merge_body.text.endswith(edited_merge))
        items = self.items(proposal.proposal_id)
        self.assertEqual((items[link_id].draft_edited, items[merge_id].draft_edited),
                         (edited_link, edited_merge))
        self.assertIsNone(items[supersede_id].draft_edited)

    def test_original_draft_is_used_without_an_edit(self) -> None:
        proposal = self.save_standard()
        self.approve_all(proposal)
        link_ops = [
            op for step in load_steps(self.connection, proposal.proposal_id) for op in step.ops
            if op.item_id == proposal.items[0].item_id
        ]
        self.assertTrue(all(LINK_DRAFT in op.text for op in link_ops))

    def test_same_decision_resubmitted_returns_same_result_without_new_audit(self) -> None:
        proposal = self.save_standard()
        link_id, merge_id, supersede_id, _ = (item.item_id for item in proposal.items)
        first_request = [
            ItemDecision(item_id=link_id, decision=Decision.APPROVE, draft_edited="改过的说明", decision_ms=10),
            ItemDecision(item_id=merge_id, decision=Decision.REJECT),
            ItemDecision(item_id=supersede_id, decision=Decision.APPROVE),
        ]
        first = self.decide(proposal.proposal_id, first_request)
        before = self.snapshot()
        # 同样的内容（顺序不同、耗时和审批人不同）→ 原样返回，什么都不写。
        again_request = [
            ItemDecision(item_id=supersede_id, decision=Decision.APPROVE, decision_ms=99),
            ItemDecision(item_id=merge_id, decision=Decision.REJECT),
            ItemDecision(item_id=link_id, decision=Decision.APPROVE, draft_edited="改过的说明"),
        ]
        second = self.decide(proposal.proposal_id, again_request, reviewer="someone")
        self.assertEqual(second, first)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(len(self.audit_rows("relation_decision")), 1)

        # 执行到一半再重复提交：返回当前状态，仍然不写。
        self.ack_applied(self.next(proposal.proposal_id).step)
        before = self.snapshot()
        third = self.decide(proposal.proposal_id, first_request)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(third.proposal_status, ProposalStatus.EXECUTING)
        self.assertEqual(third.items[2].status, ItemStatus.APPLIED)

    def test_different_decision_after_deciding_conflicts(self) -> None:
        proposal = self.save_standard()
        link_id, merge_id, supersede_id, _ = (item.item_id for item in proposal.items)
        self.decide(proposal.proposal_id, {link_id: Decision.APPROVE, merge_id: Decision.REJECT,
                                           supersede_id: Decision.APPROVE})
        before = self.snapshot()
        variants = {
            "other decision": [ItemDecision(item_id=link_id, decision=Decision.APPROVE),
                               ItemDecision(item_id=merge_id, decision=Decision.SKIP),
                               ItemDecision(item_id=supersede_id, decision=Decision.APPROVE)],
            "added draft": [ItemDecision(item_id=link_id, decision=Decision.APPROVE, draft_edited="新说明"),
                            ItemDecision(item_id=merge_id, decision=Decision.REJECT),
                            ItemDecision(item_id=supersede_id, decision=Decision.APPROVE)],
            "fewer items": [ItemDecision(item_id=link_id, decision=Decision.APPROVE)],
        }
        for name, decisions in variants.items():
            with self.subTest(variant=name):
                with self.assertRaises(WritebackConflict):
                    self.decide(proposal.proposal_id, decisions)
        self.assertEqual(self.snapshot(), before)

    def test_user_rejecting_everything_finishes_as_done_without_steps(self) -> None:
        proposal = self.save_standard()
        now = self.tick()
        response = self.decide(
            proposal.proposal_id,
            {item.item_id: Decision.REJECT for item in proposal.items if item.status == ItemStatus.PENDING},
            now=now,
        )
        self.assertEqual(response.proposal_status, ProposalStatus.DONE)
        self.assertEqual(load_steps(self.connection, proposal.proposal_id), [])
        loaded = load_relation_proposal(self.connection, proposal.proposal_id)
        self.assertEqual((loaded.decided_at, loaded.finished_at), (now, now))
        self.assertEqual(self.next(proposal.proposal_id).step, None)
        (row,) = self.audit_rows("relation_decision")
        self.assertEqual(row["approval_status"], "rejected")


# ---------------------------------------------------------------- 生成时就编译失败的条目（审查后的补充）


class GenerationFailedItemTests(ServiceTestCase):
    """待审提案里有 W6a 编译器在生成时就标成失败的条目：状态 failed、没有操作、没有决定时间，只展示。"""

    FAILED_STATE = (ItemStatus.FAILED, "locate_failed:old", [], None)

    def save_with_failed_item(self, proposal_id: str = "prop_gen_failed") -> tuple[str, str, str]:
        builder = ProposalBuilder(proposal_id)
        link = builder.link(OLD_METRIC, new_anchor="本月改用滚动三十天统计。", old_anchor="- 来源：周报")
        failed = builder.add_item(Relation.MERGE, OLD_REVIEW, None, status=ItemStatus.FAILED)
        builder.items[-1] = builder.items[-1].model_copy(update={"status_detail": "locate_failed:old"})
        supersede = builder.supersede(OLD_ARCHIVE, anchor="## 复盘习惯")
        self.save(builder.build())
        return link, failed, supersede

    def failed_state(self, proposal_id: str, item_id: str) -> tuple:
        item = self.items(proposal_id)[item_id]
        decided_at = load_item_decided_at(self.connection, proposal_id)[item_id]
        return (item.status, item.status_detail, item.ops, decided_at)

    def test_deciding_only_pending_items_works_and_writing_all_of_them_is_done(self) -> None:
        link, failed, supersede = self.save_with_failed_item()
        self.assertEqual(self.failed_state("prop_gen_failed", failed), self.FAILED_STATE)
        response = self.decide("prop_gen_failed", {link: Decision.APPROVE, supersede: Decision.APPROVE})
        self.assertEqual(response.proposal_status, ProposalStatus.EXECUTING)
        views = {view.item_id: (view.status, view.status_detail) for view in response.items}
        self.assertEqual(views[failed], (ItemStatus.FAILED, "locate_failed:old"))
        self.assertEqual(self.failed_state("prop_gen_failed", failed), self.FAILED_STATE)
        # 它没有操作，不进任何一步。
        op_items = {op.item_id for step in load_steps(self.connection, "prop_gen_failed") for op in step.ops}
        self.assertEqual(op_items, {link, supersede})

        dispatched = self.run_to_end("prop_gen_failed")
        self.assertEqual([step.note_path for step in dispatched], [OLD_ARCHIVE, OLD_METRIC, NEW_NOTE])
        self.assertEqual(self.proposal_status("prop_gen_failed"), ProposalStatus.DONE)
        statuses = self.status_of("prop_gen_failed")
        self.assertEqual((statuses[link], statuses[supersede]), ((ItemStatus.APPLIED, None),) * 2)
        self.assertEqual(self.failed_state("prop_gen_failed", failed), self.FAILED_STATE)

    def test_rejecting_every_pending_item_is_done(self) -> None:
        link, failed, supersede = self.save_with_failed_item()
        response = self.decide("prop_gen_failed", {link: Decision.REJECT, supersede: Decision.SKIP})
        self.assertEqual(response.proposal_status, ProposalStatus.DONE)
        self.assertEqual(load_steps(self.connection, "prop_gen_failed"), [])
        self.assertEqual(self.failed_state("prop_gen_failed", failed), self.FAILED_STATE)

    def test_every_approved_item_going_stale_while_executing_is_stale(self) -> None:
        link, failed, supersede = self.save_with_failed_item()
        self.decide("prop_gen_failed", {link: Decision.APPROVE, supersede: Decision.APPROVE})
        for _ in range(2):  # 旧复盘、指标两步都作废
            step = self.next("prop_gen_failed").step
            self.ack(step.step_id, StepOutcome.STALE, observed_fingerprint=fingerprint(f"改过 {step.note_path}"))
        final = self.next("prop_gen_failed")  # 新笔记那一步全被跳过
        self.assertEqual((final.proposal_status, final.step), (ProposalStatus.STALE, None))
        statuses = self.status_of("prop_gen_failed")
        self.assertEqual((statuses[link], statuses[supersede]), ((ItemStatus.STALE, "step_stale"),) * 2)
        self.assertEqual(self.failed_state("prop_gen_failed", failed), self.FAILED_STATE)

    def test_every_approved_item_stale_at_decision_is_stale(self) -> None:
        link, failed, supersede = self.save_with_failed_item()
        write_notes(self.vault, {NEW_NOTE: NOTE_TEXTS[NEW_NOTE] + "用户后来加的一行。\n"})
        response = self.decide("prop_gen_failed", {link: Decision.APPROVE, supersede: Decision.APPROVE})
        self.assertEqual(response.proposal_status, ProposalStatus.STALE)
        self.assertEqual(self.failed_state("prop_gen_failed", failed), self.FAILED_STATE)

    def test_deciding_a_generation_failed_item_is_a_validation_error(self) -> None:
        link, failed, supersede = self.save_with_failed_item()
        before = self.snapshot()
        for decision in (Decision.APPROVE, Decision.REJECT, Decision.SKIP):
            with self.subTest(decision=decision):
                request = {link: Decision.APPROVE, failed: decision, supersede: Decision.APPROVE}
                self.assertValidation("item_not_pending", lambda: self.decide("prop_gen_failed", request))
        self.assertEqual(self.snapshot(), before)

    def test_pending_proposal_with_items_in_other_states_still_conflicts(self) -> None:
        cases = {
            "approved": dict(status=ItemStatus.APPROVED),
            "applied": dict(status=ItemStatus.APPLIED),
            "stale": dict(status=ItemStatus.STALE),
            "partial": dict(status=ItemStatus.PARTIAL),
            "rejected": dict(status=ItemStatus.REJECTED),
            # failed 但不像生成时失败的：有决定时间，或者带着操作。
            "failed_with_decided_at": dict(status=ItemStatus.FAILED, decided_at=T0),
            "failed_with_ops": dict(status=ItemStatus.FAILED),
        }
        for name, fields in cases.items():
            with self.subTest(case=name):
                proposal_id = f"prop_odd_{name}"
                link, _, supersede = self.save_with_failed_item(proposal_id)
                with self.connection:
                    update_item(self.connection, link, **fields)
                before = self.snapshot()
                with self.assertRaises(WritebackConflict):
                    self.decide(proposal_id, {supersede: Decision.APPROVE})
                self.assertEqual(self.snapshot(), before)


# ---------------------------------------------------------------- 提前拦过期


class EarlyStaleTests(ServiceTestCase):
    def test_changed_new_note_makes_every_approved_item_stale(self) -> None:
        proposal = self.save_standard()
        link_id, merge_id, supersede_id, none_id = (item.item_id for item in proposal.items)
        write_notes(self.vault, {NEW_NOTE: NOTE_TEXTS[NEW_NOTE].replace("滚动三十天", "滚动四十天")})
        response = self.decide(proposal.proposal_id, {link_id: Decision.APPROVE, merge_id: Decision.REJECT,
                                                      supersede_id: Decision.APPROVE})
        self.assertEqual(response.proposal_status, ProposalStatus.STALE)
        self.assertEqual(
            self.status_of(proposal.proposal_id),
            {
                link_id: (ItemStatus.STALE, "new_note_changed"),
                merge_id: (ItemStatus.REJECTED, None),
                # 旧笔记没变，但新笔记变了 → 整份作废。
                supersede_id: (ItemStatus.STALE, "new_note_changed"),
                none_id: (ItemStatus.RECORDED, None),
            },
        )
        self.assertEqual(load_steps(self.connection, proposal.proposal_id), [])
        self.assertIsNotNone(load_relation_proposal(self.connection, proposal.proposal_id).finished_at)
        self.assertEqual(len(self.audit_rows("relation_decision")), 1)

    def test_changed_old_note_only_affects_items_on_that_note(self) -> None:
        proposal = self.save_standard()
        link_id, merge_id, supersede_id, _ = (item.item_id for item in proposal.items)
        write_notes(self.vault, {OLD_REVIEW: NOTE_TEXTS[OLD_REVIEW] + "用户后来加的一行。\n"})
        response = self.approve_all(proposal)
        self.assertEqual(response.proposal_status, ProposalStatus.EXECUTING)
        statuses = self.status_of(proposal.proposal_id)
        self.assertEqual(statuses[merge_id], (ItemStatus.STALE, "old_note_changed"))
        self.assertEqual(statuses[link_id], (ItemStatus.APPROVED, None))
        self.assertEqual(statuses[supersede_id], (ItemStatus.APPROVED, None))
        steps = load_steps(self.connection, proposal.proposal_id)
        self.assertEqual([step.note_path for step in steps], [OLD_ARCHIVE, OLD_METRIC, NEW_NOTE])
        self.assertEqual({op.item_id for op in steps[-1].ops}, {link_id})

    def test_blank_lines_and_marker_lines_are_not_changes(self) -> None:
        proposal = self.save_standard()
        write_notes(
            self.vault,
            {
                NEW_NOTE: "\n\n" + NOTE_TEXTS[NEW_NOTE].replace("\n\n", "\n \n\t\n　\n")
                          + "> [!info] 别的提案写的 %%ks:op_0123456789ab%%\n\n",
                OLD_METRIC: NOTE_TEXTS[OLD_METRIC].replace("## 指标口径\n", "## 指标口径\n%%ks:op_ba9876543210%%\n\n\n"),
            },
        )
        response = self.approve_all(proposal)
        self.assertEqual(response.proposal_status, ProposalStatus.EXECUTING)
        self.assertTrue(all(view.status in (ItemStatus.APPROVED, ItemStatus.RECORDED) for view in response.items))
        self.assertEqual(len(load_steps(self.connection, proposal.proposal_id)), 4)

    def test_missing_or_undecodable_file_counts_as_changed(self) -> None:
        first = self.save_standard("prop_missing_old")
        (self.vault / OLD_ARCHIVE).unlink()
        self.approve_all(first)
        self.assertEqual(self.status_of(first.proposal_id)[first.items[2].item_id],
                         (ItemStatus.STALE, "old_note_changed"))

        second = self.save_standard("prop_bad_utf8")
        (self.vault / NEW_NOTE).write_bytes(NOTE_TEXTS[NEW_NOTE].encode("utf-8") + b"\xff\xfe")
        response = self.approve_all(second)
        self.assertEqual(response.proposal_status, ProposalStatus.STALE)
        self.assertEqual({view.status_detail for view in response.items if view.status == ItemStatus.STALE},
                         {"new_note_changed"})

        third = self.save_standard("prop_missing_new")
        (self.vault / NEW_NOTE).unlink()
        self.assertEqual(self.approve_all(third).proposal_status, ProposalStatus.STALE)
        for proposal in (second, third):
            self.assertEqual(load_steps(self.connection, proposal.proposal_id), [])

    def test_note_outside_the_vault_counts_as_changed(self) -> None:
        # 补定（多拒）：路径不是规范的库内相对路径（含 ..、绝对路径）时读不到指纹，按“变了”处理。
        outside = "../outside.md"
        texts = {**NOTE_TEXTS, outside: "## 外面\n不在库里的笔记。\n"}
        write_notes(self.vault, {outside: texts[outside]})
        self.assertTrue((self.root / "outside.md").exists())
        builder = ProposalBuilder("prop_outside", texts)
        item_id = builder.supersede(outside, anchor="## 外面")
        self.decide(self.save(builder.build()).proposal_id, {item_id: Decision.APPROVE})
        self.assertEqual(self.status_of("prop_outside")[item_id], (ItemStatus.STALE, "old_note_changed"))
        self.assertEqual(load_steps(self.connection, "prop_outside"), [])


# ---------------------------------------------------------------- 建步骤


class StepPlanningTests(ServiceTestCase):
    def test_steps_put_old_notes_by_path_first_and_the_new_note_last(self) -> None:
        proposal = self.save_standard()
        link_id, merge_id, supersede_id, _ = (item.item_id for item in proposal.items)
        self.approve_all(proposal)
        steps = load_steps(self.connection, proposal.proposal_id)
        self.assertEqual([step.seq for step in steps], [0, 1, 2, 3])
        self.assertEqual([step.note_path for step in steps], [OLD_ARCHIVE, OLD_REVIEW, OLD_METRIC, NEW_NOTE])
        self.assertEqual(sorted([OLD_ARCHIVE, OLD_REVIEW, OLD_METRIC]), [OLD_ARCHIVE, OLD_REVIEW, OLD_METRIC])
        recorded = {note.note_path: note.base_fingerprint for note in proposal.notes}
        for step in steps:
            with self.subTest(step=step.note_path):
                self.assertEqual(step.step_id, step_id_for(proposal.proposal_id, step.note_path))
                expected_id = "step_" + hashlib.sha256(
                    f"{proposal.proposal_id}:{step.note_path}".encode("utf-8")).hexdigest()[:12]
                self.assertEqual(step.step_id, expected_id)
                self.assertEqual(step.base_fingerprint, recorded[step.note_path])
                self.assertEqual(step.status, StepStatus.PLANNED)
                self.assertTrue(all(op.status == OpStatus.PLANNED for op in step.ops))
                for op in step.ops:
                    self.assertEqual(op.op_id, derive_op_id(proposal.proposal_id, op.item_id, op.note_path))
        # 新笔记那一步：按条目序号（互链 0 在合并 1 前面）。
        self.assertEqual([(op.item_id, op.kind) for op in steps[-1].ops],
                         [(link_id, OpKind.LINK), (merge_id, OpKind.MERGED_MARKER)])
        self.assertEqual([op.item_id for op in steps[0].ops], [supersede_id])
        self.assertEqual(self.proposal_status(proposal.proposal_id), ProposalStatus.EXECUTING)

    def test_ops_inside_a_step_follow_item_ordinal_then_order_within_item(self) -> None:
        builder = ProposalBuilder("prop_order")
        # 序号 0 的条目在新笔记靠后的行，序号 1 的在靠前的行：步骤里仍按序号排。
        first = builder.link(OLD_METRIC, new_anchor="每周五写复盘。", old_anchor="- 来源：周报")
        second = builder.supersede(OLD_ARCHIVE, anchor="## 复盘习惯")
        builder.items[1] = builder.items[1].model_copy(update={"ops": [
            *builder.items[1].ops,
            builder.op(second, NEW_NOTE, OpKind.LINK, "# 新想法", "> [!info] 相关 <M>"),
        ]})
        proposal = self.save(builder.build())
        self.approve_all(proposal)
        new_step = load_steps(self.connection, proposal.proposal_id)[-1]
        self.assertEqual([op.item_id for op in new_step.ops], [first, second])

    def test_step_ids_and_op_ids_are_deterministic(self) -> None:
        proposal = self.save_standard()
        self.approve_all(proposal)
        first = [step.to_contract() for step in load_steps(self.connection, proposal.proposal_id)]

        other_db = self.root / "other.sqlite3"
        initialize_index_db(other_db)
        other = connect_sqlite(other_db)
        try:
            with other:
                save_relation_proposal(other, proposal=standard_builder().build(), thread_id="job_other")
            submit_decision(
                other,
                proposal_id=proposal.proposal_id,
                request=ProposalDecisionRequest(decisions=[
                    ItemDecision(item_id=item.item_id, decision=Decision.APPROVE)
                    for item in proposal.items if item.status == ItemStatus.PENDING
                ]),
                vault_dir=self.vault,
                now=T0 + timedelta(days=1),
            )
            second = [step.to_contract() for step in load_steps(other, proposal.proposal_id)]
        finally:
            other.close()
        self.assertEqual(second, first)

    def test_op_id_not_matching_its_derivation_fails_the_item(self) -> None:
        builder = ProposalBuilder("prop_bad_id")
        item_id = builder.next_item_id()
        wrong_id = derive_op_id("prop_bad_id", item_id, "somewhere/else.md")
        builder.add_item(
            Relation.LINK,
            OLD_METRIC,
            lambda iid: [
                builder.op(iid, NEW_NOTE, OpKind.LINK, "本月改用滚动三十天统计。", "> 相关 {{draft}} <M>",
                           op_id=wrong_id),
                builder.op(iid, OLD_METRIC, OpKind.LINK, "- 来源：周报", "> 相关 {{draft}} <M>"),
            ],
            draft=LINK_DRAFT,
        )
        keep = builder.supersede(OLD_ARCHIVE, anchor="## 复盘习惯")
        proposal = self.save(builder.build())
        self.approve_all(proposal)
        self.assertEqual(self.status_of(proposal.proposal_id)[item_id], (ItemStatus.FAILED, "op_id_mismatch"))
        steps = load_steps(self.connection, proposal.proposal_id)
        self.assertEqual([step.note_path for step in steps], [OLD_ARCHIVE])
        self.assertEqual({op.item_id for step in steps for op in step.ops}, {keep})

    def test_overlapping_ranges_on_one_note_fail_the_later_item(self) -> None:
        # A：先替换 2..3，后来者在第 3 行后插入 → 后来者失败，它在新笔记上的操作也不要。
        builder = ProposalBuilder("prop_overlap_a")
        merge_id = builder.merge(OLD_REVIEW, start="每两周复盘一次。", end="记录在纸上。", marker_anchor="## 复盘")
        late_link = builder.link(OLD_REVIEW, new_anchor="每周五写复盘。", old_anchor="记录在纸上。")
        proposal = self.save(builder.build())
        self.approve_all(proposal)
        statuses = self.status_of(proposal.proposal_id)
        self.assertEqual(statuses[merge_id], (ItemStatus.APPROVED, None))
        self.assertEqual(statuses[late_link], (ItemStatus.FAILED, "overlap"))
        all_ops = [op for step in load_steps(self.connection, proposal.proposal_id) for op in step.ops]
        self.assertEqual({op.item_id for op in all_ops}, {merge_id})

        # B：先插入（第 2 行后），后来者替换 2..3 → 替换的那个失败。
        builder = ProposalBuilder("prop_overlap_b")
        early_link = builder.link(OLD_REVIEW, new_anchor="本月改用滚动三十天统计。", old_anchor="每两周复盘一次。")
        late_merge = builder.merge(OLD_REVIEW, start="每两周复盘一次。", end="记录在纸上。", marker_anchor="## 复盘")
        proposal = self.save(builder.build())
        self.approve_all(proposal)
        statuses = self.status_of(proposal.proposal_id)
        self.assertEqual(statuses[early_link], (ItemStatus.APPROVED, None))
        self.assertEqual(statuses[late_merge], (ItemStatus.FAILED, "overlap"))

        # C：两个替换范围相交（2..3 和 3..3）。
        builder = ProposalBuilder("prop_overlap_c")
        builder.merge(OLD_REVIEW, start="每两周复盘一次。", end="记录在纸上。", marker_anchor=None)
        late = builder.merge(OLD_REVIEW, start="记录在纸上。", end="记录在纸上。", marker_anchor=None)
        proposal = self.save(builder.build())
        self.approve_all(proposal)
        self.assertEqual(self.status_of(proposal.proposal_id)[late], (ItemStatus.FAILED, "overlap"))

        # D：插在替换范围前一行、两个插入在同一行，都不算重叠。
        builder = ProposalBuilder("prop_overlap_d")
        before_range = builder.link(OLD_REVIEW, new_anchor="本月改用滚动三十天统计。", old_anchor="## 复盘")
        merge = builder.merge(OLD_REVIEW, start="每两周复盘一次。", end="记录在纸上。", marker_anchor=None)
        same_line = builder.link(OLD_METRIC, new_anchor="本月改用滚动三十天统计。", old_anchor="- 来源：周报")
        proposal = self.save(builder.build())
        self.approve_all(proposal)
        statuses = self.status_of(proposal.proposal_id)
        self.assertEqual({statuses[i][0] for i in (before_range, merge, same_line)}, {ItemStatus.APPROVED})

    def test_op_outside_the_items_own_notes_fails_with_bad_note_path(self) -> None:
        builder = ProposalBuilder("prop_bad_path")
        # 0：互链的“旧笔记一侧”操作落在了别的条目的笔记上（这篇笔记在提案里有指纹）。
        foreign = builder.add_item(
            Relation.LINK,
            OLD_METRIC,
            lambda iid: [
                builder.op(iid, NEW_NOTE, OpKind.LINK, "本月改用滚动三十天统计。", "> 相关 {{draft}} <M>"),
                builder.op(iid, OLD_ARCHIVE, OpKind.LINK, "周末随手记。", "> 相关 {{draft}} <M>"),
            ],
            draft=LINK_DRAFT,
        )
        # 1：操作落在一篇提案里没有指纹的笔记上。
        unrecorded = builder.add_item(
            Relation.SUPERSEDE,
            OLD_REVIEW,
            lambda iid: [builder.op(iid, "notes/别处.md", OpKind.SUPERSEDE_MARKER, "## 别处",
                                    "> [!warning] 取代 <M>", line=1)],
        )
        # 2：条目的新章节不在提案的新笔记里（补定：按坏路径处理）。
        wrong_new = builder.add_item(
            Relation.SUPERSEDE,
            OLD_ARCHIVE,
            lambda iid: [builder.op(iid, OLD_ARCHIVE, OpKind.SUPERSEDE_MARKER, "## 复盘习惯",
                                    "> [!warning] 取代 <M>")],
            new_path=OLD_METRIC,
        )
        good = builder.supersede(OLD_ARCHIVE, anchor="## 复盘习惯")
        proposal = self.save(builder.build())
        self.approve_all(proposal)
        statuses = self.status_of(proposal.proposal_id)
        self.assertEqual(statuses[foreign], (ItemStatus.FAILED, "bad_note_path"))
        self.assertEqual(statuses[unrecorded], (ItemStatus.FAILED, "bad_note_path"))
        self.assertEqual(statuses[wrong_new], (ItemStatus.FAILED, "bad_note_path"))
        self.assertEqual(statuses[good], (ItemStatus.APPROVED, None))
        steps = load_steps(self.connection, proposal.proposal_id)
        self.assertEqual([(step.note_path, [op.item_id for op in step.ops]) for step in steps],
                         [(OLD_ARCHIVE, [good])])

    def test_invalid_template_fails_the_item_with_the_rule_name(self) -> None:
        builder = ProposalBuilder("prop_bad_template")
        no_marker = builder.add_item(
            Relation.SUPERSEDE,
            OLD_ARCHIVE,
            lambda iid: [builder.op(iid, OLD_ARCHIVE, OpKind.SUPERSEDE_MARKER, "## 复盘习惯", "> 取代，没有标记")],
        )
        wrong_primitive = builder.add_item(
            Relation.SUPERSEDE,
            OLD_REVIEW,
            lambda iid: [builder.op(iid, OLD_REVIEW, OpKind.SUPERSEDE_MARKER, "每两周复盘一次。", "> 取代 <M>",
                                    end_anchor="记录在纸上。", primitive=OpPrimitive.REPLACE_LINES)],
        )
        proposal = self.save(builder.build())
        response = self.approve_all(proposal)
        statuses = self.status_of(proposal.proposal_id)
        self.assertEqual(statuses[no_marker], (ItemStatus.FAILED, "invalid_op:missing_marker"))
        self.assertEqual(statuses[wrong_primitive], (ItemStatus.FAILED, "invalid_op:kind_primitive"))
        # 批准的条目全部没进步骤 → 直接作废。
        self.assertEqual(response.proposal_status, ProposalStatus.STALE)
        self.assertEqual(load_steps(self.connection, proposal.proposal_id), [])

    def test_two_ops_on_one_note_or_no_ops_fail_the_item(self) -> None:
        builder = ProposalBuilder("prop_two_ops")
        twice = builder.add_item(
            Relation.LINK,
            OLD_METRIC,
            lambda iid: [
                builder.op(iid, NEW_NOTE, OpKind.LINK, "本月改用滚动三十天统计。", "> 相关 {{draft}} <M>"),
                builder.op(iid, NEW_NOTE, OpKind.LINK, "每周五写复盘。", "> 相关 {{draft}} <M>"),
            ],
            draft=LINK_DRAFT,
        )
        empty = builder.add_item(Relation.LINK, OLD_METRIC, None, draft=LINK_DRAFT)
        proposal = self.save(builder.build())
        self.approve_all(proposal)
        statuses = self.status_of(proposal.proposal_id)
        self.assertEqual(statuses[twice], (ItemStatus.FAILED, "multiple_ops_on_note"))
        self.assertEqual(statuses[empty], (ItemStatus.FAILED, "no_ops"))


# ---------------------------------------------------------------- 授权


class AuthorizationTests(ServiceTestCase):
    def test_pending_proposal_has_no_steps_and_next_step_conflicts(self) -> None:
        proposal = self.save_standard()
        self.assertEqual(load_steps(self.connection, proposal.proposal_id), [])
        before = self.snapshot()
        with self.assertRaises(WritebackConflict):
            self.next(proposal.proposal_id)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(list_unconfirmed(self.connection).steps, [])

    def test_steps_only_contain_ops_of_approved_items(self) -> None:
        proposal = self.save_standard()
        link_id, merge_id, supersede_id, none_id = (item.item_id for item in proposal.items)
        self.decide(proposal.proposal_id, {link_id: Decision.REJECT, merge_id: Decision.SKIP,
                                           supersede_id: Decision.APPROVE})
        steps = load_steps(self.connection, proposal.proposal_id)
        self.assertEqual([step.note_path for step in steps], [OLD_ARCHIVE])
        op_items = {
            row["item_id"] for row in self.connection.execute(
                "SELECT item_id FROM writeback_op JOIN writeback_step USING (step_id) WHERE proposal_id = ?;",
                (proposal.proposal_id,))
        }
        self.assertEqual(op_items, {supersede_id})
        self.assertNotIn(none_id, op_items)

    def test_service_functions_have_no_auto_approval_parameters(self) -> None:
        import inspect

        expected = {
            submit_decision: ["connection", "proposal_id", "request", "vault_dir", "now"],
            next_step: ["connection", "proposal_id", "now"],
            ack_step: ["connection", "step_id", "request", "now"],
            list_unconfirmed: ["connection"],
            list_proposals: ["connection", "status"],
        }
        for function, params in expected.items():
            with self.subTest(function=function.__name__):
                self.assertEqual(list(inspect.signature(function).parameters), params)


# ---------------------------------------------------------------- 下发


class DispatchTests(ServiceTestCase):
    def test_dispatch_marks_step_and_returns_it_again_until_acked(self) -> None:
        proposal = self.save_standard()
        self.approve_all(proposal)
        first_time = self.tick()
        first = self.next(proposal.proposal_id, now=first_time)
        self.assertEqual(first.proposal_status, ProposalStatus.EXECUTING)
        self.assertEqual((first.step.seq, first.step.note_path), (0, OLD_ARCHIVE))
        stored = get_step(self.connection, first.step.step_id)
        self.assertEqual((stored.status, stored.attempts, stored.dispatched_at),
                         (StepStatus.DISPATCHED, 1, first_time))
        self.assertEqual([step.step_id for step in list_unconfirmed(self.connection).steps], [first.step.step_id])

        again = self.next(proposal.proposal_id)
        self.assertEqual(again, first)
        self.assertEqual(get_step(self.connection, first.step.step_id).attempts, 2)
        # 其余步骤没动。
        self.assertEqual([step.status for step in load_steps(self.connection, proposal.proposal_id)[1:]],
                         [StepStatus.PLANNED] * 3)

    def test_op_of_item_whose_old_step_went_stale_is_skipped_in_new_note_step(self) -> None:
        proposal = self.save_standard()
        link_id, merge_id, supersede_id, _ = (item.item_id for item in proposal.items)
        self.approve_all(proposal)
        self.ack_applied(self.next(proposal.proposal_id).step)  # 旧复盘（取代）
        review = self.next(proposal.proposal_id).step  # 复盘方法（合并稿）
        self.ack(review.step_id, StepOutcome.STALE, observed_fingerprint=fingerprint("用户改过"))
        # 合并条目的新笔记操作要到下发新笔记那一步时才跳过；它现在还是 approved 不算错，但不能停在那里。
        self.ack_applied(self.next(proposal.proposal_id).step)  # 指标（互链）
        new_step = self.next(proposal.proposal_id).step
        self.assertEqual(new_step.note_path, NEW_NOTE)
        self.assertEqual([op.item_id for op in new_step.ops], [link_id])
        stored = get_step(self.connection, new_step.step_id)
        self.assertEqual([(op.item_id, op.status) for op in stored.ops],
                         [(link_id, OpStatus.PLANNED), (merge_id, OpStatus.SKIPPED)])
        # 补充 2：下发后重算，合并条目已经是 stale，不再停在 approved。
        self.assertEqual(self.status_of(proposal.proposal_id)[merge_id], (ItemStatus.STALE, "step_stale"))
        self.assertEqual([op.op_id for op in list_unconfirmed(self.connection).steps[0].ops],
                         [new_step.ops[0].op_id])

        self.ack_applied(new_step)
        statuses = self.status_of(proposal.proposal_id)
        self.assertEqual(statuses[link_id], (ItemStatus.APPLIED, None))
        self.assertEqual(statuses[supersede_id], (ItemStatus.APPLIED, None))
        self.assertEqual(statuses[merge_id], (ItemStatus.STALE, "step_stale"))
        self.assertEqual(self.proposal_status(proposal.proposal_id), ProposalStatus.PARTIAL)

    def test_step_whose_ops_are_all_skipped_is_skipped_and_dispatch_moves_on(self) -> None:
        proposal = self.save_standard()
        _, merge_id, _, _ = (item.item_id for item in proposal.items)
        self.decide(proposal.proposal_id, {proposal.items[0].item_id: Decision.REJECT, merge_id: Decision.APPROVE,
                                           proposal.items[2].item_id: Decision.REJECT})
        review = self.next(proposal.proposal_id).step
        self.ack(review.step_id, StepOutcome.FAILED, observed_fingerprint=review.base_fingerprint,
                 error_code=StepErrorCode.ANCHOR_MISMATCH, error="第 2 行原文对不上")
        finish_time = self.tick()
        final = self.next(proposal.proposal_id, now=finish_time)
        self.assertIsNone(final.step)
        self.assertEqual(final.proposal_status, ProposalStatus.STALE)
        new_step = load_steps(self.connection, proposal.proposal_id)[-1]
        self.assertEqual((new_step.note_path, new_step.status), (NEW_NOTE, StepStatus.SKIPPED))
        self.assertEqual([op.status for op in new_step.ops], [OpStatus.SKIPPED])
        self.assertEqual(self.status_of(proposal.proposal_id)[merge_id],
                         (ItemStatus.FAILED, "step_failed:anchor_mismatch"))
        self.assertEqual(load_relation_proposal(self.connection, proposal.proposal_id).finished_at, finish_time)

    def test_dispatch_continues_past_a_skipped_step_to_the_next_one(self) -> None:
        # 只测下发循环本身：用存储函数直接摆一份计划（决定流程不会产生这种形状）。
        builder = ProposalBuilder("prop_loop")
        a = builder.link(OLD_METRIC, new_anchor="本月改用滚动三十天统计。", old_anchor="- 来源：周报")
        b = builder.supersede(OLD_ARCHIVE, anchor="## 复盘习惯")
        proposal = self.save(builder.build())
        link_ops = proposal.items[0].ops
        a_metric = link_ops[1].model_copy(update={"text": link_ops[1].text.replace("{{draft}}", "x")})
        a_review = builder.op(a, OLD_REVIEW, OpKind.LINK, "## 复盘", "> 相关 <M>")
        b_archive = proposal.items[1].ops[0]
        fps = {path: fingerprint(text) for path, text in NOTE_TEXTS.items()}
        steps = [
            WritebackStep(step_id="step_loop_0", proposal_id="prop_loop", seq=0, note_path=OLD_METRIC,
                          base_fingerprint=fps[OLD_METRIC], ops=[a_metric]),
            WritebackStep(step_id="step_loop_1", proposal_id="prop_loop", seq=1, note_path=OLD_REVIEW,
                          base_fingerprint=fps[OLD_REVIEW], ops=[a_review]),
            WritebackStep(step_id="step_loop_2", proposal_id="prop_loop", seq=2, note_path=OLD_ARCHIVE,
                          base_fingerprint=fps[OLD_ARCHIVE], ops=[b_archive]),
        ]
        with self.connection:
            insert_steps(self.connection, steps)
            update_item(self.connection, a, status=ItemStatus.APPROVED)
            update_item(self.connection, b, status=ItemStatus.APPROVED)
            set_proposal_status(self.connection, "prop_loop", ProposalStatus.EXECUTING, decided_at=T0)
        self.next("prop_loop")
        self.ack("step_loop_0", StepOutcome.STALE, observed_fingerprint=fingerprint("变了"))
        response = self.next("prop_loop")
        self.assertEqual(response.step.step_id, "step_loop_2")
        self.assertEqual(get_step(self.connection, "step_loop_1").status, StepStatus.SKIPPED)
        self.assertEqual(self.status_of("prop_loop")[a], (ItemStatus.STALE, "step_stale"))

    def test_no_steps_left_returns_the_final_status(self) -> None:
        proposal = self.save_standard()
        self.approve_all(proposal)
        dispatched = self.run_to_end(proposal.proposal_id)
        self.assertEqual(len(dispatched), 4)
        before = self.snapshot()
        response = self.next(proposal.proposal_id)
        self.assertEqual((response.proposal_status, response.step), (ProposalStatus.DONE, None))
        self.assertEqual(self.snapshot(), before)


# ---------------------------------------------------------------- 回报


class AckTests(ServiceTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.proposal = self.save_standard()
        self.link_id, self.merge_id, self.supersede_id, _ = (item.item_id for item in self.proposal.items)
        self.approve_all(self.proposal)
        self.step = self.next(self.proposal.proposal_id).step  # 旧复盘：只有取代条目的一个操作

    def test_applied_marks_step_ops_and_items(self) -> None:
        ack_time = self.tick()
        after = written_fp("archive")
        response = self.ack(self.step.step_id, StepOutcome.APPLIED, now=ack_time,
                            observed_fingerprint=self.step.base_fingerprint, after_fingerprint=after)
        self.assertEqual((response.step_id, response.step_status, response.proposal_status),
                         (self.step.step_id, StepStatus.APPLIED, ProposalStatus.EXECUTING))
        stored = get_step(self.connection, self.step.step_id)
        self.assertEqual(
            (stored.observed_fingerprint, stored.after_fingerprint, stored.acked_at, stored.error_code),
            (self.step.base_fingerprint, after, ack_time, None),
        )
        self.assertEqual([op.status for op in stored.ops], [OpStatus.APPLIED])
        views = {view.item_id: (view.status, view.status_detail) for view in response.items}
        self.assertEqual(views[self.supersede_id], (ItemStatus.APPLIED, None))
        self.assertEqual(views[self.link_id], (ItemStatus.APPROVED, None))

    def test_already_applied_takes_observed_fingerprint_as_after(self) -> None:
        observed = written_fp("already")
        response = self.ack(self.step.step_id, StepOutcome.ALREADY_APPLIED, observed_fingerprint=observed)
        self.assertEqual(response.step_status, StepStatus.APPLIED)
        stored = get_step(self.connection, self.step.step_id)
        self.assertEqual((stored.observed_fingerprint, stored.after_fingerprint), (observed, observed))
        (row,) = self.audit_rows("relation_step_ack")
        self.assertEqual((row["after_hash"], row["writeback_applied"]), (observed, 1))
        self.assertEqual(json.loads(row["writeback_result_json"])["outcome"], "already_applied")

    def test_stale_marks_step_ops_and_item_stale(self) -> None:
        observed = fingerprint("用户改过的旧复盘")
        response = self.ack(self.step.step_id, StepOutcome.STALE, observed_fingerprint=observed)
        self.assertEqual(response.step_status, StepStatus.STALE)
        stored = get_step(self.connection, self.step.step_id)
        self.assertEqual((stored.observed_fingerprint, stored.after_fingerprint), (observed, None))
        self.assertEqual([op.status for op in stored.ops], [OpStatus.STALE])
        self.assertEqual(self.status_of(self.proposal.proposal_id)[self.supersede_id],
                         (ItemStatus.STALE, "step_stale"))
        (row,) = self.audit_rows("relation_step_ack")
        self.assertEqual(row["writeback_applied"], 0)

    def test_failed_stores_error_code_and_error(self) -> None:
        response = self.ack(self.step.step_id, StepOutcome.FAILED, observed_fingerprint=self.step.base_fingerprint,
                            error_code=StepErrorCode.UNSAFE_POSITION, error="插入点在代码块里")
        self.assertEqual(response.step_status, StepStatus.FAILED)
        stored = get_step(self.connection, self.step.step_id)
        self.assertEqual((stored.error_code, stored.error), ("unsafe_position", "插入点在代码块里"))
        self.assertEqual([op.status for op in stored.ops], [OpStatus.FAILED])
        self.assertEqual(self.status_of(self.proposal.proposal_id)[self.supersede_id],
                         (ItemStatus.FAILED, "step_failed:unsafe_position"))
        (row,) = self.audit_rows("relation_step_ack")
        self.assertEqual((row["error"], row["writeback_applied"]), ("插入点在代码块里", 0))

    def test_repeating_the_same_result_is_idempotent(self) -> None:
        first = self.ack_applied(self.step)
        before = self.snapshot()
        self.assertEqual(self.ack_applied(self.step), first)
        # applied 和 already_applied 算一致。
        self.assertEqual(
            self.ack(self.step.step_id, StepOutcome.ALREADY_APPLIED, observed_fingerprint=written_fp("x")), first
        )
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(len(self.audit_rows("relation_step_ack")), 1)

        review = self.next(self.proposal.proposal_id).step
        failed = self.ack(review.step_id, StepOutcome.FAILED, error_code=StepErrorCode.OVERLAP)
        before = self.snapshot()
        self.assertEqual(self.ack(review.step_id, StepOutcome.FAILED, error_code=StepErrorCode.OVERLAP), failed)
        self.assertEqual(self.snapshot(), before)

    def test_a_different_result_after_acking_conflicts(self) -> None:
        self.ack_applied(self.step)
        before = self.snapshot()
        with self.assertRaises(WritebackConflict):
            self.ack(self.step.step_id, StepOutcome.STALE, observed_fingerprint=fingerprint("x"))
        with self.assertRaises(WritebackConflict):
            self.ack(self.step.step_id, StepOutcome.FAILED, error_code=StepErrorCode.INTERNAL)
        self.assertEqual(self.snapshot(), before)

    def test_acking_a_step_that_was_not_dispatched_conflicts(self) -> None:
        planned = load_steps(self.connection, self.proposal.proposal_id)[2]
        self.assertEqual(planned.status, StepStatus.PLANNED)
        before = self.snapshot()
        with self.assertRaises(WritebackConflict):
            self.ack(planned.step_id, StepOutcome.APPLIED, after_fingerprint=written_fp("p"))
        self.assertEqual(self.snapshot(), before)

        # 跳过的步骤也不能回报。
        builder_proposal = self.save_standard("prop_skip")
        self.decide("prop_skip", {builder_proposal.items[0].item_id: Decision.APPROVE,
                                  builder_proposal.items[1].item_id: Decision.REJECT,
                                  builder_proposal.items[2].item_id: Decision.REJECT})
        metric = self.next("prop_skip").step
        self.ack(metric.step_id, StepOutcome.STALE, observed_fingerprint=fingerprint("x"))
        self.assertIsNone(self.next("prop_skip").step)
        skipped = load_steps(self.connection, "prop_skip")[-1]
        self.assertEqual(skipped.status, StepStatus.SKIPPED)
        with self.assertRaises(WritebackConflict):
            self.ack(skipped.step_id, StepOutcome.STALE, observed_fingerprint=fingerprint("x"))

    def test_ack_request_validation(self) -> None:
        before = self.snapshot()
        cases = {
            "applied_needs_after_fingerprint": dict(outcome=StepOutcome.APPLIED,
                                                    observed_fingerprint=self.step.base_fingerprint),
            # 下面几条是补定的（多拒），对应 W2 卡 14.2 的契约。
            "fingerprint_format": dict(outcome=StepOutcome.APPLIED, after_fingerprint="sha256:abc"),
            "after_fingerprint_without_write": dict(outcome=StepOutcome.STALE, after_fingerprint=written_fp("s")),
            "failed_needs_error_code": dict(outcome=StepOutcome.FAILED, error="没有错误码"),
            "error_code_without_failure": dict(outcome=StepOutcome.STALE, error_code=StepErrorCode.OVERLAP),
        }
        for rule, fields in cases.items():
            with self.subTest(rule=rule):
                outcome = fields.pop("outcome")
                self.assertValidation(rule, lambda: self.ack(self.step.step_id, outcome, **fields))
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(get_step(self.connection, self.step.step_id).status, StepStatus.DISPATCHED)

    def test_unknown_step_is_not_found(self) -> None:
        with self.assertRaises(WritebackNotFound):
            self.ack("step_000000000000", StepOutcome.APPLIED, after_fingerprint=written_fp("u"))


# ---------------------------------------------------------------- 终态


class TerminalStatusTests(ServiceTestCase):
    def test_everything_written_is_done(self) -> None:
        proposal = self.save_standard()
        self.approve_all(proposal)
        self.run_to_end(proposal.proposal_id)
        loaded = load_relation_proposal(self.connection, proposal.proposal_id)
        self.assertEqual(loaded.status, ProposalStatus.DONE)
        self.assertIsNotNone(loaded.finished_at)
        self.assertEqual({item.status for item in loaded.items}, {ItemStatus.APPLIED, ItemStatus.RECORDED})
        self.assertTrue(all(item.status_detail is None for item in loaded.items))

    def test_old_side_written_new_side_stale_is_partial(self) -> None:
        proposal = self.save_standard()
        link_id = proposal.items[0].item_id
        self.decide(proposal.proposal_id, {link_id: Decision.APPROVE, proposal.items[1].item_id: Decision.REJECT,
                                           proposal.items[2].item_id: Decision.SKIP})
        self.ack_applied(self.next(proposal.proposal_id).step)  # 指标
        new_step = self.next(proposal.proposal_id).step
        response = self.ack(new_step.step_id, StepOutcome.STALE, observed_fingerprint=fingerprint("新笔记改过"))
        self.assertEqual(response.proposal_status, ProposalStatus.PARTIAL)
        self.assertEqual(self.status_of(proposal.proposal_id)[link_id], (ItemStatus.PARTIAL, "partial:step_stale"))
        self.assertIsNotNone(load_relation_proposal(self.connection, proposal.proposal_id).finished_at)

    def test_no_approved_item_written_is_stale(self) -> None:
        proposal = self.save_standard()
        link_id, merge_id, supersede_id, _ = (item.item_id for item in proposal.items)
        self.decide(proposal.proposal_id, {link_id: Decision.APPROVE, merge_id: Decision.REJECT,
                                           supersede_id: Decision.APPROVE})
        self.ack(self.next(proposal.proposal_id).step.step_id, StepOutcome.STALE,
                 observed_fingerprint=fingerprint("a"))
        self.ack(self.next(proposal.proposal_id).step.step_id, StepOutcome.FAILED,
                 error_code=StepErrorCode.NOTE_NOT_FOUND)
        final = self.next(proposal.proposal_id)
        self.assertEqual((final.proposal_status, final.step), (ProposalStatus.STALE, None))
        statuses = self.status_of(proposal.proposal_id)
        self.assertEqual(statuses[supersede_id], (ItemStatus.STALE, "step_stale"))
        self.assertEqual(statuses[link_id], (ItemStatus.FAILED, "step_failed:note_not_found"))
        self.assertEqual(statuses[merge_id], (ItemStatus.REJECTED, None))

    def test_terminal_rule_table(self) -> None:
        A, P, S, F = ItemStatus.APPLIED, ItemStatus.PARTIAL, ItemStatus.STALE, ItemStatus.FAILED
        R, K, N = ItemStatus.REJECTED, ItemStatus.SKIPPED, ItemStatus.RECORDED
        cases = [
            ([], ProposalStatus.DONE),
            ([R, K, N], ProposalStatus.DONE),
            ([A, A, R], ProposalStatus.DONE),
            ([S, F, R], ProposalStatus.STALE),
            ([A, S], ProposalStatus.PARTIAL),
            ([P], ProposalStatus.PARTIAL),
            ([A, F], ProposalStatus.PARTIAL),
        ]
        for statuses, expected in cases:
            with self.subTest(statuses=[s.value for s in statuses]):
                self.assertEqual(_terminal_status(statuses), expected)


# ---------------------------------------------------------------- 审计


class AuditTests(ServiceTestCase):
    def test_one_row_per_decision_and_per_ack_with_matching_fields(self) -> None:
        proposal = self.save(standard_builder().build(), thread_id="job_audit_thread")
        link_id, merge_id, supersede_id, _ = (item.item_id for item in proposal.items)
        decided_at = self.tick()
        request = [
            ItemDecision(item_id=link_id, decision=Decision.APPROVE, draft_edited="改过的说明", decision_ms=321),
            ItemDecision(item_id=merge_id, decision=Decision.APPROVE),
            ItemDecision(item_id=supersede_id, decision=Decision.APPROVE),
        ]
        self.decide(proposal.proposal_id, request, reviewer="tester", now=decided_at)
        (decision_row,) = self.audit_rows()
        self.assertEqual(
            {key: decision_row[key] for key in ("thread_id", "proposal_id", "action_type", "target_note_path",
                                                "approval_required", "approval_status", "reviewer",
                                                "writeback_applied", "before_hash", "after_hash")},
            {"thread_id": "job_audit_thread", "proposal_id": proposal.proposal_id, "action_type": "relation_steward",
             "target_note_path": NEW_NOTE, "approval_required": 1, "approval_status": "edited",
             "reviewer": "tester", "writeback_applied": 0, "before_hash": None, "after_hash": None},
        )
        self.assertEqual(json.loads(decision_row["model_info_json"]), {"event": "relation_decision"})
        self.assertEqual(
            json.loads(decision_row["approval_payload_json"]),
            ProposalDecisionRequest(reviewer="tester", decisions=request).model_dump(mode="json"),
        )
        self.assertEqual(datetime.fromisoformat(decision_row["approval_decided_at"]), decided_at)
        self.assertEqual(datetime.fromisoformat(decision_row["created_at"]), decided_at)

        steps = load_steps(self.connection, proposal.proposal_id)
        expected_rows = []
        for index, step in enumerate(steps):
            dispatched_at = self.tick()
            self.next(proposal.proposal_id, now=dispatched_at)
            acked_at = dispatched_at + timedelta(milliseconds=1234 + index)
            if step.note_path == OLD_METRIC:
                self.ack(step.step_id, StepOutcome.FAILED, now=acked_at, observed_fingerprint=step.base_fingerprint,
                         error_code=StepErrorCode.ANCHOR_MISMATCH)
                expected_rows.append((step, "failed", None, 0, "anchor_mismatch", 1234 + index))
            else:
                after = written_fp(step.step_id)
                self.ack(step.step_id, StepOutcome.APPLIED, now=acked_at, observed_fingerprint=step.base_fingerprint,
                         after_fingerprint=after)
                expected_rows.append((step, "applied", after, 1, None, 1234 + index))

        ack_rows = self.audit_rows("relation_step_ack")
        self.assertEqual(len(self.audit_rows()), 1 + len(ack_rows))
        self.assertEqual(len(ack_rows), len(steps))
        for row, (step, outcome, after, applied, error, latency) in zip(ack_rows, expected_rows):
            with self.subTest(step=step.note_path):
                stored = get_step(self.connection, step.step_id)
                acked_op_ids = [op.op_id for op in stored.ops if op.status != OpStatus.SKIPPED]
                self.assertEqual(
                    (row["thread_id"], row["target_note_path"], row["approval_required"], row["approval_status"],
                     row["before_hash"], row["after_hash"], row["writeback_applied"], row["error"],
                     row["latency_ms"]),
                    ("job_audit_thread", step.note_path, 1, None, step.base_fingerprint, after, applied, error,
                     latency),
                )
                self.assertEqual(json.loads(row["model_info_json"]), {"event": "relation_step_ack"})
                self.assertEqual(
                    json.loads(row["writeback_result_json"]),
                    {"step_id": step.step_id, "seq": step.seq, "note_path": step.note_path, "outcome": outcome,
                     "error_code": error, "op_ids": acked_op_ids, "observed_fingerprint": step.base_fingerprint},
                )
        # 互链在指标那一步失败 → 新笔记那一步里它的操作被跳过，审计里不记这个编号。
        new_row = ack_rows[-1]
        self.assertEqual(len(json.loads(new_row["writeback_result_json"])["op_ids"]), 1)
        self.assertEqual(self.proposal_status(proposal.proposal_id), ProposalStatus.PARTIAL)

    def test_approval_status_without_edits_is_approved(self) -> None:
        proposal = self.save_standard()
        self.approve_all(proposal)
        (row,) = self.audit_rows("relation_decision")
        self.assertEqual(row["approval_status"], "approved")


# ---------------------------------------------------------------- 事务


class TransactionTests(ServiceTestCase):
    def test_failure_inside_submit_decision_leaves_nothing(self) -> None:
        proposal = self.save_standard()
        before = self.snapshot()
        with patch("app.writeback.service.append_relation_audit_row", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                self.approve_all(proposal)
        self.assertEqual(self.snapshot(), before)
        self.assertFalse(self.connection.in_transaction)
        # 修好之后照常提交。
        self.assertEqual(self.approve_all(proposal).proposal_status, ProposalStatus.EXECUTING)

    def test_failure_inside_ack_leaves_nothing(self) -> None:
        proposal = self.save_standard()
        self.approve_all(proposal)
        step = self.next(proposal.proposal_id).step
        before = self.snapshot()
        with patch("app.writeback.service.append_relation_audit_row", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                self.ack_applied(step)
        self.assertEqual(self.snapshot(), before)
        stored = get_step(self.connection, step.step_id)
        self.assertEqual((stored.status, [op.status for op in stored.ops]),
                         (StepStatus.DISPATCHED, [OpStatus.PLANNED]))
        self.assertEqual(self.audit_rows("relation_step_ack"), [])

    def test_failure_inside_next_step_leaves_nothing(self) -> None:
        proposal = self.save_standard()
        self.decide(proposal.proposal_id, {proposal.items[0].item_id: Decision.APPROVE,
                                           proposal.items[1].item_id: Decision.APPROVE,
                                           proposal.items[2].item_id: Decision.REJECT})
        review = self.next(proposal.proposal_id).step
        self.ack(review.step_id, StepOutcome.STALE, observed_fingerprint=fingerprint("x"))
        self.ack_applied(self.next(proposal.proposal_id).step)
        before = self.snapshot()
        # 新笔记那一步：先标跳过，再标已下发时出错 → 跳过也一起回滚。
        with patch("app.writeback.service.mark_step_dispatched", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                self.next(proposal.proposal_id)
        self.assertEqual(self.snapshot(), before)
        new_step = load_steps(self.connection, proposal.proposal_id)[-1]
        self.assertEqual([op.status for op in new_step.ops], [OpStatus.PLANNED, OpStatus.PLANNED])

    def test_write_functions_take_the_write_lock_before_reading(self) -> None:
        proposal = self.save_standard()
        statements: list[str] = []

        def traced(call: Callable[[], object]) -> object:
            statements.clear()
            self.connection.set_trace_callback(statements.append)
            try:
                return call()
            finally:
                self.connection.set_trace_callback(None)

        traced(lambda: self.approve_all(proposal))
        self.assertEqual((statements[0], statements[-1]), ("BEGIN IMMEDIATE", "COMMIT"))
        step = traced(lambda: self.next(proposal.proposal_id)).step
        self.assertEqual((statements[0], statements[-1]), ("BEGIN IMMEDIATE", "COMMIT"))
        traced(lambda: self.ack_applied(step))
        self.assertEqual((statements[0], statements[-1]), ("BEGIN IMMEDIATE", "COMMIT"))
        # 只读函数在读事务里读，不拿写锁。
        traced(lambda: list_unconfirmed(self.connection))
        self.assertEqual((statements[0], statements[-1]), ("BEGIN", "ROLLBACK"))

    def test_a_concurrent_writer_blocks_the_decision_until_it_finishes(self) -> None:
        proposal = self.save_standard()
        before = self.snapshot()
        holder = sqlite3.connect(self.db_path)
        impatient = sqlite3.connect(self.db_path, timeout=0.05)
        impatient.execute("PRAGMA foreign_keys = ON;")
        try:
            holder.execute("BEGIN IMMEDIATE")
            with self.assertRaises(sqlite3.OperationalError) as context:
                submit_decision(
                    impatient,
                    proposal_id=proposal.proposal_id,
                    request=ProposalDecisionRequest(decisions=[
                        ItemDecision(item_id=item.item_id, decision=Decision.APPROVE)
                        for item in proposal.items if item.status == ItemStatus.PENDING
                    ]),
                    vault_dir=self.vault,
                    now=self.tick(),
                )
            self.assertIn("locked", str(context.exception))
            self.assertFalse(impatient.in_transaction)
            holder.rollback()
            self.assertEqual(self.snapshot(), before)
        finally:
            holder.close()
            impatient.close()

    def test_connection_with_an_open_transaction_is_refused(self) -> None:
        proposal = self.save_standard()
        self.connection.execute("UPDATE proposal SET summary = summary WHERE proposal_id = ?;",
                                (proposal.proposal_id,))
        self.assertTrue(self.connection.in_transaction)
        with self.assertRaises(RuntimeError):
            self.approve_all(proposal)
        self.connection.rollback()


# ---------------------------------------------------------------- 只读


class ReadOnlyTests(ServiceTestCase):
    def test_list_proposals_filters_by_status(self) -> None:
        pending = self.save_standard("prop_a")
        decided = self.save(standard_builder("prop_b").build())
        self.approve_all(decided)
        self.assertEqual([p.proposal_id for p in list_proposals(self.connection).proposals], ["prop_a", "prop_b"])
        self.assertEqual([p.proposal_id for p in list_proposals(self.connection, status="pending").proposals],
                         ["prop_a"])
        listed = list_proposals(self.connection, status=ProposalStatus.EXECUTING).proposals
        self.assertEqual([p.proposal_id for p in listed], ["prop_b"])
        self.assertEqual(listed[0].status, ProposalStatus.EXECUTING)
        self.assertEqual(list_proposals(self.connection, status="pending").proposals[0].items, pending.items)
        self.assertValidation("invalid_status", lambda: list_proposals(self.connection, status="waiting"))
        self.assertFalse(self.connection.in_transaction)

    def test_list_unconfirmed_returns_dispatched_steps_only(self) -> None:
        first = self.save_standard("prop_a")
        second = self.save_standard("prop_b")
        self.approve_all(first)
        self.approve_all(second)
        self.assertEqual(list_unconfirmed(self.connection).steps, [])
        a_step = self.next("prop_a").step
        b_step = self.next("prop_b").step
        self.assertEqual(list_unconfirmed(self.connection).steps, [a_step, b_step])
        self.ack_applied(a_step)
        self.assertEqual(list_unconfirmed(self.connection).steps, [b_step])
        self.assertFalse(self.connection.in_transaction)


if __name__ == "__main__":
    unittest.main()
