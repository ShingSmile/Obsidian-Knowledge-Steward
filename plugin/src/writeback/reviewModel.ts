import type {
  Decision,
  ItemDecision,
  ItemStatus,
  ItemStatusView,
  NoteRole,
  OpKind,
  OpPrimitive,
  ProposalDecisionRequest,
  ProposalItem,
  Relation,
  RelationProposal,
  SectionSnapshot,
  WritebackOp
} from "./relationContracts.ts";

// 一份关系提案的审批会话（W7 卡“任务方案”第 1 节）。纯逻辑，不依赖 Obsidian：
// 面板（views/RelationProposalView.ts）只负责画和转发事件，计时、预览、拼请求、状态说明都在这里。
// 会话是可变对象：setDecision / setDraft / activate / pause / resume 原地改它。
// 稿子的规则（不含标记、不含占位符、不含 <script、长度）不在这里查：后端提交时会查，
// 不合规返回 400，面板显示后端的原话（规则 4；两边各写一份校验迟早会不一样）。
// 界面文字用英文，和旧面板一致。

/** 和后端 backend/app/writeback/ops.py 的 DRAFT_PLACEHOLDER 一致。 */
export const DRAFT_PLACEHOLDER = "{{draft}}";
/** 规则 7：审批人固定。 */
export const REVIEWER = "human";
/**
 * 互链的稿子是“链接后面的那一小段”（W7 卡 1.3、1.5，2026-12-02 改）：模板是
 * `> [!info] 相关：[[对方]]{{draft}} 标记`，稿子是空串（没填说明）或这个前缀加说明。两个 U+2014。
 */
export const LINK_NOTE_PREFIX = " —— ";

/** 稿子用什么输入框：合并稿多行，互链的说明一行（可以留空）；取代没有稿子。 */
export type DraftInput = "multi_line" | "single_line";

export interface ReviewItem {
  readonly item: ProposalItem;
  decision: Decision | null;
  /**
   * 当前的稿子（就是替换 `{{draft}}` 的那段）；没有可改的稿子（取代）时为 null。
   * 合并：合并稿全文。互链：空串或 `LINK_NOTE_PREFIX + 说明`。
   */
  draft: string | null;
  readonly draftInput: DraftInput | null;
  /** 累计的审批毫秒数，不含正在计的那一段。 */
  elapsedMs: number;
}

export interface CompileFailureReason {
  detail: string;
  count: number;
}

export interface CompileFailureSummary {
  count: number;
  /** 按第一次出现的顺序。 */
  reasons: CompileFailureReason[];
}

export interface ReviewSession {
  readonly proposal: RelationProposal;
  /** 待审条目，按后端给的序号。 */
  readonly items: readonly ReviewItem[];
  /** 编译失败的条目（只给汇总，不逐条展示）。 */
  readonly compileFailures: CompileFailureSummary;
  /** 正在看的条目；同一时刻最多一个。 */
  activeItemId: string | null;
  /** 正在看的条目这一段从什么时候开始计；null = 没在计。 */
  runningSince: number | null;
  /** 面板失焦或被遮住。 */
  paused: boolean;
}

// ---------------------------------------------------------------- 规则 1：建会话

/**
 * 待审条目（status = pending）按后端给的序号排，不另排序；编译失败的（status = failed）只进汇总；
 * recorded（不动）不出现。只有 pending 的提案能审批。
 */
export function createReviewSession(proposal: RelationProposal): ReviewSession {
  if (proposal.status !== "pending") {
    throw new Error(`proposal ${proposal.proposal_id} is ${proposal.status}; only pending proposals can be reviewed`);
  }
  const pending = proposal.items
    .filter((item) => item.status === "pending")
    .sort((first, second) => first.ordinal - second.ordinal);
  const items: ReviewItem[] = pending.map((item) => {
    const draftInput = draftInputFor(item.relation);
    return {
      item,
      decision: null,
      draft: draftInput === null ? null : item.draft ?? null,
      draftInput,
      elapsedMs: 0
    };
  });

  const reasons: CompileFailureReason[] = [];
  let count = 0;
  for (const item of proposal.items) {
    if (item.status !== "failed") {
      continue;
    }
    count += 1;
    const detail = item.status_detail ?? "";
    const existing = reasons.find((reason) => reason.detail === detail);
    if (existing) {
      existing.count += 1;
    } else {
      reasons.push({ detail, count: 1 });
    }
  }

  return {
    proposal,
    items,
    compileFailures: { count, reasons },
    activeItemId: null,
    runningSince: null,
    paused: false
  };
}

