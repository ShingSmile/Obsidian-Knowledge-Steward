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
  RelationProposalStatus,
  SectionSnapshot,
  WritebackOp
} from "./relationContracts.ts";

// 一份关系提案的审批会话（W7 卡“任务方案”第 1 节；W10 卡 B.1 改成“要决定的 + 互链清单”）。纯逻辑，不依赖 Obsidian：
// 面板（views/RelationProposalView.ts）只负责画和转发事件，计时、预览、拼请求、状态说明、汇总都在这里。
// 会话是可变对象：setDecision / setLinkSelected / setDraft / activate / activateLinkList / pause / resume 原地改它。
// 待审条目分两类：要决定的（合并、取代，万一有别的关系也归这一类）逐条批准 / 拒绝 / 跳过；互链只有勾没勾，
// 默认没勾。互链清单从没展开过时，没勾的互链记成跳过（没看过的不当成拒绝）；展开过就记成拒绝。
// 稿子的规则（不含标记、不含占位符、不含 <script、长度）不在这里查：后端提交时会查，
// 不合规返回 400，面板显示后端的原话（规则 4；两边各写一份校验迟早会不一样）。
// 界面文字是中文（W10 B.4）。

/** 和后端 backend/app/writeback/ops.py 的 DRAFT_PLACEHOLDER 一致。 */
export const DRAFT_PLACEHOLDER = "{{draft}}";
/** 规则 7：审批人固定。 */
export const REVIEWER = "human";
/**
 * 互链的稿子是“链接后面的那一小段”（W7 卡 1.3、1.5，2026-12-02 改）：模板是
 * `> [!info] 相关：[[对方]]{{draft}} 标记`，稿子是空串（没填说明）或这个前缀加说明。两个 U+2014。
 */
export const LINK_NOTE_PREFIX = " —— ";
/** 章节没有标题（笔记开头、第一个标题之前的那段）时的叫法。 */
export const UNTITLED_SECTION = "开头部分";

/** 稿子用什么输入框：合并稿多行，互链的说明一行（可以留空）；取代没有稿子。 */
export type DraftInput = "multi_line" | "single_line";

/** 要决定的（批准 / 拒绝 / 跳过）还是互链（勾没勾）。 */
export type ReviewKind = "decide" | "link";

export interface ReviewItem {
  readonly item: ProposalItem;
  readonly kind: ReviewKind;
  /** 要决定的条目的决定；互链永远是 null（互链看 selected）。 */
  decision: Decision | null;
  /** 互链勾没勾；要决定的条目永远是 false。 */
  selected: boolean;
  /**
   * 当前的稿子（就是替换 `{{draft}}` 的那段）；没有可改的稿子（取代）时为 null。
   * 合并：合并稿全文。互链：空串或 `LINK_NOTE_PREFIX + 说明`。
   */
  draft: string | null;
  readonly draftInput: DraftInput | null;
  /** 累计的审批毫秒数，不含正在计的那一段。互链各条不单独计时（看会话的 linkListElapsedMs）。 */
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
  /** 全部待审条目，按后端给的序号。 */
  readonly items: readonly ReviewItem[];
  /** 要决定的条目（合并、取代等），按序号。 */
  readonly decideItems: readonly ReviewItem[];
  /** 互链条目，按序号。 */
  readonly linkItems: readonly ReviewItem[];
  /** 编译失败的条目（只给汇总，不能审批）。 */
  readonly compileFailures: CompileFailureSummary;
  /** 正在看的卡片（要决定的条目）；同一时刻最多一个正在看的东西（一张卡片，或者互链清单）。 */
  activeItemId: string | null;
  /** 互链清单正展开着、是正在看的东西。和 activeItemId 不会同时成立。 */
  linkListActive: boolean;
  /** 互链清单在这次会话里展开过没有。 */
  linkListOpened: boolean;
  /** 互链清单累计的毫秒数，不含正在计的那一段。 */
  linkListElapsedMs: number;
  /** 正在看的东西这一段从什么时候开始计；null = 没在计。 */
  runningSince: number | null;
  /** 面板失焦或被遮住。 */
  paused: boolean;
}

// ---------------------------------------------------------------- 规则 1：建会话

/** 合并、取代（和没见过的关系）要逐条决定；互链进清单。 */
export function reviewKindOf(relation: Relation): ReviewKind {
  return relation === "link" ? "link" : "decide";
}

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
      kind: reviewKindOf(item.relation),
      decision: null,
      selected: false,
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
    decideItems: items.filter((entry) => entry.kind === "decide"),
    linkItems: items.filter((entry) => entry.kind === "link"),
    compileFailures: { count, reasons },
    activeItemId: null,
    linkListActive: false,
    linkListOpened: false,
    linkListElapsedMs: 0,
    runningSince: null,
    paused: false
  };
}

/** 编译失败的一行汇总；没有就是 null。 */
export function formatCompileFailures(summary: CompileFailureSummary): string | null {
  if (summary.count === 0) {
    return null;
  }
  const parts = summary.reasons.map((reason) => `${failureReasonText(reason.detail)} ×${reason.count}`);
  return `${summary.count} 对有建议，但没法自动改：${parts.join("；")}。`;
}

