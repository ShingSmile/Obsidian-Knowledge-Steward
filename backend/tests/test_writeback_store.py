from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from app.config import ROOT_DIR, Settings, get_settings
from app.contracts.workflow import (
    ApprovalDecision,
    AuditEvent,
    PatchOp,
    Proposal,
    ProposalEvidence,
    RiskLevel,
    SafetyChecks,
    WorkflowAction,
    WritebackResult,
)
from app.contracts.writeback import (
    ItemEvidence,
    ItemStatus,
    NoteFingerprint,
    NoteRole,
    OpKind,
    OpPrimitive,
    OpStatus,
    ProposalItem,
    ProposalStatus,
    Relation,
    RelationProposal,
    SectionSnapshot,
    StepErrorCode,
    StepStatus,
    WritebackOp,
    WritebackStep,
)
from app.indexing import store as index_store
from app.indexing.store import (
    append_audit_log_event,
    connect_sqlite,
    initialize_index_db,
    load_proposal,
    save_proposal,
)
from app.writeback.fingerprint import dedup_key, derive_op_id, fingerprint, marker_token
from app.writeback.ops import render_ops
from app.writeback.store import (
    ProposalAlreadyExistsError,
    RecordNotFoundError,
    find_items_by_dedup_keys,
    get_step,
    insert_steps,
    list_relation_proposals,
    list_unconfirmed_steps,
    load_relation_proposal,
    load_steps,
    mark_step_dispatched,
    record_step_result,
    save_relation_proposal,
    set_op_statuses,
    set_proposal_status,
    update_item,
)


NEW_NOTE = "读书/新笔记.md"
OLD_LINK_NOTE = "项目/旧笔记 v2.md"
OLD_MERGE_NOTE = "notes/a b.md"
NEW_TEXT = "# 新笔记\n\n## 结论\n\n新的结论 gamma。\n"
OLD_LINK_TEXT = "## 结论\n\n旧的结论 delta。\n- 依据一\n"
OLD_MERGE_TEXT = "## 结论\n旧的段落 epsilon。\n还有一行。\n"
T0 = datetime(2026, 12, 1, 8, 0, 0, tzinfo=timezone.utc)

NEW_TABLES = {"proposal_note", "proposal_item", "writeback_step", "writeback_op"}
NEW_PROPOSAL_COLUMNS = {"status", "analysis_run_id", "decided_at", "finished_at"}
NEW_EVIDENCE_COLUMNS = {"item_id", "side", "quote", "verified"}
NEW_INDEXES = {
    "idx_proposal_status": ("proposal", ["status", "created_at"]),
    "idx_proposal_item_proposal_id": ("proposal_item", ["proposal_id", "ordinal"]),
    "idx_proposal_item_dedup_key": ("proposal_item", ["dedup_key", "status"]),
    "idx_writeback_step_status": ("writeback_step", ["status", "dispatched_at"]),
    "idx_writeback_op_item_id": ("writeback_op", ["item_id"]),
}


def item_id_for(proposal_id: str, ordinal: int) -> str:
    return f"item_{proposal_id}_{ordinal}"