/** 编译失败的一行汇总；没有就是 null。 */
export function formatCompileFailures(summary: CompileFailureSummary): string | null {
  if (summary.count === 0) {
    return null;
  }
  const parts = summary.reasons.map((reason) => {
    const text = reason.detail === "" ? "no reason given" : detailFragment(reason.detail) ?? reason.detail;
    return `${text} ×${reason.count}`;
  });
  const noun = summary.count === 1 ? "item" : "items";
  return `${summary.count} ${noun} could not be turned into a change and cannot be approved: ${parts.join("; ")}.`;
}

// ---------------------------------------------------------------- 规则 2、3：决定和稿子

/**
 * 批准 / 拒绝 / 跳过，可以改，可以清空（null）。
 * 计时（规则 6）：给正在看的条目点了决定（不是清空）→ 这个条目停表、不再是“正在看的”；
 * 之后再点开它（activate）接着累计。清空决定不停表（条目又变回没决定，用户还在看它）。
 */
export function setDecision(
  session: ReviewSession,
  itemId: string,
  decision: Decision | null,
  now: number
): void {
  const entry = requireItem(session, itemId);
  entry.decision = decision;
  if (decision !== null && session.activeItemId === itemId) {
    stopClock(session, now);
    session.activeItemId = null;
  }
}

/**
 * 改稿，`text` 是输入框里的内容。只有合并和互链有稿子；取代调用它报错。
 * 合并：稿子就是 `text`。互链：`text` 是说明本身，换行（\r\n、\r、\n）各换成一个空格、去掉首尾空白；
 * 空的 → 稿子是空串（只写链接），否则稿子是 `LINK_NOTE_PREFIX + 说明`。
 * 返回存下的稿子。面板不拿它回填输入框（边打字边去掉首尾空白，词和词之间的空格就打不出来了）。
 * 其余规则不在这里查（规则 4）。
 */
export function setDraft(session: ReviewSession, itemId: string, text: string): string {
  const entry = requireItem(session, itemId);
  if (entry.draftInput === null) {
    throw new Error(`item ${itemId} (${entry.item.relation}) has no draft to edit`);
  }
  let draft = text;
  if (entry.draftInput === "single_line") {
    const note = text.replace(/\r\n|\r|\n/g, " ").trim();
    draft = note === "" ? "" : LINK_NOTE_PREFIX + note;
  }
  entry.draft = draft;
  return draft;
}

/** 输入框里该显示什么：合并是稿子全文；互链是说明本身（去掉稿子开头的 `LINK_NOTE_PREFIX`）。 */
export function draftInputText(entry: ReviewItem): string {
  const draft = entry.draft ?? "";
  if (entry.draftInput === "single_line" && draft.startsWith(LINK_NOTE_PREFIX)) {
    return draft.slice(LINK_NOTE_PREFIX.length);
  }
  return draft;
}

/** 这个条目的稿子和系统给的初稿不一样。 */
export function isDraftEdited(entry: ReviewItem): boolean {
  return entry.draftInput !== null && entry.draft !== null && entry.draft !== (entry.item.draft ?? null);
}

// ---------------------------------------------------------------- 规则 5：预览

export interface OpPreview {
  op_id: string;
  kind: OpKind;
  primitive: OpPrimitive;
  /** 写在哪（按定位行的原文说，不说逻辑行号：逻辑行号不算空行和标记行，和用户看到的行号对不上）。 */
  placement: string;
  /** 批准后写进去的文字（占位符已换成当前稿子）。 */
  text: string;
}