/** 编译失败的原因：认得的给中文，没见过的原样，空的说“没有给出原因”。 */
function failureReasonText(detail: string | null | undefined): string {
  if (detail === null || detail === undefined || detail === "") {
    return "没有给出原因";
  }
  return detailFragment(detail) ?? detail;
}

/** 编译失败的条目，每条一行：“关系 ·〈新章节名〉→《旧笔记名》〈旧章节名〉：原因”，按序号。 */
export function compileFailureLines(proposal: RelationProposal): string[] {
  return proposal.items
    .filter((item) => item.status === "failed")
    .sort((first, second) => first.ordinal - second.ordinal)
    .map((item) => `${relationLabel(item.relation)} · ${pairTitle(item)}：${failureReasonText(item.status_detail)}`);
}

// ---------------------------------------------------------------- 规则 2、3：决定、勾选和稿子

/**
 * 要决定的条目：批准 / 拒绝 / 跳过，可以改，可以清空（null）。互链调用它报错（互链用 setLinkSelected）。
 * 计时（规则 6）：给正在看的条目点了决定（不是清空）→ 这个条目停表、不再是“正在看的”；
 * 之后再点开它（activate）接着累计。清空决定不停表（条目又变回没决定，用户还在看它）。
 */
export function setDecision(
  session: ReviewSession,
  itemId: string,
  decision: Decision | null,
  now: number
): void {
  const entry = requireDecideItem(session, itemId);
  entry.decision = decision;
  if (decision !== null && session.activeItemId === itemId) {
    stopClock(session, now);
    session.activeItemId = null;
  }
}

