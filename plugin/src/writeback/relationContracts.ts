// 关系提案写回的前后端契约（W2 卡 14.2）。只有类型，没有运行时代码。
// 字段名和后端 backend/app/contracts/writeback.py 完全一致（snake_case）；
// 契约里标 `?` 的字段可以是 null，这里写成 `field?: T | null`。
// 旧类型 Proposal / PatchOp / ApprovalDecision / WritebackResult 在 ../contracts.ts，不在这里。

import type { RiskLevel } from "../contracts.ts";

export type { RiskLevel };

export type Relation = "merge" | "supersede" | "link" | "none";
export type ItemStatus =
  | "pending"
  | "approved"
  | "rejected"
  | "skipped"
  | "applied"
  | "partial"
  | "stale"
  | "failed"
  | "recorded";
export type RelationProposalStatus = "pending" | "executing" | "done" | "partial" | "stale";
export type StepStatus = "planned" | "dispatched" | "applied" | "stale" | "failed" | "skipped";
export type OpStatus = "planned" | "applied" | "skipped" | "stale" | "failed";
export type OpKind = "link" | "supersede_marker" | "merged_marker" | "merge_body";
export type OpPrimitive = "insert_after" | "replace_lines";
export type NoteRole = "new" | "old";
export type StepOutcome = "applied" | "already_applied" | "stale" | "failed";
export type Decision = "approve" | "reject" | "skip";
export type StepErrorCode =
  | "anchor_mismatch"
  | "overlap"
  | "unsafe_position"
  | "invalid_step"
  | "note_not_found"
  | "internal"
  | "exception";

export interface SectionSnapshot {
  note_path: string;
  section_id?: string | null;
  heading_path?: string | null;
  start_line: number;
  end_line: number;
  text: string;
}

export interface WritebackOp {
  op_id: string;
  item_id: string;
  note_path: string;
  kind: OpKind;
  primitive: OpPrimitive;
  /** 逻辑行号；insert_after 允许 0（插在文件最前，此时 line_text 是空串）。 */
  line: number;
  line_text: string;
  /** 只有 replace_lines 用，且 line <= end_line。 */
  end_line?: number | null;
  end_text?: string | null;
  text: string;
  status: OpStatus;
}

export interface NoteFingerprint {
  note_path: string;
  role: NoteRole;
  base_fingerprint: string;
}

export interface ItemEvidence {
  side: NoteRole;
  quote: string;
  verified: boolean;
  note?: string | null;
}

export interface ProposalItem {
  item_id: string;
  ordinal: number;
  relation: Relation;
  confidence?: number | null;
  risk_level: RiskLevel;
  status: ItemStatus;
  status_detail?: string | null;
  reason?: string | null;
  new_section: SectionSnapshot;
  old_section: SectionSnapshot;
  evidence: ItemEvidence[];
  ops: WritebackOp[];
  draft?: string | null;
  draft_edited?: string | null;
  dedup_key: string;
  decision_ms?: number | null;
}

export interface RelationProposal {
  proposal_id: string;
  new_note_path: string;
  status: RelationProposalStatus;
  summary: string;
  analysis_run_id?: string | null;
  notes: NoteFingerprint[];
  items: ProposalItem[];
  created_at: string;
  decided_at?: string | null;
  finished_at?: string | null;
}

export interface RelationProposalListResponse {
  proposals: RelationProposal[];
}

export interface ItemDecision {
  item_id: string;
  decision: Decision;
  draft_edited?: string | null;
  decision_ms?: number | null;
}

export interface ProposalDecisionRequest {
  /** 后端默认 "human"。 */
  reviewer?: string;
  decisions: ItemDecision[];
}

export interface ItemStatusView {
  item_id: string;
  status: ItemStatus;
  status_detail?: string | null;
}

export interface ProposalDecisionResponse {
  proposal_id: string;
  proposal_status: RelationProposalStatus;
  items: ItemStatusView[];
}

export interface WritebackStep {
  step_id: string;
  proposal_id: string;
  seq: number;
  note_path: string;
  base_fingerprint: string;
  /** 定稿操作（占位符已替换），只含没被跳过的操作。 */
  ops: WritebackOp[];
}

export interface NextStepResponse {
  proposal_id: string;
  proposal_status: RelationProposalStatus;
  step?: WritebackStep | null;
}

export interface StepAckRequest {
  outcome: StepOutcome;
  /** outcome = failed 时填。 */
  error_code?: StepErrorCode | null;
  error?: string | null;
  observed_fingerprint?: string | null;
  after_fingerprint?: string | null;
}

export interface StepAckResponse {
  step_id: string;
  step_status: StepStatus;
  proposal_status: RelationProposalStatus;
  items: ItemStatusView[];
}

export interface UnconfirmedStepsResponse {
  steps: WritebackStep[];
}

// ---- 分析任务（W6c 卡第 2 节；POST /relation/analyze、GET /relation/analyze/{job_id}）

export interface AnalyzeRequest {
  /** 库内相对路径（正斜杠）。 */
  note_path: string;
  /**
   * E4b1：“重新分析（不用上次的结果）”。为真时这个任务提交之前记下的模型回答都不用，任务的 counts 里记 `fresh: 1`。
   * 平时不带（后端默认假）；这篇笔记已经有排队或执行中的任务时后端照旧返回那个任务。
   */
  fresh?: boolean;
}

export type AnalysisJobStatus = "queued" | "running" | "done" | "failed";

export interface AnalysisUsage {
  chat_calls: number;
  embedding_calls: number;
  input_tokens: number;
  cached_input_tokens: number;
  output_tokens: number;
  /** 有价格的调用的费用之和；任务没结束或账本读不出来时为空。 */
  cost?: number | null;
  cost_currency?: string | null;
  /** 大于 0 表示还有调用没有价格，`cost` 不完整。 */
  unpriced_calls: number;
}

export interface AnalysisJob {
  job_id: string;
  note_path: string;
  status: AnalysisJobStatus;
  /** indexing / recalling / judging / verifying / compiling（verifying 只在有对要查证时出现，E3b2）。 */
  phase?: string | null;
  error_code?: string | null;
  error?: string | null;
  /** 没有可提的内容时为空。 */
  proposal_id?: string | null;
  requested_at: string;
  /** 最后一次开始执行的时间（后端重启后接着做的任务记的是接着做的那一次，E4b1）。 */
  started_at?: string | null;
  finished_at?: string | null;
  /** 计数（名字 → 整数）。E4b1 起还可能有 `resumes`（后端重启后自动接着做过几次）和 `fresh`（1 = 不用上次的结果）。 */
  counts: Record<string, number>;
  usage: AnalysisUsage;
  model?: string | null;
  prompt_version?: string | null;
  code_version?: string | null;
}