export interface NotePreview {
  note_path: string;
  /** 新笔记还是旧笔记；操作落在条目两节之外的笔记上时为 null（后端会拒绝这种条目）。 */
  role: NoteRole | null;
  ops: OpPreview[];
}

/**
 * 把模板里的 `{{draft}}` 换成 `draft`，按笔记分组（按第一次出现的顺序），给出“批准后每篇笔记会多出什么”。
 * 替换方式和后端 render_ops 的 `str.replace` 一样：逐字替换所有出现处（不解释 `$&` 一类替换符）。
 * `draft` 为 null 时模板原样给出（后端那边这个条目会因为没有稿子而失败）。
 */
export function previewOps(item: ProposalItem, draft: string | null): NotePreview[] {
  const groups: NotePreview[] = [];
  for (const op of item.ops) {
    let group = groups.find((candidate) => candidate.note_path === op.note_path);
    if (!group) {
      group = { note_path: op.note_path, role: roleOf(item, op.note_path), ops: [] };
      groups.push(group);
    }
    group.ops.push({
      op_id: op.op_id,
      kind: op.kind,
      primitive: op.primitive,
      placement: describePlacement(op),
      text: renderTemplate(op.text, draft)
    });
  }
  return groups;
}

export function renderTemplate(template: string, draft: string | null): string {
  if (draft === null) {
    return template;
  }
  return template.split(DRAFT_PLACEHOLDER).join(draft);
}

function describePlacement(op: WritebackOp): string {
  if (op.primitive === "replace_lines") {
    const range = (op.end_line ?? op.line) === op.line
      ? `the line “${op.line_text}”`
      : `the lines from “${op.line_text}” to “${op.end_text ?? ""}”`;
    return `Replaces ${range}; system marker lines already in that range are kept.`;
  }
  if (op.line === 0) {
    return "Inserted at the top of the note.";
  }
  return `Inserted after the line “${op.line_text}”.`;
}

function roleOf(item: ProposalItem, notePath: string): NoteRole | null {
  if (notePath === item.new_section.note_path) {
    return "new";
  }
  if (notePath === item.old_section.note_path) {
    return "old";
  }
  return null;
}

// ---------------------------------------------------------------- 规则 6：计时

/**
 * 开始给这个条目计时（点开或聚焦了它的卡片）。已经在计它 → 不动；在计别的条目 → 那个先停表。
 * 用户点了卡片说明面板正被看着，所以同时清掉 paused。
 */
export function activate(session: ReviewSession, itemId: string, now: number): void {
  requireItem(session, itemId);
  if (session.activeItemId === itemId && session.runningSince !== null) {
    return;
  }
  stopClock(session, now);
  session.activeItemId = itemId;
  session.paused = false;
  session.runningSince = now;
}

/** 面板失焦或被遮住：停表；正在看的条目不变，resume 时接着计它。 */
export function pause(session: ReviewSession, now: number): void {
  stopClock(session, now);
  session.paused = true;
}

/** 面板回来了：有正在看的条目就接着计它。 */
export function resume(session: ReviewSession, now: number): void {
  session.paused = false;
  if (session.activeItemId !== null && session.runningSince === null) {
    session.runningSince = now;
  }
}

function stopClock(session: ReviewSession, now: number): void {
  if (session.activeItemId !== null && session.runningSince !== null) {
    const entry = requireItem(session, session.activeItemId);
    entry.elapsedMs += Math.max(0, now - session.runningSince);
  }
  session.runningSince = null;
}

// ---------------------------------------------------------------- 规则 7：拼请求

export type DecisionRequestResult =
  | { ok: true; request: ProposalDecisionRequest }
  | { ok: false; missing: string[] };

/**
 * 所有待审条目都有决定才给出请求，否则返回还缺哪几条（item_id，按会话里的顺序）。
 * `decision_ms` 取累计的毫秒数（四舍五入）；正在计的那一段不算，所以提交前先调 pause。
 * `draft_edited` 只在“批准且稿子和初稿不一样”时带；拒绝和跳过不带。`reviewer` 固定 "human"。
 */