/** 互链：勾上或取消。默认没勾；只有勾上的才写。不影响计时（清单的表由 activateLinkList 管）。 */
export function setLinkSelected(session: ReviewSession, itemId: string, selected: boolean): void {
  const entry = requireItem(session, itemId);
  if (entry.kind !== "link") {
    throw new Error(`item ${itemId} (${entry.item.relation}) is not a link; use setDecision`);
  }
  entry.selected = selected;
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

/** 定位行太长（一整段正文）时只引开头这么多个字。 */
const PLACEMENT_QUOTE_CHARS = 36;

function quoteLine(text: string): string {
  const chars = [...text.trim()];
  const shown = chars.length > PLACEMENT_QUOTE_CHARS ? `${chars.slice(0, PLACEMENT_QUOTE_CHARS).join("")}…` : chars.join("");
  return `“${shown}”`;
}

function describePlacement(op: WritebackOp): string {
  if (op.primitive === "replace_lines") {
    const range = (op.end_line ?? op.line) === op.line
      ? `${quoteLine(op.line_text)}这一行`
      : `从${quoteLine(op.line_text)}到${quoteLine(op.end_text ?? "")}的这些行`;
    return `替换${range}；这段里已有的系统标记行会保留。`;
  }
  if (op.line === 0) {
    return "插在笔记最前面。";
  }
  return `插在${quoteLine(op.line_text)}这一行后面。`;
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
 * 开始给这张卡片（要决定的条目）计时（点开或聚焦了它）。已经在计它 → 不动；在计别的卡片或互链清单 → 那个先停表、
 * 清单收起（同一时刻最多一个正在看的东西）。用户点了卡片说明面板正被看着，所以同时清掉 paused。
 * 互链条目不单独计时，调用它报错（用 activateLinkList）。
 */
export function activate(session: ReviewSession, itemId: string, now: number): void {
  requireDecideItem(session, itemId);
  if (session.activeItemId === itemId && session.runningSince !== null) {
    return;
  }
  stopClock(session, now);
  session.linkListActive = false;
  session.activeItemId = itemId;
  session.paused = false;
  session.runningSince = now;
}

/** 收起这张卡片：停表，不再是正在看的。不是正在看的卡片就不动。 */
export function collapseItem(session: ReviewSession, itemId: string, now: number): void {
  requireDecideItem(session, itemId);
  if (session.activeItemId !== itemId) {
    return;
  }
  stopClock(session, now);
  session.activeItemId = null;
}

/**
 * 展开互链清单，或在展开的清单里点、聚焦：开始给清单计时。已经在计 → 不动；在计某张卡片 → 那张先停表、收起。
 * 记下“清单展开过”。同时清掉 paused。
 */
export function activateLinkList(session: ReviewSession, now: number): void {
  session.linkListOpened = true;
  if (session.linkListActive && session.runningSince !== null) {
    return;
  }
  stopClock(session, now);
  session.activeItemId = null;
  session.linkListActive = true;
  session.paused = false;
  session.runningSince = now;
}

/** 收起互链清单：停表。清单没展开着就不动。 */
export function collapseLinkList(session: ReviewSession, now: number): void {
  if (!session.linkListActive) {
    return;
  }
  stopClock(session, now);
  session.linkListActive = false;
}

/** 面板失焦或被遮住：停表；正在看的东西不变，resume 时接着计它。 */
export function pause(session: ReviewSession, now: number): void {
  stopClock(session, now);
  session.paused = true;
}

/** 面板回来了：有正在看的东西就接着计它。 */
export function resume(session: ReviewSession, now: number): void {
  session.paused = false;
  if ((session.activeItemId !== null || session.linkListActive) && session.runningSince === null) {
    session.runningSince = now;
  }
}

function stopClock(session: ReviewSession, now: number): void {
  if (session.runningSince !== null) {
    const elapsed = Math.max(0, now - session.runningSince);
    if (session.activeItemId !== null) {
      requireItem(session, session.activeItemId).elapsedMs += elapsed;
    } else if (session.linkListActive) {
      session.linkListElapsedMs += elapsed;
    }
  }
  session.runningSince = null;
}

/**
 * 互链清单累计的毫秒数（四舍五入成整数）平均摊到每条互链：每条先给 floor(总数 ÷ 条数)，余数从前往后每条加 1，
 * 加起来正好等于总数。没有互链时是空数组。
 */
export function splitLinkListMs(totalMs: number, count: number): number[] {
  if (count <= 0) {
    return [];
  }
  const total = Math.max(0, Math.round(totalMs));
  const base = Math.floor(total / count);
  const remainder = total - base * count;
  return Array.from({ length: count }, (_, index) => base + (index < remainder ? 1 : 0));
}

// ---------------------------------------------------------------- 规则 7：拼请求

export type DecisionRequestResult =
  | { ok: true; request: ProposalDecisionRequest }
  | { ok: false; missing: string[] };

/**
 * 要决定的条目都有决定才给出请求，否则返回还缺哪几条（item_id，按序号）；互链从不拦提交。
 * 请求里每个待审条目各一条决定，按序号：
 *   - 要决定的：用户点的决定；`decision_ms` 取累计的毫秒数（四舍五入）。
 *   - 互链：勾了 → approve；没勾且清单展开过 → reject；清单从没展开过 → skip（没看过的不当成拒绝）。
 *     `decision_ms` 是清单累计时间的平摊（splitLinkListMs）。
 * 正在计的那一段不算，所以提交前先调 pause。
 * `draft_edited` 只在“批准（勾选）且稿子和初稿不一样”时带；拒绝和跳过不带。`reviewer` 固定 "human"。
 */
export function buildDecisionRequest(session: ReviewSession): DecisionRequestResult {
  const missing = session.decideItems
    .filter((entry) => entry.decision === null)
    .map((entry) => entry.item.item_id);
  if (missing.length > 0) {
    return { ok: false, missing };
  }
  const linkMs = splitLinkListMs(session.linkListElapsedMs, session.linkItems.length);
  const linkMsById = new Map(session.linkItems.map((entry, index) => [entry.item.item_id, linkMs[index]]));
  const decisions: ItemDecision[] = session.items.map((entry) => {
    const decision = entryDecision(session, entry);
    if (decision === null) {
      // 上面查过：要决定的条目都有决定。
      throw new Error(`item ${entry.item.item_id} has no decision`);
    }
    const result: ItemDecision = { item_id: entry.item.item_id, decision };
    if (decision === "approve" && isDraftEdited(entry)) {
      result.draft_edited = entry.draft;
    }
    result.decision_ms = entry.kind === "link"
      ? linkMsById.get(entry.item.item_id) ?? 0
      : Math.round(entry.elapsedMs);
    return result;
  });
  return { ok: true, request: { reviewer: REVIEWER, decisions } };
}

/** 这一条提交时会是什么决定；要决定的条目还没决定时为 null。 */
function entryDecision(session: ReviewSession, entry: ReviewItem): Decision | null {
  if (entry.kind === "decide") {
    return entry.decision;
  }
  if (entry.selected) {
    return "approve";
  }
  return session.linkListOpened ? "reject" : "skip";
}

// ---------------------------------------------------------------- 汇总（面板顶部的说明框和提交区）

export interface ReviewSummary {
  /** 这份提案里一共几对（proposal.items 的条数）。 */
  pairs: number;
  decide: {
    total: number;
    merge: number;
    supersede: number;
    /** 别的关系（按说不会有）。 */
    other: number;
    decided: number;
  };
  links: {
    total: number;
    selected: number;
    listOpened: boolean;
  };
  /** 不用动（status = recorded）。 */
  recorded: number;
  /** 有建议但没法自动改（status = failed）。 */
  failed: number;
  /** 照现在的选择提交，会怎样（还没决定的条目不算）。 */
  afterSubmit: {
    write: number;
    writeMerge: number;
    writeSupersede: number;
    writeLink: number;
    writeOther: number;
    /** 拒绝：两节内容不变就不再提。 */
    noRepeat: number;
    /** 跳过：下次分析还会再提（不含“清单没打开过”的互链，那部分单说）。 */
    again: number;
    /** 清单没打开过、这次不处理的互链条数；打开过就是 0。 */
    linksUntouched: number;
  };
}

export function summarizeSession(session: ReviewSession): ReviewSummary {
  const proposal = session.proposal;
  const decide = { total: session.decideItems.length, merge: 0, supersede: 0, other: 0, decided: 0 };
  const after = {
    write: 0,
    writeMerge: 0,
    writeSupersede: 0,
    writeLink: 0,
    writeOther: 0,
    noRepeat: 0,
    again: 0,
    linksUntouched: 0
  };
  for (const entry of session.decideItems) {
    const relation = entry.item.relation;
    if (relation === "merge") {
      decide.merge += 1;
    } else if (relation === "supersede") {
      decide.supersede += 1;
    } else {
      decide.other += 1;
    }
    if (entry.decision === null) {
      continue;
    }
    decide.decided += 1;
    if (entry.decision === "approve") {
      after.write += 1;
      if (relation === "merge") {
        after.writeMerge += 1;
      } else if (relation === "supersede") {
        after.writeSupersede += 1;
      } else {
        after.writeOther += 1;
      }
    } else if (entry.decision === "reject") {
      after.noRepeat += 1;
    } else {
      after.again += 1;
    }
  }
  const selected = session.linkItems.filter((entry) => entry.selected).length;
  const unselected = session.linkItems.length - selected;
  after.write += selected;
  after.writeLink = selected;
  if (session.linkListOpened) {
    after.noRepeat += unselected;
  } else {
    after.linksUntouched = unselected;
  }
  return {
    pairs: proposal.items.length,
    decide,
    links: { total: session.linkItems.length, selected, listOpened: session.linkListOpened },
    recorded: proposal.items.filter((item) => item.status === "recorded").length,
    failed: proposal.items.filter((item) => item.status === "failed").length,
    afterSubmit: after
  };
}

/**
 * “这次分析的结果”说明框里的几行（数量是 0 的行不给）。总数 = 提案里的条目数 + 按规则没提的互链
 * （`filtered`，来自分析任务的计数；取不到时为 null，总数就是条目数）+ 整篇再挑一遍时没留的互链（`notSelected`，W13），
 * 各行加起来等于总数。
 */
export function analysisResultLines(
  summary: ReviewSummary,
  filtered: LinksFiltered | null = null,
  notSelected: LinksNotSelected | null = null
): { intro: string; lines: string[]; closing: string } {
  const lines: string[] = [];
  if (summary.decide.total > 0) {
    lines.push(`${summary.decide.total} 对建议合并或取代：要你逐条决定`);
  }
  if (summary.links.total > 0) {
    lines.push(`${summary.links.total} 对建议加互链：可选，默认不写`);
  }
  if (summary.recorded > 0) {
    lines.push(`${summary.recorded} 对不用动`);
  }
  if (filtered !== null) {
    lines.push(filtered.text);
  }
  if (notSelected !== null) {
    lines.push(notSelected.text);
  }
  if (summary.failed > 0) {
    lines.push(`${summary.failed} 对有建议，但没法自动改（见最下面）`);
  }
  const total = summary.pairs + (filtered?.count ?? 0) + (notSelected?.count ?? 0);
  return {
    intro: `模型把这篇笔记和库里的旧笔记比较了 ${total} 对内容（一对 = 这篇笔记的一节 + 旧笔记的一节）：`,
    lines,
    closing: "提交之前不会改任何笔记。"
  };
}

/** 分析任务计数里的一个值；键不存在或不是有限的数字按 0。 */
function countValue(counts: Readonly<Record<string, unknown>>, key: string): number {
  const value = counts[key];
  return typeof value === "number" && Number.isFinite(value) ? value : 0;
}

/**
 * 从分析任务的计数（GET /relation/analyze/{analysis_run_id} 的 counts）补充的几行；数字是 0 或没有这个键就不给那一行。
 * `judged` 放在说明框最前面，`notes`（没判成、超过上限）放在列表后面。按规则没提的互链见 linksFilteredByRules。
 */
export function analysisCountLines(counts: Readonly<Record<string, unknown>>): {
  judged: string | null;
  notes: string[];
} {
  const judged = countValue(counts, "sections_judged");
  const failed = countValue(counts, "judge_failed_sections");
  const overLimit = countValue(counts, "sections_over_limit");
  const notes: string[] = [];
  if (failed > 0) {
    notes.push(`有 ${failed} 节这次没判成，再分析一次会重试`);
  }
  if (overLimit > 0) {
    notes.push(`有 ${overLimit} 节超过每篇上限，没有分析`);
  }
  if (countValue(counts, "links_select_failed") > 0) {
    notes.push("这次没能把互链再挑一遍，下面的互链是按规则留下的");
  }
  return {
    judged: judged > 0 ? `这篇笔记有 ${judged} 节参与了比较` : null,
    notes
  };
}

/** 建议过互链、按规则没有提的对数，和说明框列表里的那一行。 */
export interface LinksFiltered {
  count: number;
  text: string;
}

/**
 * 按规则没提的互链（W11 的计数）：“18 对建议过互链，按规则没有提：两篇之间已经有链接的 2 对；
 * 模型把握低于 0.60 的 9 对；日记之间的 1 对；同一篇旧笔记只留一条，去掉 6 对”。
 * 某一项是 0 就不写那一项；四项加起来是 0（或没有这些键）就是 null。
 * 门槛是 links_min_confidence_pct ÷ 100，两位小数；没有这个键时说“门槛”。
 */
export function linksFilteredByRules(counts: Readonly<Record<string, unknown>> | null): LinksFiltered | null {
  if (counts === null) {
    return null;
  }
  const linked = countValue(counts, "links_already_linked");
  const lowConfidence = countValue(counts, "links_low_confidence");
  const diary = countValue(counts, "links_diary");
  const sameOldNote = countValue(counts, "links_same_old_note");
  const total = linked + lowConfidence + diary + sameOldNote;
  if (total <= 0) {
    return null;
  }
  const pct = counts["links_min_confidence_pct"];
  const threshold = typeof pct === "number" && Number.isFinite(pct) ? ` ${(pct / 100).toFixed(2)} ` : "门槛";
  const parts = [
    linked > 0 ? `两篇之间已经有链接的 ${linked} 对` : null,
    lowConfidence > 0 ? `模型把握低于${threshold}的 ${lowConfidence} 对` : null,
    diary > 0 ? `日记之间的 ${diary} 对` : null,
    sameOldNote > 0 ? `同一篇旧笔记只留一条，去掉 ${sameOldNote} 对` : null
  ].filter((part): part is string => part !== null);
  return { count: total, text: `${total} 对建议过互链，按规则没有提：${parts.join("；")}` };
}

/** 提交区的进度：“要决定的 3 条里已决定 2 条；互链勾选了 5 条。” */
export function progressText(summary: ReviewSummary): string {
  const parts: string[] = [];
  if (summary.decide.total > 0) {
    parts.push(`要决定的 ${summary.decide.total} 条里已决定 ${summary.decide.decided} 条`);
  }
  if (summary.links.total > 0) {
    parts.push(`互链勾选了 ${summary.links.selected} 条`);
  }
  return parts.length === 0 ? "没有要处理的条目。" : `${parts.join("；")}。`;
}

/** 提交区的后果：“提交后：写入 7 条（合并 1、取代 1、互链 5）；不再提 22 条；下次再提 1 条。” */
export function afterSubmitText(summary: ReviewSummary): string {
  const after = summary.afterSubmit;
  const parts: string[] = [];
  if (after.write > 0) {
    const breakdown = [
      after.writeMerge > 0 ? `合并 ${after.writeMerge}` : null,
      after.writeSupersede > 0 ? `取代 ${after.writeSupersede}` : null,
      after.writeLink > 0 ? `互链 ${after.writeLink}` : null,
      after.writeOther > 0 ? `其他 ${after.writeOther}` : null
    ].filter((part): part is string => part !== null);
    parts.push(`写入 ${after.write} 条（${breakdown.join("、")}）`);
  } else {
    parts.push("不写入任何内容");
  }
  if (after.noRepeat > 0) {
    parts.push(`不再提 ${after.noRepeat} 条`);
  }
  if (after.again > 0) {
    parts.push(`下次再提 ${after.again} 条`);
  }
  let text = `提交后：${parts.join("；")}。`;
  if (after.linksUntouched > 0) {
    text += `互链清单你没有打开过，这 ${after.linksUntouched} 条这次不处理，下次分析还会再提。`;
  }
  return text;
}

/** 还没决定的条数说明；都决定了是 null。 */
export function missingText(summary: ReviewSummary): string | null {
  const missing = summary.decide.total - summary.decide.decided;
  return missing > 0 ? `还有 ${missing} 条没决定` : null;
}

// ---------------------------------------------------------------- 规则 8：状态说明

const STATUS_TEXT: Record<ItemStatus, string> = {
  pending: "还没决定。",
  approved: "已批准，等着写入。",
  rejected: "已拒绝；两节内容不变就不再提。",
  skipped: "这次没处理；下次分析这篇笔记时还会再提。",
  applied: "已写入。",
  partial: "只写进去一部分。",
  stale: "没有写入：分析之后笔记被改过。需要的话重新分析。",
  failed: "没有写入：这处改动没法写进去。",
  recorded: "判断为不用动，不改任何内容。"
};

const STATUS_LABEL: Record<ItemStatus, string> = {
  pending: "还没决定",
  approved: "已批准",
  rejected: "已拒绝",
  skipped: "这次没处理",
  applied: "已写入",
  partial: "只写进去一部分",
  stale: "没有写入",
  failed: "没有写入",
  recorded: "不用动"
};

/** 状态说明（后端 service.py / compile.py 的 status_detail）。 */
const DETAIL_TEXT: Record<string, string> = {
  // 提交决定时
  new_note_changed: "这篇笔记在审阅期间被改过",
  old_note_changed: "旧笔记在审阅期间被改过",
  overlap: "它要改的行和前面批准的另一条重叠",
  bad_note_path: "它要改的笔记不是这一条里的两篇",
  op_id_mismatch: "提案的数据前后对不上（op_id_mismatch）",
  multiple_ops_on_note: "提案的数据前后对不上（multiple_ops_on_note）",
  duplicate_op_id: "提案的数据前后对不上（duplicate_op_id）",
  no_ops: "它没有要写的改动",
  // 执行后
  step_stale: "写进去之前笔记又被改过",
  step_failed: "写进笔记时出错",
  op_skipped: "它在另一篇笔记里的那一半没写成，所以这一半也没写",
  // 生成时（编译失败）
  new_note_mismatch: "新的那一节不在这篇笔记里",
  same_note: "两节在同一篇笔记里",
  note_missing: "有一篇笔记读不出来",
  "locate_failed:new": "在这篇笔记里找不到这一节的位置",
  "locate_failed:old": "在旧笔记里找不到这一节的位置",
  unlinkable_path: "笔记路径里有会破坏链接的字符（# | ^ [ ]）",
  empty_old_section: "旧的那一节只有标题没有正文，没有可以合并进去的地方",
  no_safe_position: "没有安全的位置可写（在属性区或代码块里）"
};

/** 执行器的错误码（StepErrorCode）。 */
const STEP_ERROR_TEXT: Record<string, string> = {
  anchor_mismatch: "要定位的那一行和分析时不一样了",
  overlap: "和另一处改动重叠",
  unsafe_position: "位置在属性区或代码块里",
  invalid_step: "这一步不合规，被拒绝了",
  note_not_found: "找不到这篇笔记",
  internal: "内部错误",
  exception: "意外错误"
};

/** 这几种是“笔记被改过”，重新分析能解决。 */
const REANALYZE_DETAILS = new Set(["new_note_changed", "old_note_changed", "step_stale"]);
const REANALYZE_HINT = "需要的话重新分析。";

/** status_detail 的中文短语；没见过的返回 null。 */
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
    return code === undefined ? `写进笔记时出错（${tail}）` : `写进笔记时出错：${code}`;
  }
  if (head === "invalid_op") {
    return `改动没有通过后端的检查（${tail}）`;
  }
  return null;
}

