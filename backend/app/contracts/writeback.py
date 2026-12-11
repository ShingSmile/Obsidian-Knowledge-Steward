"""关系提案写回的前后端契约（W2 卡 14.2）。

字段名两端完全一致（snake_case），插件一侧是 `plugin/src/writeback/relationContracts.ts`。
旧的 `Proposal / PatchOp / ApprovalDecision / WritebackResult` 不在这里，也不改。
"""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum

from pydantic import BaseModel, Field

from app.contracts.workflow import RiskLevel


API_VERSION = 2


class Relation(str, Enum):
    MERGE = "merge"
    SUPERSEDE = "supersede"
    LINK = "link"
    NONE = "none"


class ItemStatus(str, Enum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    SKIPPED = "skipped"
    APPLIED = "applied"
    PARTIAL = "partial"
    STALE = "stale"
    FAILED = "failed"
    RECORDED = "recorded"


class ProposalStatus(str, Enum):
    PENDING = "pending"
    EXECUTING = "executing"
    DONE = "done"
    PARTIAL = "partial"
    STALE = "stale"


class StepStatus(str, Enum):
    PLANNED = "planned"
    DISPATCHED = "dispatched"
    APPLIED = "applied"
    STALE = "stale"
    FAILED = "failed"
    SKIPPED = "skipped"


class OpStatus(str, Enum):
    PLANNED = "planned"
    APPLIED = "applied"
    SKIPPED = "skipped"
    STALE = "stale"
    FAILED = "failed"


class OpKind(str, Enum):
    LINK = "link"
    SUPERSEDE_MARKER = "supersede_marker"
    MERGED_MARKER = "merged_marker"
    MERGE_BODY = "merge_body"


class OpPrimitive(str, Enum):
    INSERT_AFTER = "insert_after"
    REPLACE_LINES = "replace_lines"


class NoteRole(str, Enum):
    NEW = "new"
    OLD = "old"


class StepOutcome(str, Enum):
    APPLIED = "applied"
    ALREADY_APPLIED = "already_applied"
    STALE = "stale"
    FAILED = "failed"


class Decision(str, Enum):
    APPROVE = "approve"
    REJECT = "reject"
    SKIP = "skip"


class StepErrorCode(str, Enum):
    """`StepAckRequest.outcome = failed` 时的 `error_code`。"""

    ANCHOR_MISMATCH = "anchor_mismatch"
    OVERLAP = "overlap"
    UNSAFE_POSITION = "unsafe_position"
    INVALID_STEP = "invalid_step"
    NOTE_NOT_FOUND = "note_not_found"
    INTERNAL = "internal"
    EXCEPTION = "exception"


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


class SectionSnapshot(BaseModel):
    note_path: str
    section_id: str | None = None
    heading_path: str | None = None
    start_line: int
    end_line: int
    text: str


class WritebackOp(BaseModel):
    """一个条目在一篇笔记上的一处改动。

    条目里的是模板（`text` 里可以有一个 `{{draft}}`）；步骤里的是定稿。
    `line` 是逻辑行号；`insert_after` 允许 `line = 0`（插在文件最前，`line_text` 为空串）。
    """

    op_id: str
    item_id: str
    note_path: str
    kind: OpKind
    primitive: OpPrimitive
    line: int = Field(ge=0)
    line_text: str
    end_line: int | None = None
    end_text: str | None = None
    text: str
    status: OpStatus = OpStatus.PLANNED


class NoteFingerprint(BaseModel):
    note_path: str
    role: NoteRole
    base_fingerprint: str


class ItemEvidence(BaseModel):
    side: NoteRole
    quote: str
    verified: bool
    note: str | None = None


class ProposalItem(BaseModel):
    item_id: str
    ordinal: int = Field(ge=0)
    relation: Relation
    confidence: float | None = None
    risk_level: RiskLevel
    status: ItemStatus = ItemStatus.PENDING
    status_detail: str | None = None
    reason: str | None = None
    new_section: SectionSnapshot
    old_section: SectionSnapshot
    evidence: list[ItemEvidence] = Field(default_factory=list)
    ops: list[WritebackOp] = Field(default_factory=list)
    draft: str | None = None
    draft_edited: str | None = None
    dedup_key: str
    decision_ms: int | None = Field(default=None, ge=0)


class RelationProposal(BaseModel):
    proposal_id: str
    new_note_path: str
    status: ProposalStatus = ProposalStatus.PENDING
    summary: str
    analysis_run_id: str | None = None
    notes: list[NoteFingerprint] = Field(default_factory=list)
    items: list[ProposalItem] = Field(default_factory=list)
    created_at: datetime = Field(default_factory=_utc_now)
    decided_at: datetime | None = None
    finished_at: datetime | None = None


class RelationProposalListResponse(BaseModel):
    proposals: list[RelationProposal] = Field(default_factory=list)


class ItemDecision(BaseModel):
    item_id: str
    decision: Decision
    draft_edited: str | None = None
    decision_ms: int | None = Field(default=None, ge=0)


class ProposalDecisionRequest(BaseModel):
    reviewer: str = "human"
    decisions: list[ItemDecision] = Field(default_factory=list)


class ItemStatusView(BaseModel):
    item_id: str
    status: ItemStatus
    status_detail: str | None = None


class ProposalDecisionResponse(BaseModel):
    proposal_id: str
    proposal_status: ProposalStatus
    items: list[ItemStatusView] = Field(default_factory=list)


class WritebackStep(BaseModel):
    """一篇笔记一步。发给插件时 `ops` 只含没被跳过的定稿操作。"""

    step_id: str
    proposal_id: str
    seq: int = Field(ge=0)
    note_path: str
    base_fingerprint: str
    ops: list[WritebackOp] = Field(default_factory=list)


class NextStepResponse(BaseModel):
    proposal_id: str
    proposal_status: ProposalStatus
    step: WritebackStep | None = None


class StepAckRequest(BaseModel):
    outcome: StepOutcome
    error_code: StepErrorCode | None = None
    error: str | None = None
    observed_fingerprint: str | None = None
    after_fingerprint: str | None = None


class StepAckResponse(BaseModel):
    step_id: str
    step_status: StepStatus
    proposal_status: ProposalStatus
    items: list[ItemStatusView] = Field(default_factory=list)


class UnconfirmedStepsResponse(BaseModel):
    steps: list[WritebackStep] = Field(default_factory=list)


# ---- 分析任务（W6c 卡第 2 节；`POST /relation/analyze`、`GET /relation/analyze/{job_id}`）


class AnalyzeRequest(BaseModel):
    """`note_path` 是库内相对路径；空串在这里就拒绝（422），其余不合法的路径由分析入口检查，任务记成失败。

    `fresh`（E4b1，可选，默认假）：“重新分析、不用上次的结果”——新建的任务在 `counts` 里记 `fresh: 1`，这个任务提交
    之前写进判断缓存的回复都不算数。这篇笔记已经有排队中或执行中的任务时照旧返回那个任务，不另起一个。"""

    note_path: str = Field(min_length=1)
    fresh: bool = False


class AnalysisJobStatus(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"


class AnalysisUsage(BaseModel):
    """一个任务的用量，从这个任务自己的账本汇总（W6c 规则 7）。

    `cost` 只含有价格的调用；`unpriced_calls > 0` 说明还有调用没有价格、费用不完整。
    任务还没结束时 `cost` 为空。"""

    chat_calls: int = 0
    embedding_calls: int = 0
    input_tokens: int = 0
    cached_input_tokens: int = 0
    output_tokens: int = 0
    cost: float | None = None
    cost_currency: str | None = None
    unpriced_calls: int = 0


class AnalysisJob(BaseModel):
    job_id: str
    note_path: str
    status: AnalysisJobStatus
    phase: str | None = None
    error_code: str | None = None
    error: str | None = None
    proposal_id: str | None = None
    requested_at: datetime
    started_at: datetime | None = None
    finished_at: datetime | None = None
    counts: dict[str, int] = Field(default_factory=dict)
    usage: AnalysisUsage = Field(default_factory=AnalysisUsage)
    model: str | None = None
    prompt_version: str | None = None
    code_version: str | None = None