export function buildDecisionRequest(session: ReviewSession): DecisionRequestResult {
  const missing: string[] = [];
  const decisions: ItemDecision[] = [];
  for (const entry of session.items) {
    const decision = entry.decision;
    if (decision === null) {
      missing.push(entry.item.item_id);
      continue;
    }
    const result: ItemDecision = { item_id: entry.item.item_id, decision };
    if (decision === "approve" && isDraftEdited(entry)) {
      result.draft_edited = entry.draft;
    }
    result.decision_ms = Math.round(entry.elapsedMs);
    decisions.push(result);
  }
  if (missing.length > 0) {
    return { ok: false, missing };
  }
  return { ok: true, request: { reviewer: REVIEWER, decisions } };
}

// ---------------------------------------------------------------- 规则 8：状态说明

const STATUS_TEXT: Record<ItemStatus, string> = {
  pending: "Waiting for a decision.",
  approved: "Approved; waiting to be written.",
  rejected: "Rejected; the same suggestion will not be proposed again.",
  skipped: "Skipped; it can come up again the next time this note is analyzed.",
  applied: "Written to the notes.",
  partial: "Only partly written.",
  stale: "Not written: a note changed after the analysis. Re-analyze if it is still needed.",
  failed: "Not written: the change could not be applied.",
  recorded: "Judged unrelated; nothing to change."
};

const STATUS_LABEL: Record<ItemStatus, string> = {
  pending: "Pending",
  approved: "Approved",
  rejected: "Rejected",
  skipped: "Skipped",
  applied: "Written",
  partial: "Partly written",
  stale: "Not written",
  failed: "Not written",
  recorded: "Unchanged"
};

/** 状态说明（后端 service.py / compile.py 的 status_detail）。 */
const DETAIL_TEXT: Record<string, string> = {
  // 提交决定时
  new_note_changed: "the new note was edited during review",
  old_note_changed: "the old note was edited during review",
  overlap: "it touches the same lines as an earlier approved item",
  bad_note_path: "it points at a note outside this item",
  op_id_mismatch: "the proposal data is inconsistent (op_id_mismatch)",
  multiple_ops_on_note: "the proposal data is inconsistent (multiple_ops_on_note)",
  duplicate_op_id: "the proposal data is inconsistent (duplicate_op_id)",
  no_ops: "it has no change to apply",
  // 执行后
  step_stale: "the note changed before it could be written",
  step_failed: "writing to the note failed",
  op_skipped: "its other half (in the other note) was not written, so this half was skipped",
  // 生成时（编译失败）
  new_note_mismatch: "the new section is not in this note",
  same_note: "both sections are in the same note",
  note_missing: "a note involved could not be read",
  "locate_failed:new": "the new section could not be found in its note",
  "locate_failed:old": "the old section could not be found in its note",
  unlinkable_path: "a note path contains characters that break links (# | ^ [ ])",
  empty_old_section: "the old section has a heading but no body to merge into",
  no_safe_position: "there is no safe place to write (front matter or code block)"
};

/** 执行器的错误码（StepErrorCode）。 */
const STEP_ERROR_TEXT: Record<string, string> = {
  anchor_mismatch: "the target line no longer matches",
  overlap: "it overlaps another change",
  unsafe_position: "the position is inside front matter or a code block",
  invalid_step: "the step was rejected as invalid",
  note_not_found: "the note was not found",
  internal: "internal error",
  exception: "unexpected error"
};

/** 这几种是“笔记被改过”，重新分析能解决。 */
const REANALYZE_DETAILS = new Set(["new_note_changed", "old_note_changed", "step_stale"]);
const REANALYZE_HINT = " Re-analyze if it is still needed.";

/** status_detail 的英文短语；没见过的返回 null。 */
export function detailFragment(detail: string): string | null {
  const known = DETAIL_TEXT[detail];
  if (known !== undefined) {
    return known;
  }
  const colon = detail.indexOf(":");
  if (colon < 0) {
    return null;
  }
  const head = detail.slice(0, colon);
  const tail = detail.slice(colon + 1);
  if (head === "step_failed") {
    const code = STEP_ERROR_TEXT[tail];
    return code === undefined ? `writing to the note failed (${tail})` : `writing to the note failed: ${code}`;
  }
  if (head === "invalid_op") {
    return `the change did not pass the backend checks (${tail})`;
  }
  return null;
}