/**
 * 把后端的条目状态翻成一句话（比如“没有写入：旧笔记在审阅期间被改过。需要的话重新分析。”）。
 * 没见过的 status_detail 原样显示。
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
      return `${label}：${statusDetail}`;
    }
    const hint = REANALYZE_DETAILS.has(reason) ? REANALYZE_HINT : "";
    return `只写进去一部分；其余没写，因为${fragment}。${hint}`;
  }
  const fragment = detailFragment(statusDetail);
  if (fragment === null) {
    return `${label}：${statusDetail}`;
  }
  if (status === "stale" || status === "failed" || status === "partial") {
    const hint = REANALYZE_DETAILS.has(statusDetail) ? REANALYZE_HINT : "";
    const prefix = status === "partial" ? "只写进去一部分" : "没有写入";
    return `${prefix}：${fragment}。${hint}`;
  }
  const base = STATUS_TEXT[status] ?? label;
  return `${base.replace(/。$/, "")}（${fragment}）。`;
}

// ---------------------------------------------------------------- 面板用的小工具：名字和标题

export function relationLabel(relation: Relation): string {
  switch (relation) {
    case "merge":
      return "合并";
    case "supersede":
      return "取代";
    case "link":
      return "互链";
    case "none":
      return "不用动";
    default:
      return String(relation);
  }
}

/** 笔记名：路径最后一段，去掉 `.md`。 */
export function noteName(notePath: string): string {
  const last = notePath.split("/").pop() ?? notePath;
  return last.replace(/\.md$/i, "");
}