def build_relation_proposal(
    proposal_id: str = "prop_w3_a",
    *,
    created_at: datetime = T0,
    status: ProposalStatus = ProposalStatus.PENDING,
) -> RelationProposal:
    link_id = item_id_for(proposal_id, 0)
    merge_id = item_id_for(proposal_id, 1)
    none_id = item_id_for(proposal_id, 2)
    new_section = SectionSnapshot(
        note_path=NEW_NOTE,
        section_id="sec_new_1",
        heading_path="新笔记 > 结论",
        start_line=3,
        end_line=5,
        text="## 结论\n\n新的结论 gamma。\n",
    )
    link_old = SectionSnapshot(
        note_path=OLD_LINK_NOTE, section_id=None, heading_path="结论", start_line=1, end_line=4, text=OLD_LINK_TEXT
    )
    merge_old = SectionSnapshot(
        note_path=OLD_MERGE_NOTE, section_id="sec_old_m", heading_path=None, start_line=1, end_line=3, text=OLD_MERGE_TEXT
    )

    def op(item_id: str, note_path: str, **fields) -> WritebackOp:
        op_id = derive_op_id(proposal_id, item_id, note_path)
        text = fields.pop("text").replace("<M>", marker_token(op_id))
        return WritebackOp(op_id=op_id, item_id=item_id, note_path=note_path, text=text, **fields)

    link_item = ProposalItem(
        item_id=link_id,
        ordinal=0,
        relation=Relation.LINK,
        confidence=0.82,
        risk_level=RiskLevel.MEDIUM,
        reason="两节讨论同一个指标，口径不同。",
        new_section=new_section,
        old_section=link_old,
        evidence=[
            ItemEvidence(side=NoteRole.NEW, quote="新的结论 gamma。", verified=True, note="新笔记按月统计"),
            ItemEvidence(side=NoteRole.OLD, quote="旧的结论 delta。" * 30, verified=False),
        ],
        ops=[
            op(
                link_id,
                NEW_NOTE,
                kind=OpKind.LINK,
                primitive=OpPrimitive.INSERT_AFTER,
                line=3,
                line_text="新的结论 gamma。",
                text="> [!info] 相关：[[项目/旧笔记 v2#结论]] —— {{draft}} <M>",
            ),
            op(
                link_id,
                OLD_LINK_NOTE,
                kind=OpKind.LINK,
                primitive=OpPrimitive.INSERT_AFTER,
                line=3,
                line_text="- 依据一",
                text="> [!info] 相关：[[读书/新笔记#结论]] —— {{draft}} <M>",
            ),
        ],
        draft="口径不同：一个按月，一个按季度",
        dedup_key=dedup_key(Relation.LINK, NEW_NOTE, new_section.text, OLD_LINK_NOTE, link_old.text),
    )
    merge_item = ProposalItem(
        item_id=merge_id,
        ordinal=1,
        relation=Relation.MERGE,
        confidence=None,
        risk_level=RiskLevel.HIGH,
        new_section=new_section,
        old_section=merge_old,
        evidence=[ItemEvidence(side=NoteRole.OLD, quote="旧的段落 epsilon。", verified=True)],
        ops=[
            op(
                merge_id,
                OLD_MERGE_NOTE,
                kind=OpKind.MERGE_BODY,
                primitive=OpPrimitive.REPLACE_LINES,
                line=2,
                line_text="旧的段落 epsilon。",
                end_line=3,
                end_text="还有一行。",
                text="> [!info] 已并入 [[读书/新笔记#结论]] 的内容 <M>\n\n{{draft}}",
            ),
            op(
                merge_id,
                NEW_NOTE,
                kind=OpKind.MERGED_MARKER,
                primitive=OpPrimitive.INSERT_AFTER,
                line=2,
                line_text="## 结论",
                text="> [!info] 这一节已合并到 [[notes/a b#结论]] <M>",
            ),
        ],
        draft="合并稿第一段。\n\n- 依据一\n- 依据二",
        dedup_key=dedup_key(Relation.MERGE, NEW_NOTE, new_section.text, OLD_MERGE_NOTE, merge_old.text),
    )
    none_item = ProposalItem(
        item_id=none_id,
        ordinal=2,
        relation=Relation.NONE,
        risk_level=RiskLevel.LOW,
        status=ItemStatus.RECORDED,
        new_section=new_section,
        old_section=link_old,
        dedup_key=dedup_key(Relation.NONE, NEW_NOTE, new_section.text, OLD_LINK_NOTE, link_old.text),
    )
    return RelationProposal(
        proposal_id=proposal_id,
        new_note_path=NEW_NOTE,
        status=status,
        summary="新笔记《新笔记》：1 个互链、1 个合并",
        analysis_run_id=f"job_{proposal_id}",
        notes=[
            NoteFingerprint(note_path=NEW_NOTE, role=NoteRole.NEW, base_fingerprint=fingerprint(NEW_TEXT)),
            NoteFingerprint(note_path=OLD_MERGE_NOTE, role=NoteRole.OLD, base_fingerprint=fingerprint(OLD_MERGE_TEXT)),
            NoteFingerprint(note_path=OLD_LINK_NOTE, role=NoteRole.OLD, base_fingerprint=fingerprint(OLD_LINK_TEXT)),
        ],
        items=[link_item, merge_item, none_item],
        created_at=created_at,
    )


def build_steps(proposal: RelationProposal) -> list[WritebackStep]:
    """旧笔记按路径在前、新笔记最后；每篇一步。"""
    final_ops: dict[str, list[WritebackOp]] = {}
    for item in proposal.items:
        for op in render_ops(item):
            final_ops.setdefault(op.note_path, []).append(op)
    fingerprints = {note.note_path: note.base_fingerprint for note in proposal.notes}
    old_paths = sorted(path for path in final_ops if path != proposal.new_note_path)
    ordered = [*old_paths, proposal.new_note_path]
    return [
        WritebackStep(
            step_id=f"step_{proposal.proposal_id}_{seq}",
            proposal_id=proposal.proposal_id,
            seq=seq,
            note_path=path,
            base_fingerprint=fingerprints[path],
            ops=final_ops[path],
        )
        for seq, path in enumerate(ordered)
    ]


def table_count(connection: sqlite3.Connection, table: str) -> int:
    return connection.execute(f"SELECT COUNT(*) FROM {table};").fetchone()[0]


def column_names(connection: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in connection.execute(f"PRAGMA table_info({table});").fetchall()}