/**
 * 把后端的条目状态翻成一句话（比如 “Not written: the old note was edited during review. Re-analyze if it
 * is still needed.”）。没见过的 status_detail 原样显示。
 */
export function describeItem(status: ItemStatus, statusDetail?: string | null): string {
  const label = STATUS_LABEL[status] ?? status;
  if (statusDetail === null || statusDetail === undefined || statusDetail === "") {
    return STATUS_TEXT[status] ?? status;
  }
  if (status === "partial" && statusDetail.startsWith("partial:")) {
    const reason = statusDetail.slice("partial:".length);
    const fragment = detailFragment(reason);
    if (fragment === null) {
      return `${label}: ${statusDetail}`;
    }
    const hint = REANALYZE_DETAILS.has(reason) ? REANALYZE_HINT : "";
    return `Only partly written; the rest was not because ${fragment}.${hint}`;
  }
  const fragment = detailFragment(statusDetail);
  if (fragment === null) {
    return `${label}: ${statusDetail}`;
  }
  if (status === "stale" || status === "failed" || status === "partial") {
    const hint = REANALYZE_DETAILS.has(statusDetail) ? REANALYZE_HINT : "";
    const prefix = status === "partial" ? "Only partly written" : "Not written";
    return `${prefix}: ${fragment}.${hint}`;
  }
  return `${STATUS_TEXT[status] ?? label} (${fragment})`;
}

// ---------------------------------------------------------------- 面板用的小工具

export function relationLabel(relation: Relation): string {
  switch (relation) {
    case "merge":
      return "Merge";
    case "supersede":
      return "Supersede";
    case "link":
      return "Link";
    case "none":
      return "No change";
    default:
      return String(relation);
  }
}

export function sectionTitle(section: SectionSnapshot): string {
  return section.heading_path ? `${section.note_path} › ${section.heading_path}` : section.note_path;
}

export function countPendingItems(proposal: RelationProposal): number {
  return proposal.items.filter((item) => item.status === "pending").length;
}

export interface OutcomeLine {
  item_id: string;
  relation: Relation;
  /** “新章节 → 旧章节”。 */
  title: string;
  status: ItemStatus;
  status_detail: string | null;
  text: string;
}

/**
 * 每个进过审批的条目（有操作的条目）现在是什么结果，按序号。`views` 给了就用它的状态
 * （提交决定的返回），否则用提案里的。recorded 和编译失败的条目没有操作，不列。
 */
export function summarizeOutcome(proposal: RelationProposal, views?: readonly ItemStatusView[]): OutcomeLine[] {
  const viewById = new Map((views ?? []).map((view) => [view.item_id, view]));
  return proposal.items
    .filter((item) => item.ops.length > 0)
    .sort((first, second) => first.ordinal - second.ordinal)
    .map((item) => {
      const view = viewById.get(item.item_id);
      const status = view ? view.status : item.status;
      const detail = (view ? view.status_detail : item.status_detail) ?? null;
      return {
        item_id: item.item_id,
        relation: item.relation,
        title: `${sectionTitle(item.new_section)} → ${sectionTitle(item.old_section)}`,
        status,
        status_detail: detail,
        text: describeItem(status, detail)
      };
    });
}

// ---------------------------------------------------------------- 内部

function draftInputFor(relation: Relation): DraftInput | null {
  if (relation === "merge") {
    return "multi_line";
  }
  if (relation === "link") {
    return "single_line";
  }
  return null;
}

function requireItem(session: ReviewSession, itemId: string): ReviewItem {
  const entry = session.items.find((candidate) => candidate.item.item_id === itemId);
  if (!entry) {
    throw new Error(`item ${itemId} is not a pending item of proposal ${session.proposal.proposal_id}`);
  }
  return entry;
}
