"""关系提案的编排：决定 → 步骤、下发、回报、对账（W5a）。

规则见 W5a 卡“任务方案与取舍”（含“派出前的补充”），设计依据见 W2 卡第 6、14 节。

约定：
- 三个会写库的函数（`submit_decision`、`next_step`、`ack_step`）各自开一个写事务：先
  `BEGIN IMMEDIATE` 拿写锁，再读状态、判断、写入，最后提交；中途抛异常整段回滚。所以两个同时到的
  请求不会都通过“还是待审 / 还是已下发”的检查。调用方传进来的连接不能有没结束的事务。
- 两个只读函数在一个读事务里读，拿到同一时刻的快照。
- 步骤只在 `submit_decision` 里产生，只含用户批准的条目的操作；没有别的路径能产生步骤。
- 存储、指纹、渲染和校验全部用 W3 的 `store` / `fingerprint` / `ops`。
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
from pathlib import Path
import re
import sqlite3
from typing import Any

from pydantic import ValidationError

from app.contracts.writeback import (
    Decision,
    ItemDecision,
    ItemStatus,
    ItemStatusView,
    NextStepResponse,
    OpPrimitive,
    OpStatus,
    ProposalDecisionRequest,
    ProposalDecisionResponse,
    ProposalItem,
    ProposalStatus,
    RelationProposal,
    RelationProposalListResponse,
    StepAckRequest,
    StepAckResponse,
    StepOutcome,
    StepStatus,
    UnconfirmedStepsResponse,
    WritebackOp,
    WritebackStep,
)
from app.path_semantics import PathContractError, normalize_to_vault_relative, resolve_vault_relative
from app.writeback.fingerprint import NoteDecodeError, derive_op_id, fingerprint_file
from app.writeback.ops import (
    DRAFT_PLACEHOLDER,
    WritebackValidationError,
    render_ops,
    validate_draft,
    validate_final_op,
)
from app.writeback.store import (
    RELATION_DECISION_EVENT,
    RELATION_STEP_ACK_EVENT,
    StoredStep,
    append_relation_audit_row,
    get_relation_proposal_thread_id,
    get_step,
    insert_steps,
    list_relation_proposals,
    list_unconfirmed_steps,
    load_item_decided_at,
    load_relation_decision_payload,
    load_relation_proposal,
    load_steps,
    mark_step_dispatched,
    record_step_result,
    set_op_statuses,
    set_proposal_status,
    update_item,
)


__all__ = [
    "WritebackConflict",
    "WritebackNotFound",
    "WritebackValidationError",
    "ack_step",
    "list_proposals",
    "list_unconfirmed",
    "next_step",
    "submit_decision",
]


FINGERPRINT_RE = re.compile(r"fp1:[0-9a-f]{64}")
STEP_ID_PREFIX = "step_"
STEP_ID_HEX_LENGTH = 12

# status_detail 的取值（`applied`、`approved`、`rejected`、`skipped`、`recorded` 时为空）。
# 决定时：
DETAIL_NEW_NOTE_CHANGED = "new_note_changed"
DETAIL_OLD_NOTE_CHANGED = "old_note_changed"
DETAIL_OVERLAP = "overlap"
DETAIL_BAD_NOTE_PATH = "bad_note_path"
DETAIL_INVALID_OP = "invalid_op"  # 写成 "invalid_op:<W3 校验的规则短名>"
DETAIL_OP_ID_MISMATCH = "op_id_mismatch"
DETAIL_MULTIPLE_OPS_ON_NOTE = "multiple_ops_on_note"
DETAIL_DUPLICATE_OP_ID = "duplicate_op_id"
DETAIL_NO_OPS = "no_ops"
# 执行后：
DETAIL_STEP_STALE = "step_stale"
DETAIL_STEP_FAILED = "step_failed"  # 有错误码时写成 "step_failed:<error_code>"
DETAIL_OP_SKIPPED = "op_skipped"
DETAIL_PARTIAL = "partial"  # 写成 "partial:<第一个没写成的操作的原因>"

_TERMINAL_PROPOSAL_STATUSES = frozenset(
    {ProposalStatus.DONE, ProposalStatus.PARTIAL, ProposalStatus.STALE}
)
# “用户批准过”的条目状态（终态规则）。
_APPROVED_EVER_ITEM_STATUSES = frozenset(
    {ItemStatus.APPLIED, ItemStatus.PARTIAL, ItemStatus.STALE, ItemStatus.FAILED}
)
# 更靠前的步骤里同一条目有这些状态的操作 → 后面步骤里它的操作跳过。
_BLOCKING_OP_STATUSES = frozenset({OpStatus.STALE, OpStatus.FAILED, OpStatus.SKIPPED})
_ACKED_STEP_STATUSES = frozenset({StepStatus.APPLIED, StepStatus.STALE, StepStatus.FAILED})
_STEP_STATUS_BY_OUTCOME = {
    StepOutcome.APPLIED: StepStatus.APPLIED,
    StepOutcome.ALREADY_APPLIED: StepStatus.APPLIED,
    StepOutcome.STALE: StepStatus.STALE,
    StepOutcome.FAILED: StepStatus.FAILED,
}
_WRITTEN_OUTCOMES = frozenset({StepOutcome.APPLIED, StepOutcome.ALREADY_APPLIED})


class WritebackServiceError(Exception):
    """编排层的业务错误。"""


class WritebackNotFound(WritebackServiceError, LookupError):
    """提案或步骤不存在（接口映射成 404）。"""


class WritebackConflict(WritebackServiceError):
    """和当前状态冲突（接口映射成 409）。"""


# ---------------------------------------------------------------- 提交决定


def submit_decision(
    connection: sqlite3.Connection,
    *,
    proposal_id: str,
    request: ProposalDecisionRequest,
    vault_dir: Path,
    now: datetime | None = None,
) -> ProposalDecisionResponse:
    """提交一轮决定：记决定、从磁盘提前拦过期、建步骤和操作、定提案状态、记一行审计，全在一个事务里。

    提案不存在 → `WritebackNotFound`；已经决定过：和记下的那次决定相同 → 原样返回当前状态，
    不同 → `WritebackConflict`；请求不合规 → `WritebackValidationError`，什么都不写。
    """
    now = _resolve_now(now)
    with _write_transaction(connection):
        proposal = load_relation_proposal(connection, proposal_id)
        if proposal is None:
            raise WritebackNotFound(f"relation proposal not found: {proposal_id}")
        if proposal.status != ProposalStatus.PENDING:
            recorded = load_relation_decision_payload(connection, proposal_id)
            if recorded is None or not _same_decision(request, recorded):
                raise WritebackConflict(
                    f"proposal {proposal_id} was already decided ({proposal.status.value}) "
                    "with a different decision"
                )
            return _decision_response(connection, proposal_id)

        _check_pending_proposal(connection, proposal)
        decisions = _validate_decision_request(proposal, request)

        recorded_fingerprints = {note.note_path: note.base_fingerprint for note in proposal.notes}
        outcomes, steps = _plan_decision(
            proposal,
            decisions,
            recorded_fingerprints=recorded_fingerprints,
            note_unchanged=_note_checker(vault_dir, recorded_fingerprints),
        )

        for item in proposal.items:
            decision = decisions.get(item.item_id)
            if decision is None:
                continue
            outcome = outcomes[item.item_id]
            update_item(
                connection,
                item.item_id,
                status=outcome.status,
                status_detail=outcome.detail,
                draft_edited=decision.draft_edited,
                decided_at=now,
                decision_ms=decision.decision_ms,
            )
        insert_steps(connection, steps)

        if steps:
            set_proposal_status(connection, proposal_id, ProposalStatus.EXECUTING, decided_at=now)
        else:
            terminal = _terminal_status(_decided_item_statuses(connection, proposal_id))
            set_proposal_status(connection, proposal_id, terminal, decided_at=now, finished_at=now)

        response = _decision_response(connection, proposal_id)
        approvals = [d for d in decisions.values() if d.decision == Decision.APPROVE]
        if any(d.draft_edited is not None for d in approvals):
            approval_status = "edited"
        elif approvals:
            approval_status = "approved"
        else:
            approval_status = "rejected"
        append_relation_audit_row(
            connection,
            thread_id=_thread_id(connection, proposal_id),
            proposal_id=proposal_id,
            target_note_path=proposal.new_note_path,
            event=RELATION_DECISION_EVENT,
            created_at=now,
            approval_status=approval_status,
            reviewer=request.reviewer,
            approval_decided_at=now,
            approval_payload=request.model_dump(mode="json"),
            writeback_result={
                "proposal_status": response.proposal_status.value,
                "items": [view.model_dump(mode="json") for view in response.items],
                "step_ids": [step.step_id for step in steps],
            },
        )
        return response


# ---------------------------------------------------------------- 取下一步


def next_step(
    connection: sqlite3.Connection,
    *,
    proposal_id: str,
    now: datetime | None = None,
) -> NextStepResponse:
    """取下一步并标“已下发”；已下发没回报的再取还是同一步；没有了返回提案的最终状态。

    提案不存在 → `WritebackNotFound`；还是待审 → `WritebackConflict`；已是终态 → 返回终态、`step = None`。
    """
    now = _resolve_now(now)
    with _write_transaction(connection):
        proposal = load_relation_proposal(connection, proposal_id)
        if proposal is None:
            raise WritebackNotFound(f"relation proposal not found: {proposal_id}")
        if proposal.status == ProposalStatus.PENDING:
            raise WritebackConflict(f"proposal {proposal_id} is still pending; submit a decision first")
        if proposal.status in _TERMINAL_PROPOSAL_STATUSES:
            return NextStepResponse(proposal_id=proposal_id, proposal_status=proposal.status, step=None)

        steps = load_steps(connection, proposal_id)
        for step in steps:
            if step.status == StepStatus.DISPATCHED:
                return _dispatch(connection, proposal_id, step.step_id, now)

        blocked_items: set[str] = set()
        for step in steps:
            if step.status != StepStatus.PLANNED:
                blocked_items.update(
                    op.item_id for op in step.ops if op.status in _BLOCKING_OP_STATUSES
                )
                continue
            to_skip = [
                op.op_id
                for op in step.ops
                if op.status == OpStatus.PLANNED and op.item_id in blocked_items
            ]
            set_op_statuses(connection, to_skip, OpStatus.SKIPPED)
            skipped = set(to_skip)
            remaining = [
                op for op in step.ops if op.status == OpStatus.PLANNED and op.op_id not in skipped
            ]
            if remaining:
                return _dispatch(connection, proposal_id, step.step_id, now)
            record_step_result(connection, step.step_id, status=StepStatus.SKIPPED, now=now)
            blocked_items.update(
                op.item_id
                for op in step.ops
                if op.op_id in skipped or op.status in _BLOCKING_OP_STATUSES
            )

        _refresh_item_statuses(connection, proposal_id)
        final_status = _finish_if_no_steps_left(connection, proposal_id, now)
        return NextStepResponse(proposal_id=proposal_id, proposal_status=final_status, step=None)


# ---------------------------------------------------------------- 回报


def ack_step(
    connection: sqlite3.Connection,
    *,
    step_id: str,
    request: StepAckRequest,
    now: datetime | None = None,
) -> StepAckResponse:
    """回报一步的结果；幂等。

    请求不合规 → `WritebackValidationError`；步骤不存在 → `WritebackNotFound`；
    已回报过：结果一致（applied 和 already_applied 算一致）→ 原样返回当前状态，不一致 → `WritebackConflict`；
    还没下发（planned）或已跳过 → `WritebackConflict`。
    """
    now = _resolve_now(now)
    _validate_ack_request(request)
    target_status = _STEP_STATUS_BY_OUTCOME[request.outcome]
    with _write_transaction(connection):
        step = get_step(connection, step_id)
        if step is None:
            raise WritebackNotFound(f"writeback step not found: {step_id}")
        if step.status in _ACKED_STEP_STATUSES:
            if step.status != target_status:
                raise WritebackConflict(
                    f"step {step_id} was already acked as {step.status.value}; "
                    f"got {request.outcome.value}"
                )
            return _ack_response(connection, step_id)
        if step.status != StepStatus.DISPATCHED:
            raise WritebackConflict(
                f"step {step_id} is {step.status.value}, not dispatched; it cannot be acked"
            )
        proposal = load_relation_proposal(connection, step.proposal_id)
        if proposal is None or proposal.status != ProposalStatus.EXECUTING:
            raise WritebackConflict(
                f"step {step_id} is dispatched but its proposal is not executing"
            )

        after_fingerprint = request.after_fingerprint
        if request.outcome == StepOutcome.ALREADY_APPLIED and after_fingerprint is None:
            # 这时笔记里已经有标记，看到的就是写后的内容（W5a 卡补充 3）。
            after_fingerprint = request.observed_fingerprint
        error_code = request.error_code if request.outcome == StepOutcome.FAILED else None
        record_step_result(
            connection,
            step_id,
            status=target_status,
            observed_fingerprint=request.observed_fingerprint,
            after_fingerprint=after_fingerprint,
            error_code=error_code,
            error=request.error,
            now=now,
        )
        acked_op_ids = [op.op_id for op in step.ops if op.status != OpStatus.SKIPPED]
        set_op_statuses(connection, acked_op_ids, OpStatus(target_status.value))

        _refresh_item_statuses(connection, step.proposal_id)
        _finish_if_no_steps_left(connection, step.proposal_id, now)

        error_text = request.error
        if error_text is None and error_code is not None:
            error_text = error_code.value
        append_relation_audit_row(
            connection,
            thread_id=_thread_id(connection, step.proposal_id),
            proposal_id=step.proposal_id,
            target_note_path=step.note_path,
            event=RELATION_STEP_ACK_EVENT,
            created_at=now,
            before_hash=step.base_fingerprint,
            after_hash=after_fingerprint,
            writeback_applied=request.outcome in _WRITTEN_OUTCOMES,
            error=error_text,
            writeback_result={
                "step_id": step.step_id,
                "seq": step.seq,
                "note_path": step.note_path,
                "outcome": request.outcome.value,
                "error_code": None if error_code is None else error_code.value,
                "op_ids": acked_op_ids,
                "observed_fingerprint": request.observed_fingerprint,
            },
            latency_ms=_latency_ms(step.dispatched_at, now),
        )
        return _ack_response(connection, step_id)


# ---------------------------------------------------------------- 只读


def list_unconfirmed(connection: sqlite3.Connection) -> UnconfirmedStepsResponse:
    """所有“已下发、未确认”的步骤（只含没被跳过的操作），给插件启动时对账。"""
    with _read_snapshot(connection):
        steps = list_unconfirmed_steps(connection)
    return UnconfirmedStepsResponse(steps=[step.to_contract() for step in steps])


def list_proposals(
    connection: sqlite3.Connection,
    *,
    status: ProposalStatus | str | None = None,
) -> RelationProposalListResponse:
    """列出关系提案（可按状态过滤）；状态值不合法 → `WritebackValidationError`。"""
    status_value: ProposalStatus | None = None
    if status is not None:
        try:
            status_value = ProposalStatus(status)
        except ValueError as exc:
            raise WritebackValidationError(
                "invalid_status", f"unknown proposal status {status!r}"
            ) from exc
    with _read_snapshot(connection):
        proposals = list_relation_proposals(connection, status=status_value)
    return RelationProposalListResponse(proposals=proposals)


# ---------------------------------------------------------------- 事务


@contextmanager
def _write_transaction(connection: sqlite3.Connection) -> Iterator[None]:
    # 先拿写锁再读：Python sqlite3 默认（legacy）只在第一条写语句前隐式 BEGIN DEFERRED，
    # 读状态时还没有锁；这里显式 BEGIN IMMEDIATE，读、判断、写都在同一个写事务里。
    if connection.in_transaction:
        raise RuntimeError(
            "writeback service functions need a connection without an open transaction"
        )
    connection.execute("BEGIN IMMEDIATE")
    try:
        yield
        connection.commit()
    except BaseException:
        connection.rollback()
        raise


@contextmanager
def _read_snapshot(connection: sqlite3.Connection) -> Iterator[None]:
    if connection.in_transaction:
        yield
        return
    connection.execute("BEGIN")
    try:
        yield
    finally:
        connection.rollback()


def _resolve_now(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError(f"timezone-aware datetime required, got naive {now!r}")
    return now


# ---------------------------------------------------------------- 决定的细节


@dataclass(frozen=True)
class _ItemOutcome:
    status: ItemStatus
    detail: str | None = None


@dataclass(frozen=True)
class _ItemFailure:
    detail: str


def _check_pending_proposal(connection: sqlite3.Connection, proposal: RelationProposal) -> None:
    # 待审的提案只该有 pending / recorded 的条目，以及生成时就编译失败的条目（W5a 卡“审查后的补充”1：
    # 状态 failed、没有操作、没有决定时间，只展示、不参与决定），并且没有步骤；对不上就不动它。
    decided_at = load_item_decided_at(connection, proposal.proposal_id)
    odd = [
        f"{item.item_id}={item.status.value}"
        for item in proposal.items
        if item.status not in (ItemStatus.PENDING, ItemStatus.RECORDED)
        and not _failed_at_generation(item, decided_at.get(item.item_id))
    ]
    if odd:
        raise WritebackConflict(
            f"proposal {proposal.proposal_id} is pending but has decided items: {odd}"
        )
    if load_steps(connection, proposal.proposal_id):
        raise WritebackConflict(f"proposal {proposal.proposal_id} is pending but already has steps")


def _failed_at_generation(item: ProposalItem, decided_at: datetime | None) -> bool:
    return item.status == ItemStatus.FAILED and not item.ops and decided_at is None


def _validate_decision_request(
    proposal: RelationProposal,
    request: ProposalDecisionRequest,
) -> dict[str, ItemDecision]:
    items_by_id = {item.item_id: item for item in proposal.items}
    decisions: dict[str, ItemDecision] = {}
    for decision in request.decisions:
        item = items_by_id.get(decision.item_id)
        if item is None:
            raise WritebackValidationError(
                "unknown_item",
                f"item {decision.item_id!r} does not belong to proposal {proposal.proposal_id}",
            )
        if decision.item_id in decisions:
            raise WritebackValidationError(
                "duplicate_item", f"item {decision.item_id!r} is decided more than once"
            )
        if item.status != ItemStatus.PENDING:
            raise WritebackValidationError(
                "item_not_pending",
                f"item {decision.item_id!r} is {item.status.value}, only pending items can be decided",
            )
        if decision.draft_edited is not None:
            if decision.decision != Decision.APPROVE:
                raise WritebackValidationError(
                    "draft_on_non_approve",
                    f"item {decision.item_id!r}: only approve may carry draft_edited",
                )
            if not any(DRAFT_PLACEHOLDER in op.text for op in item.ops):
                raise WritebackValidationError(
                    "draft_not_used",
                    f"item {decision.item_id!r} has no {DRAFT_PLACEHOLDER} in its ops; "
                    "an edited draft would not be written",
                )
            validate_draft(item.relation, decision.draft_edited)
        decisions[decision.item_id] = decision
    missing = [
        item.item_id
        for item in proposal.items
        if item.status == ItemStatus.PENDING and item.item_id not in decisions
    ]
    if missing:
        raise WritebackValidationError(
            "missing_decision", f"every pending item must be decided; missing: {missing}"
        )
    return decisions


def _plan_decision(
    proposal: RelationProposal,
    decisions: Mapping[str, ItemDecision],
    *,
    recorded_fingerprints: Mapping[str, str],
    note_unchanged: Callable[[str], bool],
) -> tuple[dict[str, _ItemOutcome], list[WritebackStep]]:
    """算出每个被决定的条目的新状态，以及要建的步骤（只含批准且通过检查的条目的操作）。"""
    outcomes: dict[str, _ItemOutcome] = {}
    approved: list[ProposalItem] = []
    for item in proposal.items:
        decision = decisions.get(item.item_id)
        if decision is None:
            continue
        if decision.decision == Decision.REJECT:
            outcomes[item.item_id] = _ItemOutcome(ItemStatus.REJECTED)
        elif decision.decision == Decision.SKIP:
            outcomes[item.item_id] = _ItemOutcome(ItemStatus.SKIPPED)
        else:
            approved.append(item)

    # 第 5 条：提前拦过期。
    if not note_unchanged(proposal.new_note_path):
        for item in approved:
            outcomes[item.item_id] = _ItemOutcome(ItemStatus.STALE, DETAIL_NEW_NOTE_CHANGED)
        return outcomes, []
    alive: list[ProposalItem] = []
    for item in approved:
        if note_unchanged(item.old_section.note_path):
            alive.append(item)
        else:
            outcomes[item.item_id] = _ItemOutcome(ItemStatus.STALE, DETAIL_OLD_NOTE_CHANGED)

    # 第 6 条（含补充 1）：渲染、校验定稿、操作只落在条目自己的两篇笔记上、编号可推导、一篇笔记最多一个操作。
    candidates: list[tuple[ProposalItem, list[WritebackOp]]] = []
    for item in alive:
        decision = decisions[item.item_id]
        render_item = item
        if decision.draft_edited is not None:
            render_item = item.model_copy(update={"draft_edited": decision.draft_edited})
        result = _final_ops_for_item(proposal, render_item, recorded_fingerprints)
        if isinstance(result, _ItemFailure):
            outcomes[item.item_id] = _ItemOutcome(ItemStatus.FAILED, result.detail)
        else:
            candidates.append((item, result))

    # 第 7 条：同一篇笔记上的重叠，按条目序号先来先得。
    accepted_by_note: dict[str, list[WritebackOp]] = {}
    accepted_op_ids: set[str] = set()
    placed: list[tuple[ProposalItem, list[WritebackOp]]] = []
    for item, ops in candidates:
        if any(op.op_id in accepted_op_ids for op in ops):
            outcomes[item.item_id] = _ItemOutcome(ItemStatus.FAILED, DETAIL_DUPLICATE_OP_ID)
            continue
        if any(
            _ops_overlap(op, other)
            for op in ops
            for other in accepted_by_note.get(op.note_path, ())
        ):
            outcomes[item.item_id] = _ItemOutcome(ItemStatus.FAILED, DETAIL_OVERLAP)
            continue
        for op in ops:
            accepted_by_note.setdefault(op.note_path, []).append(op)
            accepted_op_ids.add(op.op_id)
        outcomes[item.item_id] = _ItemOutcome(ItemStatus.APPROVED)
        placed.append((item, ops))

    return outcomes, _build_steps(proposal, placed, recorded_fingerprints)


def _final_ops_for_item(
    proposal: RelationProposal,
    item: ProposalItem,
    recorded_fingerprints: Mapping[str, str],
) -> list[WritebackOp] | _ItemFailure:
    if not item.ops:
        return _ItemFailure(DETAIL_NO_OPS)
    try:
        ops = render_ops(item)
        for op in ops:
            validate_final_op(op)
    except WritebackValidationError as exc:
        return _ItemFailure(f"{DETAIL_INVALID_OP}:{exc.rule}")
    # 补充 1：操作只能落在条目自己的两篇笔记上，且这篇笔记在提案记下的指纹里。
    # 另外（补定，多拒）：条目的新章节必须在提案的新笔记里——提案按新笔记打包，
    # 新章节落在别的笔记上时那篇笔记没有经过第 5 条的提前核对。
    if item.new_section.note_path != proposal.new_note_path:
        return _ItemFailure(DETAIL_BAD_NOTE_PATH)
    own_notes = {item.new_section.note_path, item.old_section.note_path}
    for op in ops:
        if op.note_path not in own_notes or op.note_path not in recorded_fingerprints:
            return _ItemFailure(DETAIL_BAD_NOTE_PATH)
    for op in ops:
        if op.op_id != derive_op_id(proposal.proposal_id, item.item_id, op.note_path):
            return _ItemFailure(DETAIL_OP_ID_MISMATCH)
    note_paths = [op.note_path for op in ops]
    if len(set(note_paths)) != len(note_paths):
        return _ItemFailure(DETAIL_MULTIPLE_OPS_ON_NOTE)
    return [op.model_copy(update={"status": OpStatus.PLANNED}) for op in ops]


def _ops_overlap(first: WritebackOp, second: WritebackOp) -> bool:
    """W2 卡 14.3 第 5 条（和插件执行器的 `checkOverlap` 一致）：一个 `replace_lines` 的范围里
    有别的操作的定位行，或者两个替换范围相交。两个 `insert_after` 不算重叠。"""

    def span(op: WritebackOp) -> tuple[int, int]:
        if op.primitive == OpPrimitive.REPLACE_LINES and op.end_line is not None:
            return op.line, op.end_line
        return op.line, op.line

    def is_range(op: WritebackOp) -> bool:
        return op.primitive == OpPrimitive.REPLACE_LINES

    if not (is_range(first) or is_range(second)):
        return False
    first_start, first_end = span(first)
    second_start, second_end = span(second)
    return first_start <= second_end and second_start <= first_end


def _build_steps(
    proposal: RelationProposal,
    placed: Iterable[tuple[ProposalItem, list[WritebackOp]]],
    recorded_fingerprints: Mapping[str, str],
) -> list[WritebackStep]:
    """第 8 条：每篇还有操作的笔记一步；旧笔记按路径在前、新笔记最后；操作按（条目序号、条目内顺序）。"""
    entries_by_note: dict[str, list[tuple[int, int, WritebackOp]]] = {}
    for item, ops in placed:
        for index, op in enumerate(ops):
            entries_by_note.setdefault(op.note_path, []).append((item.ordinal, index, op))
    ordered_paths = sorted(path for path in entries_by_note if path != proposal.new_note_path)
    if proposal.new_note_path in entries_by_note:
        ordered_paths.append(proposal.new_note_path)

    steps: list[WritebackStep] = []
    for seq, note_path in enumerate(ordered_paths):
        entries = sorted(entries_by_note[note_path], key=lambda entry: (entry[0], entry[1]))
        step = WritebackStep(
            step_id=step_id_for(proposal.proposal_id, note_path),
            proposal_id=proposal.proposal_id,
            seq=seq,
            note_path=note_path,
            base_fingerprint=recorded_fingerprints[note_path],
            ops=[entry[2] for entry in entries],
        )
        # 插件执行器会整步拒绝的三条，在这里先保证（W5a 卡“W3 交付的东西”最后一条）。
        op_ids = [op.op_id for op in step.ops]
        if not op_ids or len(set(op_ids)) != len(op_ids):
            raise RuntimeError(f"step {step.step_id} has no ops or duplicated op ids")
        if not FINGERPRINT_RE.fullmatch(step.base_fingerprint):
            raise RuntimeError(f"step {step.step_id} has a malformed base fingerprint")
        steps.append(step)
    return steps


def step_id_for(proposal_id: str, note_path: str) -> str:
    """`"step_" + sha256("{proposal_id}:{note_path}")` 的前 12 位十六进制。"""
    digest = hashlib.sha256(f"{proposal_id}:{note_path}".encode("utf-8")).hexdigest()
    return f"{STEP_ID_PREFIX}{digest[:STEP_ID_HEX_LENGTH]}"


def _note_checker(
    vault_dir: Path,
    recorded_fingerprints: Mapping[str, str],
) -> Callable[[str], bool]:
    """“这篇笔记没变”：提案记下了它的指纹、指纹格式对、磁盘上重算的指纹和它相等。
    其余（没记下、文件不存在、不是合法 UTF-8、路径不在库里）都算变了。"""
    cache: dict[str, bool] = {}

    def unchanged(note_path: str) -> bool:
        if note_path not in cache:
            recorded = recorded_fingerprints.get(note_path)
            if recorded is None or not FINGERPRINT_RE.fullmatch(recorded):
                cache[note_path] = False
            else:
                cache[note_path] = _disk_fingerprint(vault_dir, note_path) == recorded
        return cache[note_path]

    return unchanged


def _disk_fingerprint(vault_dir: Path, note_path: str) -> str | None:
    try:
        if normalize_to_vault_relative(note_path, vault_root=vault_dir) != note_path:
            return None
        path = resolve_vault_relative(note_path, vault_root=vault_dir)
    except PathContractError:
        return None
    try:
        if not path.is_file():
            return None
        return fingerprint_file(path)
    except (NoteDecodeError, OSError):
        return None


def _decision_signature(decisions: Iterable[ItemDecision]) -> Counter[tuple[str, str, str | None]]:
    return Counter(
        (decision.item_id, Decision(decision.decision).value, decision.draft_edited)
        for decision in decisions
    )


def _same_decision(request: ProposalDecisionRequest, recorded_payload: Mapping[str, Any]) -> bool:
    try:
        recorded = ProposalDecisionRequest.model_validate(recorded_payload)
    except ValidationError:
        return False
    return _decision_signature(request.decisions) == _decision_signature(recorded.decisions)


def _decision_response(connection: sqlite3.Connection, proposal_id: str) -> ProposalDecisionResponse:
    proposal = _require_proposal(connection, proposal_id)
    return ProposalDecisionResponse(
        proposal_id=proposal_id,
        proposal_status=proposal.status,
        items=_item_views(proposal),
    )


# ---------------------------------------------------------------- 下发、回报的细节


def _dispatch(
    connection: sqlite3.Connection,
    proposal_id: str,
    step_id: str,
    now: datetime,
) -> NextStepResponse:
    mark_step_dispatched(connection, step_id, now=now)
    _refresh_item_statuses(connection, proposal_id)
    step = get_step(connection, step_id)
    assert step is not None
    return NextStepResponse(
        proposal_id=proposal_id,
        proposal_status=ProposalStatus.EXECUTING,
        step=step.to_contract(),
    )


def _validate_ack_request(request: StepAckRequest) -> None:
    for field_name in ("observed_fingerprint", "after_fingerprint"):
        value = getattr(request, field_name)
        if value is not None and not FINGERPRINT_RE.fullmatch(value):
            raise WritebackValidationError(
                "fingerprint_format", f"{field_name} must look like fp1:<64 hex>, got {value!r}"
            )
    outcome = request.outcome
    if outcome == StepOutcome.APPLIED and request.after_fingerprint is None:
        raise WritebackValidationError(
            "applied_needs_after_fingerprint", "an applied ack must carry after_fingerprint"
        )
    if outcome in (StepOutcome.STALE, StepOutcome.FAILED) and request.after_fingerprint is not None:
        raise WritebackValidationError(
            "after_fingerprint_without_write",
            f"a {outcome.value} ack wrote nothing and must not carry after_fingerprint",
        )
    if outcome == StepOutcome.FAILED and request.error_code is None:
        raise WritebackValidationError("failed_needs_error_code", "a failed ack must carry error_code")
    if outcome != StepOutcome.FAILED and request.error_code is not None:
        raise WritebackValidationError(
            "error_code_without_failure", f"a {outcome.value} ack must not carry error_code"
        )


def _ack_response(connection: sqlite3.Connection, step_id: str) -> StepAckResponse:
    step = get_step(connection, step_id)
    assert step is not None
    proposal = _require_proposal(connection, step.proposal_id)
    return StepAckResponse(
        step_id=step_id,
        step_status=step.status,
        proposal_status=proposal.status,
        items=_item_views(proposal),
    )


def _latency_ms(dispatched_at: datetime | None, now: datetime) -> int | None:
    if dispatched_at is None:
        return None
    latency = (now - dispatched_at) // timedelta(milliseconds=1)
    return latency if latency >= 0 else None


def _refresh_item_statuses(connection: sqlite3.Connection, proposal_id: str) -> None:
    """补充 2：把这份提案里在 `writeback_op` 里有操作的条目全部按“回报”第 4 条重算；
    没有操作的条目不动。只在状态或说明变了时写。"""
    entries_by_item: dict[str, list[tuple[StoredStep, WritebackOp]]] = {}
    for step in load_steps(connection, proposal_id):
        for op in step.ops:
            entries_by_item.setdefault(op.item_id, []).append((step, op))
    proposal = _require_proposal(connection, proposal_id)
    for item in proposal.items:
        entries = entries_by_item.get(item.item_id)
        if not entries:
            continue
        status, detail = _item_status_from_ops(entries)
        if status != item.status or detail != item.status_detail:
            update_item(connection, item.item_id, status=status, status_detail=detail)


def _item_status_from_ops(
    entries: list[tuple[StoredStep, WritebackOp]],
) -> tuple[ItemStatus, str | None]:
    statuses = [op.status for _, op in entries]
    if OpStatus.PLANNED in statuses:
        return ItemStatus.APPROVED, None
    if all(status == OpStatus.APPLIED for status in statuses):
        return ItemStatus.APPLIED, None
    reason = DETAIL_OP_SKIPPED
    for step, op in entries:  # 按步骤序号；取第一个没写成的操作的原因
        if op.status == OpStatus.STALE:
            reason = DETAIL_STEP_STALE
            break
        if op.status == OpStatus.FAILED:
            reason = f"{DETAIL_STEP_FAILED}:{step.error_code}" if step.error_code else DETAIL_STEP_FAILED
            break
    if OpStatus.APPLIED in statuses:
        return ItemStatus.PARTIAL, f"{DETAIL_PARTIAL}:{reason}"
    if OpStatus.STALE in statuses:
        return ItemStatus.STALE, DETAIL_STEP_STALE
    return ItemStatus.FAILED, reason


def _finish_if_no_steps_left(
    connection: sqlite3.Connection,
    proposal_id: str,
    now: datetime,
) -> ProposalStatus:
    steps = load_steps(connection, proposal_id)
    if any(step.status in (StepStatus.PLANNED, StepStatus.DISPATCHED) for step in steps):
        return ProposalStatus.EXECUTING
    status = _terminal_status(_decided_item_statuses(connection, proposal_id))
    set_proposal_status(connection, proposal_id, status, finished_at=now)
    return status


def _terminal_status(item_statuses: Iterable[ItemStatus]) -> ProposalStatus:
    """终态：批准过的条目没有或全部 applied → done；一个 applied / partial 都没有 → stale；其余 → partial。

    “批准过的条目”= 有决定时间且状态是 applied / partial / stale / failed（W5a 卡“审查后的补充”2）。
    这里只按状态筛；调用方只传有决定时间的条目的状态（`_decided_item_statuses`），
    生成时就编译失败的条目没有决定时间，不算。
    """
    approved_ever = [status for status in item_statuses if status in _APPROVED_EVER_ITEM_STATUSES]
    if all(status == ItemStatus.APPLIED for status in approved_ever):
        return ProposalStatus.DONE
    if not any(status in (ItemStatus.APPLIED, ItemStatus.PARTIAL) for status in approved_ever):
        return ProposalStatus.STALE
    return ProposalStatus.PARTIAL


# ---------------------------------------------------------------- 小工具


def _require_proposal(connection: sqlite3.Connection, proposal_id: str) -> RelationProposal:
    proposal = load_relation_proposal(connection, proposal_id)
    if proposal is None:
        raise WritebackNotFound(f"relation proposal not found: {proposal_id}")
    return proposal


def _decided_item_statuses(connection: sqlite3.Connection, proposal_id: str) -> list[ItemStatus]:
    """有决定时间的条目的状态（用户决定过的条目）。"""
    decided_at = load_item_decided_at(connection, proposal_id)
    return [
        item.status
        for item in _require_proposal(connection, proposal_id).items
        if decided_at.get(item.item_id) is not None
    ]


def _item_views(proposal: RelationProposal) -> list[ItemStatusView]:
    return [
        ItemStatusView(item_id=item.item_id, status=item.status, status_detail=item.status_detail)
        for item in proposal.items
    ]


def _thread_id(connection: sqlite3.Connection, proposal_id: str) -> str:
    thread_id = get_relation_proposal_thread_id(connection, proposal_id)
    if not thread_id:
        raise WritebackNotFound(f"relation proposal not found: {proposal_id}")
    return thread_id