/** 笔记所在的文件夹（不含最后的斜杠）；在库的根目录时是空串。 */
export function noteFolder(notePath: string): string {
  const slash = notePath.lastIndexOf("/");
  return slash < 0 ? "" : notePath.slice(0, slash);
}

/** 后端 heading_path 的分隔符（backend/app/indexing/parser.py）。 */
const HEADING_PATH_SEPARATOR = " > ";

/** 章节名：标题路径的最后一级；没有标题时是“开头部分”。 */
export function sectionName(section: SectionSnapshot): string {
  const headingPath = section.heading_path ?? "";
  const last = headingPath.split(HEADING_PATH_SEPARATOR).pop()?.trim() ?? "";
  return last === "" ? UNTITLED_SECTION : last;
}

/** 完整的标题路径，分隔符统一用“›”；没有标题时是“开头部分”。 */
export function headingTrail(section: SectionSnapshot): string {
  const headingPath = (section.heading_path ?? "").trim();
  if (headingPath === "") {
    return UNTITLED_SECTION;
  }
  return headingPath.split(HEADING_PATH_SEPARATOR).map((part) => part.trim()).join(" › ");
}

/** 正文里的标题行数（ATX 标题 `# …`；围栏代码块里的 `#` 不算）。 */
export function countHeadingLines(text: string): number {
  let count = 0;
  let fence: { char: string; length: number } | null = null;
  for (const line of text.split(/\r\n|\r|\n/)) {
    const marker = /^ {0,3}(`{3,}|~{3,})/.exec(line);
    if (fence !== null) {
      if (marker && marker[1][0] === fence.char && marker[1].length >= fence.length && line.trim() === marker[1]) {
        fence = null;
      }
      continue;
    }
    if (marker) {
      fence = { char: marker[1][0], length: marker[1].length };
      continue;
    }
    if (/^ {0,3}#{1,6}(?:[ \t]|$)/.test(line)) {
      count += 1;
    }
  }
  return count;
}

/** 章节正文里不止一个标题行时：“这一组包含 N 个小标题”；否则 null。 */
export function subheadingNote(section: SectionSnapshot): string | null {
  const count = countHeadingLines(section.text);
  return count > 1 ? `这一组包含 ${count} 个小标题` : null;
}

/** “〈新章节名〉→《旧笔记名》〈旧章节名〉”。 */
export function pairTitle(item: ProposalItem): string {
  return `〈${sectionName(item.new_section)}〉→《${noteName(item.old_section.note_path)}》〈${sectionName(item.old_section)}〉`;
}

/** 卡头的那句话：合并是“把〈新〉合并到《旧笔记》的〈旧〉”，取代是“用〈新〉取代《旧笔记》的〈旧〉”。 */
export function itemHeadline(item: ProposalItem): string {
  const target = `《${noteName(item.old_section.note_path)}》的〈${sectionName(item.old_section)}〉`;
  const source = `〈${sectionName(item.new_section)}〉`;
  if (item.relation === "merge") {
    return `把${source}合并到${target}`;
  }
  if (item.relation === "supersede") {
    return `用${source}取代${target}`;
  }
  return pairTitle(item);
}

/** 展开后的“批准后会发生什么”，每篇笔记一句。 */
export function approvalEffect(item: ProposalItem): string[] {
  const oldPart = `《${noteName(item.old_section.note_path)}》的〈${sectionName(item.old_section)}〉`;
  const newPart = `这篇笔记的〈${sectionName(item.new_section)}〉`;
  if (item.relation === "merge") {
    return [
      `${oldPart}：正文整段换成下面的合并稿。`,
      `${newPart}：标题下加一行“已合并到……”的标记，原文保留。`
    ];
  }
  if (item.relation === "supersede") {
    return [`${oldPart}：标题下加一行“已被……取代”的标记，原文保留。`, "这篇笔记不改。"];
  }
  if (item.relation === "link") {
    return [`${oldPart}和${newPart}：末尾各加一行指向对方的链接。`];
  }
  return ["批准后会按下面“将写入的内容”改动笔记。"];
}

export function countPendingItems(proposal: RelationProposal): number {
  return proposal.items.filter((item) => item.status === "pending").length;
}

/** 提案列表里的那一行：要决定几条、互链建议几条。 */
export function countReviewItems(proposal: RelationProposal): { decide: number; link: number } {
  let decide = 0;
  let link = 0;
  for (const item of proposal.items) {
    if (item.status !== "pending") {
      continue;
    }
    if (reviewKindOf(item.relation) === "link") {
      link += 1;
    } else {
      decide += 1;
    }
  }
  return { decide, link };
}

// ---------------------------------------------------------------- 写入结果

export interface OutcomeLine {
  item_id: string;
  relation: Relation;
  /** “〈新章节名〉→《旧笔记名》〈旧章节名〉”。 */
  title: string;
  status: ItemStatus;
  status_detail: string | null;
  text: string;
}

export interface OutcomeCounts {
  written: number;
  notWritten: number;
  noRepeat: number;
  again: number;
  /** 已批准、还没写的（提案还在写入中）。 */
  waiting: number;
}

export interface OutcomeSummary {
  /** 逐条列出的：要决定的条目、勾选（批准）了的互链，按序号。没勾的互链不在这里。 */
  lines: OutcomeLine[];
  /** lines 里没写成的（stale / failed / partial）。 */
  notWritten: OutcomeLine[];
  /** lines 里已批准、还没写的（approved / pending）。 */
  waiting: OutcomeLine[];
  /** lines 里按用户的决定不写的（拒绝、跳过）。 */
  declined: OutcomeLine[];
  /** lines 里写进去了的（applied）。 */
  written: OutcomeLine[];
  /** 没勾的互链合成的一行；没有就是 null。 */
  unselectedLinks: { count: number; text: string } | null;
  counts: OutcomeCounts;
}

const NOT_WRITTEN: ReadonlySet<ItemStatus> = new Set(["stale", "failed", "partial"]);
const WAITING: ReadonlySet<ItemStatus> = new Set(["approved", "pending"]);
const DECLINED: ReadonlySet<ItemStatus> = new Set(["rejected", "skipped"]);

/**
 * 进过审批的条目（有操作的条目）现在是什么结果，按序号。`views` 给了就用它的状态（提交决定的返回），
 * 否则用提案里的。recorded 和编译失败的条目没有操作，不列。
 * 勾选的互链和要决定的条目各一行；没勾的互链（拒绝、跳过的互链）不逐条列，合成一行
 * “互链清单里没勾的 N 条：已记为不要 / 这次没处理”。
 */
export function summarizeOutcome(proposal: RelationProposal, views?: readonly ItemStatusView[]): OutcomeSummary {
  const viewById = new Map((views ?? []).map((view) => [view.item_id, view]));
  const lines: OutcomeLine[] = [];
  let unselectedRejected = 0;
  let unselectedSkipped = 0;
  const counts: OutcomeCounts = { written: 0, notWritten: 0, noRepeat: 0, again: 0, waiting: 0 };
  const reviewed = proposal.items
    .filter((item) => item.ops.length > 0)
    .sort((first, second) => first.ordinal - second.ordinal);
  for (const item of reviewed) {
    const view = viewById.get(item.item_id);
    const status = view ? view.status : item.status;
    const detail = (view ? view.status_detail : item.status_detail) ?? null;
    if (status === "applied") {
      counts.written += 1;
    } else if (NOT_WRITTEN.has(status)) {
      counts.notWritten += 1;
    } else if (status === "rejected") {
      counts.noRepeat += 1;
    } else if (status === "skipped") {
      counts.again += 1;
    } else if (WAITING.has(status)) {
      counts.waiting += 1;
    }
    if (reviewKindOf(item.relation) === "link" && DECLINED.has(status)) {
      if (status === "rejected") {
        unselectedRejected += 1;
      } else {
        unselectedSkipped += 1;
      }
      continue;
    }
    lines.push({
      item_id: item.item_id,
      relation: item.relation,
      title: pairTitle(item),
      status,
      status_detail: detail,
      text: describeItem(status, detail)
    });
  }
  const unselected = unselectedRejected + unselectedSkipped;
  let unselectedLinks: OutcomeSummary["unselectedLinks"] = null;
  if (unselected > 0) {
    let what: string;
    if (unselectedSkipped === 0) {
      what = "已记为不要，两节内容不变就不再提";
    } else if (unselectedRejected === 0) {
      what = "这次没处理，下次分析还会再提";
    } else {
      what = `${unselectedRejected} 条已记为不要，${unselectedSkipped} 条这次没处理`;
    }
    unselectedLinks = { count: unselected, text: `互链清单里没勾的 ${unselected} 条：${what}。` };
  }
  return {
    lines,
    notWritten: lines.filter((line) => NOT_WRITTEN.has(line.status)),
    waiting: lines.filter((line) => WAITING.has(line.status)),
    declined: lines.filter((line) => DECLINED.has(line.status)),
    written: lines.filter((line) => line.status === "applied"),
    unselectedLinks,
    counts
  };
}

/** 写入结果最上面的计数：“写入 N 条；没写成 N 条；不再提 N 条；下次再提 N 条”。 */
export function outcomeCountsText(counts: OutcomeCounts): string {
  const parts = [
    `写入 ${counts.written} 条`,
    `没写成 ${counts.notWritten} 条`,
    `不再提 ${counts.noRepeat} 条`,
    `下次再提 ${counts.again} 条`
  ];
  if (counts.waiting > 0) {
    parts.push(`还没写 ${counts.waiting} 条`);
  }
  return parts.join("；");
}

/** 提案整体怎么样了，一句话（不显示 `partial` 这类原始状态）。 */
export function describeProposalOutcome(status: RelationProposalStatus, counts: OutcomeCounts): string {
  if (status === "executing") {
    return "还没写完，可以点“继续写入”。";
  }
  if (status === "pending") {
    return "还没提交。";
  }
  if (counts.notWritten > 0) {
    return `有 ${counts.notWritten} 条没写成，原因见下面。`;
  }
  if (counts.written > 0) {
    return "全部写完。";
  }
  return "已提交，这次没有要写入的内容。";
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

function requireDecideItem(session: ReviewSession, itemId: string): ReviewItem {
  const entry = requireItem(session, itemId);
  if (entry.kind !== "decide") {
    throw new Error(`item ${itemId} is a link; links are ticked in the link list (setLinkSelected / activateLinkList)`);
  }
  return entry;
}

/** 整篇再挑一遍时没留的互链对数，和说明框列表里的那一行。 */
export interface LinksNotSelected {
  count: number;
  text: string;
}

/**
 * 整篇再挑一遍时没留的互链（W13 的计数 links_not_selected）：“3 对过了规则，整篇再挑一遍时没有留下：
 * 只是同主题，或说不出点过去能得到什么”。是 0、没有这个键或取不到任务计数（null）就是 null。
 */
export function linksNotSelected(counts: Readonly<Record<string, unknown>> | null): LinksNotSelected | null {
  if (counts === null) {
    return null;
  }
  const n = countValue(counts, "links_not_selected");
  if (n <= 0) {
    return null;
  }
  return { count: n, text: `${n} 对过了规则，整篇再挑一遍时没有留下：只是同主题，或说不出点过去能得到什么` };
}

/** 这次互链做过取舍：开关开着（links_select_on = 1）且没失败。取不到任务计数（null）时是 false。 */
export function linksWereSelected(counts: Readonly<Record<string, unknown>> | null): boolean {
  return counts !== null && countValue(counts, "links_select_on") === 1 && countValue(counts, "links_select_failed") === 0;
}