def table_names(connection: sqlite3.Connection) -> set[str]:
    return {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table';")}


class TempDbTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._temp_dir = tempfile.TemporaryDirectory()
        self.temp_root = Path(self._temp_dir.name)
        self.db_path = self.temp_root / "knowledge_steward.sqlite3"

    def tearDown(self) -> None:
        self._temp_dir.cleanup()


class Migration11Tests(TempDbTestCase):
    def test_migration_script_is_wrapped_in_one_transaction(self) -> None:
        statements = [line.strip() for line in index_store.MIGRATIONS[11].splitlines() if line.strip()]
        statements = [line for line in statements if not line.startswith("--")]
        self.assertEqual(index_store.SCHEMA_VERSION, 12)
        self.assertEqual(statements[0], "BEGIN;")
        self.assertEqual(statements[-1], "COMMIT;")

    def test_fresh_database_gets_new_tables_columns_and_indexes(self) -> None:
        initialize_index_db(self.db_path)
        connection = sqlite3.connect(self.db_path)
        try:
            self.assertEqual(connection.execute("PRAGMA user_version;").fetchone()[0], 12)
            self.assertTrue(NEW_TABLES <= table_names(connection))
            self.assertTrue(NEW_PROPOSAL_COLUMNS <= column_names(connection, "proposal"))
            self.assertTrue(NEW_EVIDENCE_COLUMNS <= column_names(connection, "proposal_evidence"))
            self.assertEqual(
                column_names(connection, "writeback_step"),
                {
                    "step_id", "proposal_id", "seq", "note_path", "base_fingerprint", "status",
                    "observed_fingerprint", "after_fingerprint", "error_code", "error", "attempts",
                    "dispatched_at", "acked_at", "created_at",
                },
            )
            self.assertEqual(
                column_names(connection, "writeback_op"),
                {
                    "op_id", "step_id", "item_id", "ordinal", "kind", "primitive", "line",
                    "line_text", "end_line", "end_text", "text", "status",
                },
            )
            for index_name, (table, columns) in NEW_INDEXES.items():
                with self.subTest(index=index_name):
                    index_rows = connection.execute(f"PRAGMA index_info({index_name});").fetchall()
                    self.assertEqual([row[2] for row in index_rows], columns)
                    owner = connection.execute(
                        "SELECT tbl_name FROM sqlite_master WHERE type='index' AND name=?;", (index_name,)
                    ).fetchone()[0]
                    self.assertEqual(owner, table)
            # 再初始化一次是空操作。
            connection.close()
            initialize_index_db(self.db_path)
            connection = sqlite3.connect(self.db_path)
            self.assertEqual(connection.execute("PRAGMA user_version;").fetchone()[0], 12)
        finally:
            connection.close()

    def _build_v10_database_with_legacy_proposal(self) -> Path:
        vault = self.temp_root / "vault"
        vault.mkdir()
        with patch.object(index_store, "SCHEMA_VERSION", 10):
            initialize_index_db(self.db_path)
        connection = connect_sqlite(self.db_path)
        try:
            self.assertEqual(connection.execute("PRAGMA user_version;").fetchone()[0], 10)
            self.assertNotIn("proposal_item", table_names(connection))
            target = str((vault / "daily" / "2026-03-14.md").resolve())
            proposal = Proposal(
                proposal_id="prop_legacy",
                action_type=WorkflowAction.INGEST_STEWARD,
                target_note_path=target,
                summary="补一个标签",
                evidence=[
                    ProposalEvidence(
                        source_path=str((vault / "notes" / "a.md").resolve()),
                        heading_path="Overview",
                        chunk_id="chunk_a",
                        reason="缺少回链",
                    )
                ],
                patch_ops=[PatchOp(op="frontmatter_merge", target_path=target, payload={"tags_add": ["x"]})],
                safety_checks=SafetyChecks(before_hash="sha256:legacy", max_changed_lines=3),
            )
            save_proposal(
                connection,
                thread_id="thread_legacy",
                proposal=proposal,
                approval_required=True,
                run_id="run_legacy",
                idempotency_key="idem_legacy",
                settings=replace(get_settings(), sample_vault_dir=vault),
            )
            append_audit_log_event(
                connection,
                audit_event=AuditEvent(
                    thread_id="thread_legacy",
                    proposal_id="prop_legacy",
                    action_type=WorkflowAction.INGEST_STEWARD,
                    target_note_path="daily/2026-03-14.md",
                    approval_required=True,
                    approval_decision=ApprovalDecision(approved=True),
                    writeback_result=WritebackResult(applied=True, before_hash="a", after_hash="b"),
                ),
                run_id="run_legacy",
            )
        finally:
            connection.close()
        return vault

    @staticmethod
    def _dump(connection: sqlite3.Connection, table: str) -> list[dict]:
        connection.row_factory = sqlite3.Row
        rows = connection.execute(f"SELECT * FROM {table} ORDER BY rowid;").fetchall()
        return [dict(row) for row in rows]

    def test_v10_database_with_legacy_proposal_migrates_without_losing_rows(self) -> None:
        self._build_v10_database_with_legacy_proposal()
        legacy_tables = ("proposal", "proposal_evidence", "patch_op", "audit_log")
        connection = connect_sqlite(self.db_path)
        try:
            before = {table: self._dump(connection, table) for table in legacy_tables}
            legacy_before = load_proposal(connection, proposal_id="prop_legacy")
        finally:
            connection.close()
        self.assertEqual([len(before[t]) for t in legacy_tables], [1, 1, 1, 1])
        self.assertIsNotNone(legacy_before)

        initialize_index_db(self.db_path)

        connection = connect_sqlite(self.db_path)
        try:
            self.assertEqual(connection.execute("PRAGMA user_version;").fetchone()[0], 12)
            after = {table: self._dump(connection, table) for table in legacy_tables}
            for table in legacy_tables:
                with self.subTest(table=table):
                    self.assertEqual(len(after[table]), len(before[table]))
                    for old_row, new_row in zip(before[table], after[table]):
                        self.assertEqual({k: new_row[k] for k in old_row}, old_row)
            self.assertEqual({k: after["proposal"][0][k] for k in NEW_PROPOSAL_COLUMNS}, dict.fromkeys(NEW_PROPOSAL_COLUMNS))
            self.assertEqual(
                {k: after["proposal_evidence"][0][k] for k in NEW_EVIDENCE_COLUMNS}, dict.fromkeys(NEW_EVIDENCE_COLUMNS)
            )
            persisted = load_proposal(connection, proposal_id="prop_legacy")
            self.assertIsNotNone(persisted)
            self.assertEqual(persisted, legacy_before)
            self.assertEqual(persisted.proposal.safety_checks.before_hash, "sha256:legacy")
            self.assertEqual(persisted.proposal.patch_ops[0].payload, {"tags_add": ["x"]})
            # 旧提案不会被当成关系提案。
            self.assertIsNone(load_relation_proposal(connection, "prop_legacy"))
            self.assertEqual(list_relation_proposals(connection), [])
        finally:
            connection.close()

    def test_failure_late_in_migration_leaves_no_partial_schema(self) -> None:
        self._build_v10_database_with_legacy_proposal()
        anchor = "    PRAGMA user_version = 11;"
        original = index_store.MIGRATIONS[11]
        self.assertIn(anchor, original)
        broken = original.replace(
            anchor,
            "    CREATE INDEX idx_w3_broken ON writeback_op(no_such_column);\n" + anchor,
        )
        self.assertNotEqual(broken, original)
        # 出错点在全部 ALTER / CREATE TABLE 之后。
        self.assertLess(broken.index("CREATE TABLE writeback_op"), broken.index("idx_w3_broken"))

        with patch.dict(index_store.MIGRATIONS, {11: broken}):
            with self.assertRaises(sqlite3.OperationalError):
                initialize_index_db(self.db_path)

        connection = sqlite3.connect(self.db_path)
        try:
            self.assertEqual(connection.execute("PRAGMA user_version;").fetchone()[0], 10)
            self.assertFalse(NEW_PROPOSAL_COLUMNS & column_names(connection, "proposal"))
            self.assertFalse(NEW_EVIDENCE_COLUMNS & column_names(connection, "proposal_evidence"))
            self.assertFalse(NEW_TABLES & table_names(connection))
            self.assertEqual(table_count(connection, "proposal"), 1)
        finally:
            connection.close()

        # 修好之后照常迁到 11，旧数据还在。
        initialize_index_db(self.db_path)
        connection = connect_sqlite(self.db_path)
        try:
            self.assertEqual(connection.execute("PRAGMA user_version;").fetchone()[0], 12)
            self.assertIsNotNone(load_proposal(connection, proposal_id="prop_legacy"))
        finally:
            connection.close()


class RelationStoreTestCase(TempDbTestCase):
    def setUp(self) -> None:
        super().setUp()
        initialize_index_db(self.db_path)
        self.connection = connect_sqlite(self.db_path)

    def tearDown(self) -> None:
        self.connection.close()
        super().tearDown()

    def save(self, proposal: RelationProposal, *, thread_id: str = "job_thread", run_id: str | None = None) -> None:
        with self.connection:
            save_relation_proposal(self.connection, proposal=proposal, thread_id=thread_id, run_id=run_id)

    def counts(self) -> dict[str, int]:
        tables = ("proposal", "proposal_note", "proposal_item", "proposal_evidence", "writeback_step", "writeback_op")
        return {table: table_count(self.connection, table) for table in tables}


class RelationProposalStoreTests(RelationStoreTestCase):
    def test_save_then_load_returns_equal_proposal(self) -> None:
        proposal = build_relation_proposal()
        self.save(proposal, thread_id="job_123", run_id="run_123")

        loaded = load_relation_proposal(self.connection, proposal.proposal_id)
        self.assertEqual(loaded, proposal)
        self.assertEqual(loaded.model_dump(mode="json"), proposal.model_dump(mode="json"))
        self.assertEqual(loaded.items[0].ops[0].text, proposal.items[0].ops[0].text)
        self.assertIn("{{draft}}", loaded.items[0].ops[0].text)
        self.assertEqual(loaded.items[0].evidence[0].note, "新笔记按月统计")
        self.assertIsNone(loaded.items[0].evidence[1].note)
        self.assertEqual([note.note_path for note in loaded.notes], [NEW_NOTE, OLD_MERGE_NOTE, OLD_LINK_NOTE])

        row = self.connection.execute(
            "SELECT * FROM proposal WHERE proposal_id = ?;", (proposal.proposal_id,)
        ).fetchone()
        self.assertEqual(row["action_type"], "relation_steward")
        self.assertEqual(row["target_note_path"], NEW_NOTE)
        self.assertEqual(row["status"], "pending")
        self.assertEqual(row["approval_required"], 1)
        self.assertIsNone(row["before_hash"])
        self.assertEqual(row["thread_id"], "job_123")
        self.assertEqual(row["run_id"], "run_123")
        self.assertEqual(row["analysis_run_id"], "job_prop_w3_a")
        self.assertEqual(row["risk_level"], "high")
        self.assertEqual(row["created_at"], "2026-12-01T08:00:00.000000+00:00")

        evidence = self.connection.execute(
            "SELECT * FROM proposal_evidence WHERE proposal_id = ? ORDER BY ordinal;", (proposal.proposal_id,)
        ).fetchall()
        self.assertEqual([r["ordinal"] for r in evidence], [0, 1, 2])
        self.assertEqual(
            [(r["item_id"], r["side"], r["source_path"], r["verified"]) for r in evidence],
            [
                (item_id_for("prop_w3_a", 0), "new", NEW_NOTE, 1),
                (item_id_for("prop_w3_a", 0), "old", OLD_LINK_NOTE, 0),
                (item_id_for("prop_w3_a", 1), "old", OLD_MERGE_NOTE, 1),
            ],
        )
        self.assertEqual(evidence[0]["reason"], "新笔记按月统计")
        self.assertEqual(evidence[1]["reason"], ("旧的结论 delta。" * 30)[:200])
        self.assertEqual(len(evidence[1]["reason"]), 200)

        # 旧的 load_proposal 也能读出这一行（不会因为新的动作类型报错）。
        legacy_view = load_proposal(self.connection, proposal_id=proposal.proposal_id)
        self.assertEqual(legacy_view.proposal.action_type, WorkflowAction.RELATION_STEWARD)

    def test_load_missing_proposal_returns_none(self) -> None:
        self.assertIsNone(load_relation_proposal(self.connection, "prop_missing"))

    def test_saving_same_proposal_id_twice_fails_and_keeps_first_version(self) -> None:
        proposal = build_relation_proposal()
        self.save(proposal)
        counts = self.counts()

        changed = proposal.model_copy(update={"summary": "另一个版本", "items": proposal.items[:1]})
        with self.assertRaises(ProposalAlreadyExistsError):
            self.save(changed)
        self.assertEqual(self.counts(), counts)
        self.assertEqual(load_relation_proposal(self.connection, proposal.proposal_id), proposal)

    def test_failure_midway_through_save_leaves_nothing(self) -> None:
        self.save(build_relation_proposal("prop_first"))
        counts = self.counts()
        # 第二份提案复用了第一份的条目号：写到 proposal_item 时才被库拒绝。
        second = build_relation_proposal("prop_second", created_at=T0 + timedelta(minutes=1))
        clashing_items = [
            item.model_copy(update={"item_id": item_id_for("prop_first", item.ordinal)}) for item in second.items
        ]
        second = second.model_copy(update={"items": clashing_items})
        with self.assertRaises(sqlite3.IntegrityError):
            self.save(second)
        self.assertEqual(self.counts(), counts)
        self.assertIsNone(load_relation_proposal(self.connection, "prop_second"))

    def test_store_functions_do_not_commit(self) -> None:
        save_relation_proposal(self.connection, proposal=build_relation_proposal(), thread_id="job")
        self.assertTrue(self.connection.in_transaction)
        other = sqlite3.connect(self.db_path)
        try:
            self.assertEqual(table_count(other, "proposal"), 0)
        finally:
            other.close()
        self.connection.rollback()
        self.assertEqual(table_count(self.connection, "proposal"), 0)

    def test_exception_inside_transaction_rolls_everything_back(self) -> None:
        proposal = build_relation_proposal()
        before = self.counts()
        with self.assertRaises(RuntimeError):
            with self.connection:
                save_relation_proposal(self.connection, proposal=proposal, thread_id="job")
                set_proposal_status(self.connection, proposal.proposal_id, ProposalStatus.EXECUTING, decided_at=T0)
                update_item(self.connection, proposal.items[0].item_id, status=ItemStatus.APPROVED)
                insert_steps(self.connection, build_steps(proposal))
                mark_step_dispatched(self.connection, f"step_{proposal.proposal_id}_0", now=T0)
                raise RuntimeError("boom after writing")
        self.assertEqual(self.counts(), before)
        self.assertIsNone(load_relation_proposal(self.connection, proposal.proposal_id))

    def test_list_relation_proposals_orders_and_filters(self) -> None:
        later = build_relation_proposal("prop_b_later", created_at=T0 + timedelta(hours=2))
        tie_b = build_relation_proposal("prop_b_tie", created_at=T0)
        tie_a = build_relation_proposal("prop_a_tie", created_at=T0)
        for proposal in (later, tie_b, tie_a):
            self.save(proposal)
        # 一条旧提案不应出现在列表里。
        save_proposal(
            self.connection,
            thread_id="thread_legacy",
            proposal=Proposal(proposal_id="prop_legacy", action_type=WorkflowAction.INGEST_STEWARD,
                              target_note_path="a.md", summary="旧提案"),
            approval_required=True,
        )

        listed = list_relation_proposals(self.connection)
        self.assertEqual([p.proposal_id for p in listed], ["prop_a_tie", "prop_b_tie", "prop_b_later"])
        self.assertEqual(listed[2], later)

        with self.connection:
            set_proposal_status(self.connection, "prop_b_tie", ProposalStatus.DONE, finished_at=T0)
        self.assertEqual(
            [p.proposal_id for p in list_relation_proposals(self.connection, status=ProposalStatus.PENDING)],
            ["prop_a_tie", "prop_b_later"],
        )
        self.assertEqual([p.proposal_id for p in list_relation_proposals(self.connection, status="done")], ["prop_b_tie"])
        self.assertEqual(list_relation_proposals(self.connection, status=ProposalStatus.STALE), [])

    def test_set_proposal_status_keeps_unset_timestamps(self) -> None:
        proposal = build_relation_proposal()
        self.save(proposal)
        decided = T0 + timedelta(minutes=5)
        finished = T0 + timedelta(minutes=9)
        with self.connection:
            set_proposal_status(self.connection, proposal.proposal_id, ProposalStatus.EXECUTING, decided_at=decided)
        loaded = load_relation_proposal(self.connection, proposal.proposal_id)
        self.assertEqual((loaded.status, loaded.decided_at, loaded.finished_at), (ProposalStatus.EXECUTING, decided, None))
        with self.connection:
            set_proposal_status(self.connection, proposal.proposal_id, "partial", finished_at=finished)
        loaded = load_relation_proposal(self.connection, proposal.proposal_id)
        self.assertEqual((loaded.status, loaded.decided_at, loaded.finished_at), (ProposalStatus.PARTIAL, decided, finished))

        with self.assertRaises(RecordNotFoundError):
            set_proposal_status(self.connection, "prop_missing", ProposalStatus.DONE)
        with self.assertRaises(ValueError):
            set_proposal_status(self.connection, proposal.proposal_id, "finished")
        with self.assertRaises(ValueError):
            set_proposal_status(self.connection, proposal.proposal_id, ProposalStatus.DONE, finished_at=datetime(2026, 12, 1))

    def test_set_proposal_status_does_not_touch_legacy_proposals(self) -> None:
        save_proposal(
            self.connection,
            thread_id="thread_legacy",
            proposal=Proposal(proposal_id="prop_legacy", action_type=WorkflowAction.INGEST_STEWARD,
                              target_note_path="a.md", summary="旧提案"),
            approval_required=True,
        )
        with self.assertRaises(RecordNotFoundError):
            set_proposal_status(self.connection, "prop_legacy", ProposalStatus.DONE)
        self.connection.rollback()
        self.assertIsNone(self.connection.execute("SELECT status FROM proposal").fetchone()["status"])


class ProposalItemStoreTests(RelationStoreTestCase):
    def test_update_item_writes_status_and_keeps_unset_fields(self) -> None:
        proposal = build_relation_proposal()
        self.save(proposal)
        item_id = proposal.items[0].item_id
        decided = T0 + timedelta(seconds=30)
        with self.connection:
            update_item(
                self.connection,
                item_id,
                status=ItemStatus.APPROVED,
                status_detail="用户批准",
                draft_edited="用户改过的说明",
                decided_at=decided,
                decision_ms=4200,
            )
        item = load_relation_proposal(self.connection, proposal.proposal_id).items[0]
        self.assertEqual(
            (item.status, item.status_detail, item.draft_edited, item.decision_ms),
            (ItemStatus.APPROVED, "用户批准", "用户改过的说明", 4200),
        )
        with self.connection:
            update_item(self.connection, item_id, status="applied")
        item = load_relation_proposal(self.connection, proposal.proposal_id).items[0]
        # status_detail 跟着新状态清空；稿子、决定时间、耗时不动。
        self.assertEqual(
            (item.status, item.status_detail, item.draft_edited, item.decision_ms),
            (ItemStatus.APPLIED, None, "用户改过的说明", 4200),
        )
        row = self.connection.execute("SELECT decided_at FROM proposal_item WHERE item_id = ?;", (item_id,)).fetchone()
        self.assertEqual(datetime.fromisoformat(row["decided_at"]), decided)
        # 其他条目没被碰。
        self.assertEqual(load_relation_proposal(self.connection, proposal.proposal_id).items[1], proposal.items[1])

        with self.assertRaises(RecordNotFoundError):
            update_item(self.connection, "item_missing", status=ItemStatus.REJECTED)
        with self.assertRaises(ValueError):
            update_item(self.connection, item_id, status="done")

    def test_find_items_by_dedup_keys_only_returns_requested_statuses(self) -> None:
        first = build_relation_proposal("prop_first")
        second = build_relation_proposal("prop_second", created_at=T0 + timedelta(minutes=1))
        self.save(first)
        self.save(second)
        link_key, merge_key, none_key = (item.dedup_key for item in first.items)
        with self.connection:
            update_item(self.connection, item_id_for("prop_first", 0), status=ItemStatus.REJECTED)
            update_item(self.connection, item_id_for("prop_second", 0), status=ItemStatus.STALE)
            update_item(self.connection, item_id_for("prop_second", 1), status=ItemStatus.APPLIED)

        blocking = [ItemStatus.PENDING, ItemStatus.APPROVED, ItemStatus.APPLIED, ItemStatus.PARTIAL, ItemStatus.REJECTED]
        hits = find_items_by_dedup_keys(self.connection, [link_key, merge_key, none_key, "dk1:unknown"], statuses=blocking)
        self.assertEqual(set(hits), {link_key, merge_key})
        self.assertEqual(
            [(h.item_id, h.proposal_id, h.status) for h in hits[link_key]],
            [(item_id_for("prop_first", 0), "prop_first", ItemStatus.REJECTED)],
        )
        self.assertEqual(
            [(h.item_id, h.status) for h in hits[merge_key]],
            [(item_id_for("prop_first", 1), ItemStatus.PENDING), (item_id_for("prop_second", 1), ItemStatus.APPLIED)],
        )
        stale_only = find_items_by_dedup_keys(self.connection, [link_key], statuses=["stale"])
        self.assertEqual([h.item_id for h in stale_only[link_key]], [item_id_for("prop_second", 0)])
        self.assertEqual(find_items_by_dedup_keys(self.connection, [], statuses=blocking), {})
        self.assertEqual(find_items_by_dedup_keys(self.connection, [link_key], statuses=[]), {})
        with self.assertRaises(ValueError):
            find_items_by_dedup_keys(self.connection, [link_key], statuses=["bogus"])


class WritebackStepStoreTests(RelationStoreTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.proposal = build_relation_proposal()
        self.save(self.proposal)
        self.steps = build_steps(self.proposal)
        with self.connection:
            insert_steps(self.connection, self.steps)

    def test_insert_and_load_steps(self) -> None:
        stored = load_steps(self.connection, self.proposal.proposal_id)
        self.assertEqual([s.seq for s in stored], [0, 1, 2])
        self.assertEqual([s.note_path for s in stored], [OLD_MERGE_NOTE, OLD_LINK_NOTE, NEW_NOTE])
        for step, expected in zip(stored, self.steps):
            with self.subTest(step=step.step_id):
                self.assertEqual(step.status, StepStatus.PLANNED)
                self.assertEqual(step.attempts, 0)
                self.assertIsNone(step.dispatched_at)
                self.assertIsNone(step.acked_at)
                self.assertIsNone(step.observed_fingerprint)
                self.assertEqual(step.to_contract(), expected)
                self.assertTrue(all(op.status == OpStatus.PLANNED for op in step.ops))
                self.assertTrue(all("{{draft}}" not in op.text for op in step.ops))
        new_step = stored[2]
        self.assertEqual([op.kind for op in new_step.ops], [OpKind.LINK, OpKind.MERGED_MARKER])
        ordinals = self.connection.execute(
            "SELECT ordinal FROM writeback_op WHERE step_id = ? ORDER BY ordinal;", (new_step.step_id,)
        ).fetchall()
        self.assertEqual([r["ordinal"] for r in ordinals], [0, 1])
        self.assertEqual(get_step(self.connection, new_step.step_id), new_step)
        self.assertIsNone(get_step(self.connection, "step_missing"))
        self.assertEqual(list_unconfirmed_steps(self.connection), [])

    def test_dispatch_ack_and_unconfirmed_listing(self) -> None:
        first, second, third = (step.step_id for step in self.steps)
        t_late = T0 + timedelta(minutes=2)
        t_early = T0 + timedelta(minutes=1)
        with self.connection:
            mark_step_dispatched(self.connection, second, now=t_late)
            mark_step_dispatched(self.connection, first, now=t_early)

        unconfirmed = list_unconfirmed_steps(self.connection)
        self.assertEqual([s.step_id for s in unconfirmed], [first, second])
        self.assertEqual((unconfirmed[0].status, unconfirmed[0].attempts, unconfirmed[0].dispatched_at),
                         (StepStatus.DISPATCHED, 1, t_early))
        self.assertEqual(len(unconfirmed[0].ops), 1)

        t_ack = T0 + timedelta(minutes=3)
        with self.connection:
            record_step_result(
                self.connection,
                first,
                status=StepStatus.APPLIED,
                observed_fingerprint=self.steps[0].base_fingerprint,
                after_fingerprint="fp1:after",
                now=t_ack,
            )
            set_op_statuses(self.connection, [op.op_id for op in self.steps[0].ops], OpStatus.APPLIED)
        applied = get_step(self.connection, first)
        self.assertEqual(
            (applied.status, applied.observed_fingerprint, applied.after_fingerprint, applied.acked_at,
             applied.error_code, applied.dispatched_at, applied.attempts),
            (StepStatus.APPLIED, self.steps[0].base_fingerprint, "fp1:after", t_ack, None, t_early, 1),
        )
        self.assertEqual([op.status for op in applied.ops], [OpStatus.APPLIED])
        self.assertEqual([s.step_id for s in list_unconfirmed_steps(self.connection)], [second])

        # 再次下发：attempts 累加，下发时间更新。
        t_again = T0 + timedelta(minutes=4)
        with self.connection:
            mark_step_dispatched(self.connection, second, now=t_again)
        again = get_step(self.connection, second)
        self.assertEqual((again.attempts, again.dispatched_at), (2, t_again))

        with self.connection:
            record_step_result(
                self.connection,
                second,
                status="failed",
                observed_fingerprint=self.steps[1].base_fingerprint,
                error_code=StepErrorCode.ANCHOR_MISMATCH,
                error="line 3 text differs",
                now=t_again,
            )
        failed = get_step(self.connection, second)
        self.assertEqual((failed.status, failed.error_code, failed.error, failed.after_fingerprint),
                         (StepStatus.FAILED, "anchor_mismatch", "line 3 text differs", None))
        self.assertEqual(list_unconfirmed_steps(self.connection), [])
        self.assertEqual(get_step(self.connection, third).status, StepStatus.PLANNED)

    def test_skipped_ops_are_kept_in_store_but_left_out_of_contract(self) -> None:
        new_step = self.steps[2]
        skipped_op = new_step.ops[0].op_id
        with self.connection:
            set_op_statuses(self.connection, [skipped_op, skipped_op], "skipped")
        stored = get_step(self.connection, new_step.step_id)
        self.assertEqual([op.status for op in stored.ops], [OpStatus.SKIPPED, OpStatus.PLANNED])
        self.assertEqual([op.op_id for op in stored.to_contract().ops], [new_step.ops[1].op_id])
        self.assertEqual(len(stored.to_contract(exclude_op_statuses=()).ops), 2)

    def test_step_function_errors(self) -> None:
        with self.assertRaises(RecordNotFoundError):
            mark_step_dispatched(self.connection, "step_missing", now=T0)
        with self.assertRaises(RecordNotFoundError):
            record_step_result(self.connection, "step_missing", status=StepStatus.APPLIED, now=T0)
        with self.assertRaises(ValueError):
            record_step_result(self.connection, self.steps[0].step_id, status=StepStatus.DISPATCHED, now=T0)
        with self.assertRaises(ValueError):
            record_step_result(self.connection, self.steps[0].step_id, status=StepStatus.FAILED,
                               error_code="disk_full", now=T0)
        with self.assertRaises(ValueError):
            mark_step_dispatched(self.connection, self.steps[0].step_id, now=datetime(2026, 12, 1, 8, 0))
        with self.assertRaises(RecordNotFoundError):
            set_op_statuses(self.connection, [self.steps[0].ops[0].op_id, "op_000000000000"], OpStatus.APPLIED)
        self.connection.rollback()
        self.assertEqual(get_step(self.connection, self.steps[0].step_id).ops[0].status, OpStatus.PLANNED)

    def test_insert_steps_rejects_mixed_proposals_and_wrong_note_paths(self) -> None:
        other = build_relation_proposal("prop_other", created_at=T0 + timedelta(minutes=1))
        self.save(other)
        other_steps = build_steps(other)
        with self.assertRaises(ValueError):
            insert_steps(self.connection, [other_steps[0], self.steps[0]])
        bad_op = other_steps[0].ops[0].model_copy(update={"note_path": NEW_NOTE})
        with self.assertRaises(ValueError):
            insert_steps(self.connection, [other_steps[0].model_copy(update={"ops": [bad_op]})])
        self.assertEqual(load_steps(self.connection, "prop_other"), [])


class SchemaConstraintTests(RelationStoreTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.proposal = build_relation_proposal()
        self.save(self.proposal)
        with self.connection:
            insert_steps(self.connection, build_steps(self.proposal))
        self.item_id = self.proposal.items[0].item_id
        self.step_id = f"step_{self.proposal.proposal_id}_0"
        self.op_id = self.proposal.items[1].ops[0].op_id

    def assertRejected(self, sql: str, params: tuple = ()) -> None:
        with self.assertRaises(sqlite3.IntegrityError):
            with self.connection:
                self.connection.execute(sql, params)

    def test_invalid_enum_values_are_rejected(self) -> None:
        pid = self.proposal.proposal_id
        cases = {
            "proposal.status": ("UPDATE proposal SET status = 'waiting' WHERE proposal_id = ?;", (pid,)),
            "proposal_note.role": ("UPDATE proposal_note SET role = 'other' WHERE proposal_id = ?;", (pid,)),
            "proposal_item.relation": ("UPDATE proposal_item SET relation = 'related' WHERE item_id = ?;", (self.item_id,)),
            "proposal_item.status": ("UPDATE proposal_item SET status = 'done' WHERE item_id = ?;", (self.item_id,)),
            "proposal_item.risk_level": ("UPDATE proposal_item SET risk_level = 'severe' WHERE item_id = ?;", (self.item_id,)),
            "proposal_evidence.side": ("UPDATE proposal_evidence SET side = 'both' WHERE proposal_id = ?;", (pid,)),
            "proposal_evidence.verified": ("UPDATE proposal_evidence SET verified = 2 WHERE proposal_id = ?;", (pid,)),
            "writeback_step.status": ("UPDATE writeback_step SET status = 'acked' WHERE step_id = ?;", (self.step_id,)),
            "writeback_op.kind": ("UPDATE writeback_op SET kind = 'insert' WHERE op_id = ?;", (self.op_id,)),
            "writeback_op.primitive": ("UPDATE writeback_op SET primitive = 'append' WHERE op_id = ?;", (self.op_id,)),
            "writeback_op.status": ("UPDATE writeback_op SET status = 'dispatched' WHERE op_id = ?;", (self.op_id,)),
            "writeback_op.line": ("UPDATE writeback_op SET line = -1 WHERE op_id = ?;", (self.op_id,)),
        }
        for name, (sql, params) in cases.items():
            with self.subTest(column=name):
                self.assertRejected(sql, params)
        self.assertEqual(load_relation_proposal(self.connection, self.proposal.proposal_id), self.proposal)

    def test_negative_decision_ms_is_rejected_by_database(self) -> None:
        with self.assertRaises(sqlite3.IntegrityError):
            with self.connection:
                update_item(self.connection, self.item_id, status=ItemStatus.APPROVED, decision_ms=-1)
        with self.connection:
            update_item(self.connection, self.item_id, status=ItemStatus.APPROVED, decision_ms=0)
        self.assertEqual(load_relation_proposal(self.connection, self.proposal.proposal_id).items[0].decision_ms, 0)

    def test_duplicate_seq_or_note_path_within_a_proposal_is_rejected(self) -> None:
        pid = self.proposal.proposal_id
        duplicate_seq = WritebackStep(step_id="step_dup_seq", proposal_id=pid, seq=0, note_path="其他/笔记.md",
                                      base_fingerprint="fp1:x")
        duplicate_path = WritebackStep(step_id="step_dup_path", proposal_id=pid, seq=9, note_path=NEW_NOTE,
                                       base_fingerprint="fp1:x")
        for step in (duplicate_seq, duplicate_path):
            with self.subTest(step=step.step_id):
                with self.assertRaises(sqlite3.IntegrityError):
                    with self.connection:
                        insert_steps(self.connection, [step])
        # 别的提案用同样的 seq 和路径没问题。
        other = build_relation_proposal("prop_other", created_at=T0 + timedelta(minutes=1))
        self.save(other)
        with self.connection:
            insert_steps(self.connection, build_steps(other))
        self.assertEqual(len(load_steps(self.connection, pid)), 3)
        self.assertEqual(len(load_steps(self.connection, "prop_other")), 3)

    def test_duplicate_note_path_or_ordinal_within_a_proposal_is_rejected(self) -> None:
        pid = self.proposal.proposal_id
        self.assertRejected(
            "INSERT INTO proposal_note (proposal_id, note_path, role, base_fingerprint) VALUES (?, ?, 'old', 'fp1:x');",
            (pid, NEW_NOTE),
        )
        self.assertRejected(
            "UPDATE proposal_item SET ordinal = 0 WHERE proposal_id = ? AND ordinal = 1;", (pid,)
        )


class VaultDirSettingTests(unittest.TestCase):
    def test_vault_dir_defaults_to_sample_vault_and_reads_env(self) -> None:
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("KS_VAULT_DIR", None)
            settings = Settings()
            self.assertEqual(settings.vault_dir, settings.sample_vault_dir)
            self.assertEqual(settings.vault_dir, ROOT_DIR / "sample_vault")
        with patch.dict(os.environ, {"KS_VAULT_DIR": "/tmp/some vault"}):
            settings = Settings()
            self.assertEqual(settings.vault_dir, Path("/tmp/some vault"))
            self.assertEqual(settings.sample_vault_dir, ROOT_DIR / "sample_vault")
        with patch.dict(os.environ, {"KS_VAULT_DIR": ""}):
            self.assertEqual(Settings().vault_dir, ROOT_DIR / "sample_vault")


if __name__ == "__main__":
    unittest.main()
