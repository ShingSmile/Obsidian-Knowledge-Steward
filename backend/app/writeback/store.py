"""关系提案和写回日志的存取函数（迁移 11 的表，W2 卡 14.4）。

约定：
- 每个函数都接收一个已打开的连接（用 `app.indexing.store.connect_sqlite` 打开，外键已开），
  自己不提交；调用方用 `with connection:` 包事务，函数抛异常时整段回滚。
- 只读写关系提案（`proposal.action_type = 'relation_steward'`）和新表，不碰旧提案、`patch_op`、
  `workflow_checkpoint`。`audit_log` 只追加关系提案的审计行（`append_relation_audit_row`，W5a），
  不用 `append_audit_log_event`——它自己提交，会把调用方的事务切开。
- 时间参数要带时区；一律换成 UTC、精确到微秒的 ISO 8601 文本存库，按文本排序就是按时间排序。
- 状态流转是否合法（比如能不能从 applied 回到 dispatched）由调用方判断，这里只校验枚举值和记录是否存在。
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import sqlite3
from typing import Any
from uuid import uuid4

from app.contracts.workflow import RiskLevel, WorkflowAction
from app.contracts.writeback import (
    ItemEvidence,
    ItemStatus,
    NoteFingerprint,
    NoteRole,
    OpStatus,
    ProposalItem,
    ProposalStatus,
    RelationProposal,
    SectionSnapshot,
    StepErrorCode,
    StepStatus,
    WritebackOp,
    WritebackStep,
)


RELATION_ACTION_TYPE = WorkflowAction.RELATION_STEWARD.value
EVIDENCE_REASON_QUOTE_CHARS = 200
_SQL_IN_CHUNK = 400
_RISK_ORDER = {
    RiskLevel.LOW: 0,
    RiskLevel.MEDIUM: 1,
    RiskLevel.HIGH: 2,
    RiskLevel.CRITICAL: 3,
}
_RESULT_STEP_STATUSES = frozenset(
    {StepStatus.APPLIED, StepStatus.STALE, StepStatus.FAILED, StepStatus.SKIPPED}
)
# 关系提案的两种审计行，用 `model_info_json` 里的 `event` 区分（W5a）。
RELATION_DECISION_EVENT = "relation_decision"
RELATION_STEP_ACK_EVENT = "relation_step_ack"
_RELATION_AUDIT_EVENTS = frozenset({RELATION_DECISION_EVENT, RELATION_STEP_ACK_EVENT})


class WritebackStoreError(Exception):
    """存储层的业务错误（库约束之外的）。"""


class ProposalAlreadyExistsError(WritebackStoreError):
    """`proposal_id` 已存在；不覆盖。"""


class RecordNotFoundError(WritebackStoreError, LookupError):
    """要更新的提案、条目、步骤或操作不存在。"""


@dataclass(frozen=True)
class DedupHit:
    """去重查询命中的一个已有条目。"""

    dedup_key: str
    item_id: str
    proposal_id: str
    status: ItemStatus


@dataclass(frozen=True)
class StoredStep:
    """库里的一步：契约字段 + 状态和时间；`ops` 是这一步的全部操作（含跳过的），各带自己的状态。"""

    step_id: str
    proposal_id: str
    seq: int
    note_path: str
    base_fingerprint: str
    status: StepStatus
    observed_fingerprint: str | None
    after_fingerprint: str | None
    error_code: str | None
    error: str | None
    attempts: int
    dispatched_at: datetime | None
    acked_at: datetime | None
    created_at: str
    ops: tuple[WritebackOp, ...]

    def to_contract(
        self,
        *,
        exclude_op_statuses: Iterable[OpStatus] = (OpStatus.SKIPPED,),
    ) -> WritebackStep:
        """转成发给插件的 `WritebackStep`；默认去掉被跳过的操作（W2 卡 8）。"""
        excluded = {OpStatus(status) for status in exclude_op_statuses}
        return WritebackStep(
            step_id=self.step_id,
            proposal_id=self.proposal_id,
            seq=self.seq,
            note_path=self.note_path,
            base_fingerprint=self.base_fingerprint,
            ops=[op for op in self.ops if op.status not in excluded],
        )


# ---------------------------------------------------------------- 提案


def save_relation_proposal(
    connection: sqlite3.Connection,
    *,
    proposal: RelationProposal,
    thread_id: str,
    run_id: str | None = None,
) -> None:
    """写一份新的关系提案：`proposal` 一行 + `proposal_note` + `proposal_item`（`ops_json` 存模板）
    + `proposal_evidence`。`proposal_id` 已存在时抛 `ProposalAlreadyExistsError`，不覆盖。

    `proposal` 行：`action_type = relation_steward`，`target_note_path` = 新笔记，`approval_required = 1`，
    `before_hash` 留空，`status` 取 `proposal.status`（新提案是 pending），`risk_level` 取条目里最高的
    （没有条目时 low）。证据行的 `source_path` 是那一侧的笔记路径，`reason` 是 `note`，没有 `note`
    时是引文的前 200 字；`ordinal` 在整份提案内按条目、证据的先后编号。
    """
    if not thread_id:
        raise ValueError("thread_id must not be empty when saving a relation proposal.")
    existing = _query(
        connection,
        "SELECT 1 FROM proposal WHERE proposal_id = ? LIMIT 1;",
        (proposal.proposal_id,),
    ).fetchone()
    if existing is not None:
        raise ProposalAlreadyExistsError(f"proposal already exists: {proposal.proposal_id}")

    risk_level = max(
        (RiskLevel(item.risk_level) for item in proposal.items),
        key=_RISK_ORDER.__getitem__,
        default=RiskLevel.LOW,
    )
    connection.execute(
        """
        INSERT INTO proposal (
            proposal_id, thread_id, run_id, action_type, target_note_path, summary,
            risk_level, approval_required, idempotency_key, before_hash,
            status, analysis_run_id, decided_at, finished_at, created_at, updated_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, 1, NULL, NULL, ?, ?, ?, ?, ?, ?);
        """,
        (
            proposal.proposal_id,
            thread_id,
            run_id,
            RELATION_ACTION_TYPE,
            proposal.new_note_path,
            proposal.summary,
            risk_level.value,
            ProposalStatus(proposal.status).value,
            proposal.analysis_run_id,
            _db_time(proposal.decided_at),
            _db_time(proposal.finished_at),
            _db_time(proposal.created_at),
            _db_time(proposal.created_at),
        ),
    )
    if proposal.notes:
        connection.executemany(
            """
            INSERT INTO proposal_note (proposal_id, note_path, role, base_fingerprint)
            VALUES (?, ?, ?, ?);
            """,
            [
                (
                    proposal.proposal_id,
                    note.note_path,
                    NoteRole(note.role).value,
                    note.base_fingerprint,
                )
                for note in proposal.notes
            ],
        )

    item_rows: list[tuple[Any, ...]] = []
    evidence_rows: list[tuple[Any, ...]] = []
    for item in proposal.items:
        item_rows.append(_item_row(proposal.proposal_id, item))
        for evidence in item.evidence:
            ordinal = len(evidence_rows)
            side = NoteRole(evidence.side)
            section = item.new_section if side == NoteRole.NEW else item.old_section
            reason = evidence.note or evidence.quote[:EVIDENCE_REASON_QUOTE_CHARS]
            if not reason:
                raise ValueError(
                    f"evidence {ordinal} of item {item.item_id} has neither a note nor a quote."
                )
            evidence_rows.append(
                (
                    _evidence_id(proposal.proposal_id, ordinal),
                    proposal.proposal_id,
                    ordinal,
                    section.note_path,
                    reason,
                    item.item_id,
                    side.value,
                    evidence.quote,
                    int(evidence.verified),
                )
            )
    if item_rows:
        connection.executemany(
            """
            INSERT INTO proposal_item (
                item_id, proposal_id, ordinal, relation, confidence, risk_level, status,
                status_detail, reason,
                new_note_path, new_section_id, new_heading_path, new_start_line, new_end_line, new_text,
                old_note_path, old_section_id, old_heading_path, old_start_line, old_end_line, old_text,
                ops_json, draft, draft_edited, dedup_key, decision_ms
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
            """,
            item_rows,
        )
    if evidence_rows:
        connection.executemany(
            """
            INSERT INTO proposal_evidence (
                evidence_id, proposal_id, ordinal, source_path, reason,
                item_id, side, quote, verified
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?);
            """,
            evidence_rows,
        )


def load_relation_proposal(
    connection: sqlite3.Connection,
    proposal_id: str,
) -> RelationProposal | None:
    """读一份关系提案（含各篇指纹、条目、模板操作、证据）；不存在或不是关系提案时返回 None。

    `notes` 按“新笔记在前，旧笔记按路径”排序；`items` 按 `ordinal`；证据按保存时的先后。
    证据的 `note`：库里的 `reason` 等于引文前 200 字时读成 None（空串的 `note` 也读成 None）。
    """
    row = _query(
        connection,
        """
        SELECT proposal_id, target_note_path, status, summary, analysis_run_id,
               created_at, decided_at, finished_at
        FROM proposal
        WHERE proposal_id = ? AND action_type = ?;
        """,
        (proposal_id, RELATION_ACTION_TYPE),
    ).fetchone()
    if row is None:
        return None

    note_rows = _query(
        connection,
        """
        SELECT note_path, role, base_fingerprint
        FROM proposal_note
        WHERE proposal_id = ?
        ORDER BY CASE role WHEN 'new' THEN 0 ELSE 1 END, note_path;
        """,
        (proposal_id,),
    ).fetchall()
    evidence_by_item: dict[str, list[ItemEvidence]] = {}
    for evidence_row in _query(
        connection,
        """
        SELECT item_id, side, quote, verified, reason
        FROM proposal_evidence
        WHERE proposal_id = ? AND item_id IS NOT NULL
        ORDER BY ordinal;
        """,
        (proposal_id,),
    ).fetchall():
        quote = evidence_row["quote"] or ""
        reason = evidence_row["reason"]
        evidence_by_item.setdefault(evidence_row["item_id"], []).append(
            ItemEvidence(
                side=evidence_row["side"],
                quote=quote,
                verified=bool(evidence_row["verified"]),
                note=None if reason == quote[:EVIDENCE_REASON_QUOTE_CHARS] else reason,
            )
        )
    item_rows = _query(
        connection,
        "SELECT * FROM proposal_item WHERE proposal_id = ? ORDER BY ordinal;",
        (proposal_id,),
    ).fetchall()

    return RelationProposal(
        proposal_id=row["proposal_id"],
        new_note_path=row["target_note_path"],
        status=row["status"],
        summary=row["summary"],
        analysis_run_id=row["analysis_run_id"],
        notes=[
            NoteFingerprint(
                note_path=note_row["note_path"],
                role=note_row["role"],
                base_fingerprint=note_row["base_fingerprint"],
            )
            for note_row in note_rows
        ],
        items=[
            _item_from_row(item_row, evidence_by_item.get(item_row["item_id"], []))
            for item_row in item_rows
        ],
        created_at=_parse_time(row["created_at"]),
        decided_at=_parse_time(row["decided_at"]),
        finished_at=_parse_time(row["finished_at"]),
    )


def list_relation_proposals(
    connection: sqlite3.Connection,
    *,
    status: ProposalStatus | str | None = None,
) -> list[RelationProposal]:
    """列出关系提案（可按状态过滤），按创建时间、提案号排序；不含旧提案。"""
    if status is None:
        rows = _query(
            connection,
            """
            SELECT proposal_id FROM proposal
            WHERE action_type = ?
            ORDER BY created_at, proposal_id;
            """,
            (RELATION_ACTION_TYPE,),
        ).fetchall()
    else:
        rows = _query(
            connection,
            """
            SELECT proposal_id FROM proposal
            WHERE action_type = ? AND status = ?
            ORDER BY created_at, proposal_id;
            """,
            (RELATION_ACTION_TYPE, ProposalStatus(status).value),
        ).fetchall()
    proposals: list[RelationProposal] = []
    for row in rows:
        proposal = load_relation_proposal(connection, row["proposal_id"])
        if proposal is not None:
            proposals.append(proposal)
    return proposals


def set_proposal_status(
    connection: sqlite3.Connection,
    proposal_id: str,
    status: ProposalStatus | str,
    *,
    decided_at: datetime | None = None,
    finished_at: datetime | None = None,
) -> None:
    """改关系提案的状态；`decided_at` / `finished_at` 给了才写，None 表示不动。不存在时抛 `RecordNotFoundError`。"""
    cursor = connection.execute(
        """
        UPDATE proposal
        SET status = ?,
            decided_at = COALESCE(?, decided_at),
            finished_at = COALESCE(?, finished_at),
            updated_at = CURRENT_TIMESTAMP
        WHERE proposal_id = ? AND action_type = ?;
        """,
        (
            ProposalStatus(status).value,
            _db_time(decided_at),
            _db_time(finished_at),
            proposal_id,
            RELATION_ACTION_TYPE,
        ),
    )
    if cursor.rowcount == 0:
        raise RecordNotFoundError(f"relation proposal not found: {proposal_id}")


def get_relation_proposal_thread_id(
    connection: sqlite3.Connection,
    proposal_id: str,
) -> str | None:
    """关系提案的 `thread_id`（审计行用）；不存在或不是关系提案时返回 None。"""
    row = _query(
        connection,
        "SELECT thread_id FROM proposal WHERE proposal_id = ? AND action_type = ?;",
        (proposal_id, RELATION_ACTION_TYPE),
    ).fetchone()
    return None if row is None else row["thread_id"]


# ---------------------------------------------------------------- 审计


def append_relation_audit_row(
    connection: sqlite3.Connection,
    *,
    thread_id: str,
    proposal_id: str,
    target_note_path: str,
    event: str,
    created_at: datetime,
    approval_status: str | None = None,
    reviewer: str | None = None,
    approval_decided_at: datetime | None = None,
    before_hash: str | None = None,
    after_hash: str | None = None,
    writeback_applied: bool = False,
    error: str | None = None,
    approval_payload: Mapping[str, Any] | None = None,
    writeback_result: Mapping[str, Any] | None = None,
    latency_ms: int | None = None,
) -> str:
    """往 `audit_log` 追加一行关系提案的审计（只追加、不提交），返回 `audit_event_id`。

    固定填：`action_type = relation_steward`、`approval_required = 1`、
    `model_info_json = {"event": event}`（`event` 只能是 `relation_decision` / `relation_step_ack`）。
    `approval_status` 的取值由库约束（approved / rejected / edited / NULL）。
    """
    if event not in _RELATION_AUDIT_EVENTS:
        raise ValueError(f"unknown relation audit event {event!r}")
    if not thread_id:
        raise ValueError("thread_id must not be empty for a relation audit row.")
    audit_event_id = f"audit_{uuid4().hex}"
    connection.execute(
        """
        INSERT INTO audit_log (
            audit_event_id, thread_id, run_id, proposal_id, action_type, target_note_path,
            approval_required, approval_status, reviewer, approval_comment, approval_decided_at,
            before_hash, after_hash, writeback_applied, error,
            retrieved_chunk_ids_json, model_info_json, approval_payload_json,
            writeback_result_json, applied_patch_ops_json, latency_ms, created_at
        )
        VALUES (?, ?, NULL, ?, ?, ?, 1, ?, ?, NULL, ?, ?, ?, ?, ?, '[]', ?, ?, ?, '[]', ?, ?);
        """,
        (
            audit_event_id,
            thread_id,
            proposal_id,
            RELATION_ACTION_TYPE,
            target_note_path,
            approval_status,
            reviewer,
            _db_time(approval_decided_at),
            before_hash,
            after_hash,
            int(bool(writeback_applied)),
            error,
            _json_dumps({"event": event}),
            _json_dumps(dict(approval_payload or {})),
            _json_dumps(dict(writeback_result or {})),
            latency_ms,
            _db_time(created_at),
        ),
    )
    return audit_event_id


def load_relation_decision_payload(
    connection: sqlite3.Connection,
    proposal_id: str,
) -> dict[str, Any] | None:
    """这份提案记下的那次决定（`relation_decision` 审计行的 `approval_payload_json`）；
    没有时返回 None。有多行时取最早的一行（正常只会有一行）。
    """
    rows = _query(
        connection,
        """
        SELECT model_info_json, approval_payload_json
        FROM audit_log
        WHERE proposal_id = ? AND action_type = ?
        ORDER BY created_at, rowid;
        """,
        (proposal_id, RELATION_ACTION_TYPE),
    ).fetchall()
    for row in rows:
        try:
            model_info = json.loads(row["model_info_json"] or "{}")
        except json.JSONDecodeError:
            continue
        if isinstance(model_info, dict) and model_info.get("event") == RELATION_DECISION_EVENT:
            payload = json.loads(row["approval_payload_json"] or "{}")
            return payload if isinstance(payload, dict) else None
    return None


# ---------------------------------------------------------------- 条目


def find_items_by_dedup_keys(
    connection: sqlite3.Connection,
    dedup_keys: Iterable[str],
    *,
    statuses: Iterable[ItemStatus | str],
) -> dict[str, list[DedupHit]]:
    """按去重指纹查状态在 `statuses` 里的已有条目；返回 {key: [命中的条目]}，没命中的 key 不出现。

    同一个 key 的命中按提案创建时间、提案号、条目序号排序。
    """
    keys = list(dict.fromkeys(dedup_keys))
    status_values = list(dict.fromkeys(ItemStatus(status).value for status in statuses))
    hits: dict[str, list[DedupHit]] = {}
    if not keys or not status_values:
        return hits
    status_marks = ", ".join("?" for _ in status_values)
    for chunk in _chunks(keys):
        key_marks = ", ".join("?" for _ in chunk)
        rows = _query(
            connection,
            f"""
            SELECT item.dedup_key, item.item_id, item.proposal_id, item.status
            FROM proposal_item AS item
            JOIN proposal ON proposal.proposal_id = item.proposal_id
            WHERE item.dedup_key IN ({key_marks}) AND item.status IN ({status_marks})
            ORDER BY item.dedup_key, proposal.created_at, item.proposal_id, item.ordinal;
            """,
            (*chunk, *status_values),
        ).fetchall()
        for row in rows:
            hits.setdefault(row["dedup_key"], []).append(
                DedupHit(
                    dedup_key=row["dedup_key"],
                    item_id=row["item_id"],
                    proposal_id=row["proposal_id"],
                    status=ItemStatus(row["status"]),
                )
            )
    return hits


def update_item(
    connection: sqlite3.Connection,
    item_id: str,
    *,
    status: ItemStatus | str,
    status_detail: str | None = None,
    draft_edited: str | None = None,
    decided_at: datetime | None = None,
    decision_ms: int | None = None,
) -> None:
    """改一个条目。`status` 和 `status_detail` 总是写（`status_detail` 描述的是新状态，None 即清空）；
    `draft_edited` / `decided_at` / `decision_ms` 给了才写，None 表示不动。不存在时抛 `RecordNotFoundError`。
    """
    cursor = connection.execute(
        """
        UPDATE proposal_item
        SET status = ?,
            status_detail = ?,
            draft_edited = COALESCE(?, draft_edited),
            decided_at = COALESCE(?, decided_at),
            decision_ms = COALESCE(?, decision_ms),
            updated_at = CURRENT_TIMESTAMP
        WHERE item_id = ?;
        """,
        (
            ItemStatus(status).value,
            status_detail,
            draft_edited,
            _db_time(decided_at),
            decision_ms,
            item_id,
        ),
    )
    if cursor.rowcount == 0:
        raise RecordNotFoundError(f"proposal item not found: {item_id}")


def load_item_decided_at(
    connection: sqlite3.Connection,
    proposal_id: str,
) -> dict[str, datetime | None]:
    """一份提案里每个条目的决定时间 {item_id: decided_at}；没决定过的是 None（`ProposalItem` 契约里没有这个字段）。"""
    rows = _query(
        connection,
        "SELECT item_id, decided_at FROM proposal_item WHERE proposal_id = ? ORDER BY ordinal;",
        (proposal_id,),
    ).fetchall()
    return {row["item_id"]: _parse_time(row["decided_at"]) for row in rows}


# ---------------------------------------------------------------- 步骤和操作


def insert_steps(connection: sqlite3.Connection, steps: Sequence[WritebackStep]) -> None:
    """一次写入一份提案的全部步骤和定稿操作：步骤状态 planned、`attempts = 0`；
    操作按在 `ops` 里的先后编 `ordinal`，状态取各自的 `status`。

    所有步骤必须属于同一份提案，每个操作的 `note_path` 必须等于所在步骤的，否则抛 `ValueError`。
    定稿文本的校验（`validate_final_op`）由调用方在这之前做。
    """
    if not steps:
        return
    proposal_ids = {step.proposal_id for step in steps}
    if len(proposal_ids) != 1:
        raise ValueError(f"insert_steps expects steps of one proposal, got {sorted(proposal_ids)}")
    step_rows: list[tuple[Any, ...]] = []
    op_rows: list[tuple[Any, ...]] = []
    for step in steps:
        step_rows.append(
            (
                step.step_id,
                step.proposal_id,
                step.seq,
                step.note_path,
                step.base_fingerprint,
                StepStatus.PLANNED.value,
            )
        )
        for ordinal, op in enumerate(step.ops):
            if op.note_path != step.note_path:
                raise ValueError(
                    f"op {op.op_id} targets {op.note_path!r} but step {step.step_id} "
                    f"targets {step.note_path!r}"
                )
            op_rows.append(
                (
                    op.op_id,
                    step.step_id,
                    op.item_id,
                    ordinal,
                    op.kind.value,
                    op.primitive.value,
                    op.line,
                    op.line_text,
                    op.end_line,
                    op.end_text,
                    op.text,
                    OpStatus(op.status).value,
                )
            )
    connection.executemany(
        """
        INSERT INTO writeback_step (step_id, proposal_id, seq, note_path, base_fingerprint, status)
        VALUES (?, ?, ?, ?, ?, ?);
        """,
        step_rows,
    )
    if op_rows:
        connection.executemany(
            """
            INSERT INTO writeback_op (
                op_id, step_id, item_id, ordinal, kind, primitive,
                line, line_text, end_line, end_text, text, status
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
            """,
            op_rows,
        )


def load_steps(connection: sqlite3.Connection, proposal_id: str) -> list[StoredStep]:
    """读一份提案的全部步骤（按 `seq`），每步带全部操作和各自的状态。"""
    rows = _query(
        connection,
        "SELECT * FROM writeback_step WHERE proposal_id = ? ORDER BY seq;",
        (proposal_id,),
    ).fetchall()
    return _build_steps(connection, rows)


def get_step(connection: sqlite3.Connection, step_id: str) -> StoredStep | None:
    """读一步（带全部操作和各自的状态）；不存在返回 None。"""
    row = _query(
        connection,
        "SELECT * FROM writeback_step WHERE step_id = ?;",
        (step_id,),
    ).fetchone()
    if row is None:
        return None
    return _build_steps(connection, [row])[0]


def mark_step_dispatched(
    connection: sqlite3.Connection,
    step_id: str,
    *,
    now: datetime,
) -> None:
    """标“已下发”：状态 dispatched、`attempts + 1`、`dispatched_at = now`（再次下发时更新为最新一次）。"""
    cursor = connection.execute(
        """
        UPDATE writeback_step
        SET status = ?, attempts = attempts + 1, dispatched_at = ?
        WHERE step_id = ?;
        """,
        (StepStatus.DISPATCHED.value, _db_time(now), step_id),
    )
    if cursor.rowcount == 0:
        raise RecordNotFoundError(f"writeback step not found: {step_id}")


def record_step_result(
    connection: sqlite3.Connection,
    step_id: str,
    *,
    status: StepStatus | str,
    observed_fingerprint: str | None = None,
    after_fingerprint: str | None = None,
    error_code: StepErrorCode | str | None = None,
    error: str | None = None,
    now: datetime,
) -> None:
    """记一步的结果：`status` 只能是 applied / stale / failed / skipped；写入两个指纹、
    `error_code`（须是 14.2 的取值）、`error`，`acked_at = now`。不存在时抛 `RecordNotFoundError`。
    """
    step_status = StepStatus(status)
    if step_status not in _RESULT_STEP_STATUSES:
        raise ValueError(f"record_step_result does not accept status {step_status.value!r}")
    error_code_value = None if error_code is None else StepErrorCode(error_code).value
    cursor = connection.execute(
        """
        UPDATE writeback_step
        SET status = ?, observed_fingerprint = ?, after_fingerprint = ?,
            error_code = ?, error = ?, acked_at = ?
        WHERE step_id = ?;
        """,
        (
            step_status.value,
            observed_fingerprint,
            after_fingerprint,
            error_code_value,
            error,
            _db_time(now),
            step_id,
        ),
    )
    if cursor.rowcount == 0:
        raise RecordNotFoundError(f"writeback step not found: {step_id}")


def set_op_statuses(
    connection: sqlite3.Connection,
    op_ids: Iterable[str],
    status: OpStatus | str,
) -> None:
    """把一批操作改成同一个状态；有不存在的编号时抛 `RecordNotFoundError`（调用方回滚）。"""
    ids = list(dict.fromkeys(op_ids))
    if not ids:
        return
    status_value = OpStatus(status).value
    updated = 0
    for chunk in _chunks(ids):
        marks = ", ".join("?" for _ in chunk)
        cursor = connection.execute(
            f"UPDATE writeback_op SET status = ? WHERE op_id IN ({marks});",
            (status_value, *chunk),
        )
        updated += cursor.rowcount
    if updated != len(ids):
        existing: set[str] = set()
        for chunk in _chunks(ids):
            marks = ", ".join("?" for _ in chunk)
            existing.update(
                row["op_id"]
                for row in _query(
                    connection,
                    f"SELECT op_id FROM writeback_op WHERE op_id IN ({marks});",
                    tuple(chunk),
                ).fetchall()
            )
        missing = [op_id for op_id in ids if op_id not in existing]
        raise RecordNotFoundError(f"writeback ops not found: {missing}")


def list_unconfirmed_steps(connection: sqlite3.Connection) -> list[StoredStep]:
    """所有“已下发、未确认”（dispatched）的步骤，按下发时间（再按提案号、`seq`）排序。"""
    rows = _query(
        connection,
        """
        SELECT * FROM writeback_step
        WHERE status = ?
        ORDER BY dispatched_at, proposal_id, seq;
        """,
        (StepStatus.DISPATCHED.value,),
    ).fetchall()
    return _build_steps(connection, rows)


# ---------------------------------------------------------------- 内部


def _query(
    connection: sqlite3.Connection,
    sql: str,
    params: Sequence[Any] = (),
) -> sqlite3.Cursor:
    cursor = connection.cursor()
    cursor.row_factory = sqlite3.Row
    return cursor.execute(sql, params)


def _chunks(values: list[str]) -> Iterable[list[str]]:
    for start in range(0, len(values), _SQL_IN_CHUNK):
        yield values[start : start + _SQL_IN_CHUNK]


def _db_time(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"timezone-aware datetime required, got naive {value!r}")
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds")


def _parse_time(value: str | None) -> datetime | None:
    if value is None:
        return None
    return datetime.fromisoformat(value)


def _evidence_id(proposal_id: str, ordinal: int) -> str:
    # 和旧提案证据行同一种编号方式（evid_ + sha1(提案号:序号) 前 16 位）。
    digest = hashlib.sha1(f"{proposal_id}:{ordinal}".encode("utf-8")).hexdigest()
    return f"evid_{digest[:16]}"


def _json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _item_row(proposal_id: str, item: ProposalItem) -> tuple[Any, ...]:
    new, old = item.new_section, item.old_section
    return (
        item.item_id,
        proposal_id,
        item.ordinal,
        item.relation.value,
        item.confidence,
        RiskLevel(item.risk_level).value,
        ItemStatus(item.status).value,
        item.status_detail,
        item.reason,
        new.note_path,
        new.section_id,
        new.heading_path,
        new.start_line,
        new.end_line,
        new.text,
        old.note_path,
        old.section_id,
        old.heading_path,
        old.start_line,
        old.end_line,
        old.text,
        _json_dumps([op.model_dump(mode="json") for op in item.ops]),
        item.draft,
        item.draft_edited,
        item.dedup_key,
        item.decision_ms,
    )


def _section_from_row(row: sqlite3.Row, side: str) -> SectionSnapshot:
    return SectionSnapshot(
        note_path=row[f"{side}_note_path"],
        section_id=row[f"{side}_section_id"],
        heading_path=row[f"{side}_heading_path"],
        start_line=row[f"{side}_start_line"],
        end_line=row[f"{side}_end_line"],
        text=row[f"{side}_text"],
    )


def _item_from_row(row: sqlite3.Row, evidence: list[ItemEvidence]) -> ProposalItem:
    return ProposalItem(
        item_id=row["item_id"],
        ordinal=row["ordinal"],
        relation=row["relation"],
        confidence=row["confidence"],
        risk_level=row["risk_level"],
        status=row["status"],
        status_detail=row["status_detail"],
        reason=row["reason"],
        new_section=_section_from_row(row, "new"),
        old_section=_section_from_row(row, "old"),
        evidence=evidence,
        ops=[WritebackOp.model_validate(op) for op in json.loads(row["ops_json"])],
        draft=row["draft"],
        draft_edited=row["draft_edited"],
        dedup_key=row["dedup_key"],
        decision_ms=row["decision_ms"],
    )


def _build_steps(connection: sqlite3.Connection, rows: list[sqlite3.Row]) -> list[StoredStep]:
    if not rows:
        return []
    note_path_by_step = {row["step_id"]: row["note_path"] for row in rows}
    ops_by_step: dict[str, list[WritebackOp]] = {step_id: [] for step_id in note_path_by_step}
    for chunk in _chunks(list(note_path_by_step)):
        marks = ", ".join("?" for _ in chunk)
        for op_row in _query(
            connection,
            f"""
            SELECT * FROM writeback_op
            WHERE step_id IN ({marks})
            ORDER BY step_id, ordinal;
            """,
            tuple(chunk),
        ).fetchall():
            step_id = op_row["step_id"]
            ops_by_step[step_id].append(
                WritebackOp(
                    op_id=op_row["op_id"],
                    item_id=op_row["item_id"],
                    note_path=note_path_by_step[step_id],
                    kind=op_row["kind"],
                    primitive=op_row["primitive"],
                    line=op_row["line"],
                    line_text=op_row["line_text"],
                    end_line=op_row["end_line"],
                    end_text=op_row["end_text"],
                    text=op_row["text"],
                    status=op_row["status"],
                )
            )
    return [
        StoredStep(
            step_id=row["step_id"],
            proposal_id=row["proposal_id"],
            seq=row["seq"],
            note_path=row["note_path"],
            base_fingerprint=row["base_fingerprint"],
            status=StepStatus(row["status"]),
            observed_fingerprint=row["observed_fingerprint"],
            after_fingerprint=row["after_fingerprint"],
            error_code=row["error_code"],
            error=row["error"],
            attempts=row["attempts"],
            dispatched_at=_parse_time(row["dispatched_at"]),
            acked_at=_parse_time(row["acked_at"]),
            created_at=row["created_at"],
            ops=tuple(ops_by_step[row["step_id"]]),
        )
        for row in rows
    ]
