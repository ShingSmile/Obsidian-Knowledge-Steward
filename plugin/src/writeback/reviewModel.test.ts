import assert from "node:assert/strict";
import test from "node:test";

import type {
  ItemStatusView,
  ProposalItem,
  RelationProposal,
  SectionSnapshot,
  WritebackOp
} from "./relationContracts.ts";
import {
  DRAFT_PLACEHOLDER,
  LINK_NOTE_PREFIX,
  activate,
  activateLinkList,
  afterSubmitText,
  analysisCountLines,
  linksNotSelected,
  linksWereSelected,
  analysisResultLines,
  approvalEffect,
  buildDecisionRequest,
  collapseItem,
  collapseLinkList,
  compileFailureLines,
  countHeadingLines,
  countPendingItems,
  countReviewItems,
  createReviewSession,
  describeItem,
  describeProposalOutcome,
  draftInputText,
  formatCompileFailures,
  headingTrail,
  itemHeadline,
  linksFilteredByRules,
  missingText,
  noteFolder,
  noteName,
  outcomeCountsText,
  pairTitle,
  pause,
  previewOps,
  progressText,
  relationLabel,
  resume,
  sectionName,
  setDecision,
  setDraft,
  setLinkSelected,
  splitLinkListMs,
  subheadingNote,
  summarizeOutcome,
  summarizeSession,
  type ReviewSession
} from "./reviewModel.ts";

// 提案、笔记、章节全是编造的。规则编号指 W7 卡“任务方案”第 1 节；W10 卡 B.1 把互链改成了清单（勾没勾）。

const PROPOSAL_ID = "prop_review";
const NEW_PATH = "收件箱/新笔记.md";
const OLD_A = "项目/旧笔记甲.md";
const OLD_B = "项目/旧笔记乙.md";

function section(notePath: string, heading: string | null, text: string): SectionSnapshot {
  return { note_path: notePath, section_id: null, heading_path: heading, start_line: 3, end_line: 4, text };
}

function op(itemId: string, opId: string, notePath: string, fields: Partial<WritebackOp>): WritebackOp {
  return {
    op_id: opId,
    item_id: itemId,
    note_path: notePath,
    kind: "link",
    primitive: "insert_after",
    line: 2,
    line_text: "锚点行",
    end_line: null,
    end_text: null,
    text: "",
    status: "planned",
    ...fields
  };
}

function baseItem(ordinal: number, fields: Partial<ProposalItem>): ProposalItem {
  return {
    item_id: `${PROPOSAL_ID}_i${String(ordinal).padStart(3, "0")}`,
    ordinal,
    relation: "link",
    confidence: 0.5,
    risk_level: "low",
    status: "pending",
    status_detail: null,
    reason: "编造的判断依据",
    new_section: section(NEW_PATH, "新笔记 > 结论", "新的正文。"),
    old_section: section(OLD_A, "旧笔记甲 > 小节", "旧的正文。"),
    evidence: [{ side: "new", quote: "新的正文", verified: true, note: null }],
    ops: [],
    draft: null,
    draft_edited: null,
    dedup_key: `dedup_${ordinal}`,
    decision_ms: null,
    ...fields
  };
}

const MERGE_ID = `${PROPOSAL_ID}_i000`;
const LINK_ID = `${PROPOSAL_ID}_i001`;
const SUPERSEDE_ID = `${PROPOSAL_ID}_i002`;
const MERGE_DRAFT = "旧的正文。\n\n以下并入自 [[新笔记#结论]]：\n\n新的正文。";
// 互链的稿子是“链接后面的那一小段”：空串，或 " —— " 加说明（W7 卡 1.3、1.5）。
const LINK_DRAFT = " —— 两边侧重点不同";
const LINK_NOTE = "两边侧重点不同";

const MERGE_ITEM = baseItem(0, {
  relation: "merge",
  risk_level: "high",
  confidence: 0.6,
  draft: MERGE_DRAFT,
  ops: [
    op(MERGE_ID, "op_a00000000001", OLD_A, {
      kind: "merge_body",
      primitive: "replace_lines",
      line: 3,
      line_text: "旧的正文。",
      end_line: 4,
      end_text: "旧的第二行。",
      text: `> [!info] 已并入 [[新笔记#结论]] 的内容 %%ks:op_a00000000001%%\n\n${DRAFT_PLACEHOLDER}`
    }),
    op(MERGE_ID, "op_a00000000002", NEW_PATH, {
      kind: "merged_marker",
      line: 2,
      line_text: "## 结论",
      text: "> [!info] 这一节已合并到 [[旧笔记甲#小节]] %%ks:op_a00000000002%%"
    })
  ]
});

const LINK_ITEM = baseItem(1, {
  relation: "link",
  risk_level: "low",
  confidence: 0.99,
  old_section: section(OLD_B, null, "乙的正文。"),
  draft: LINK_DRAFT,
  ops: [
    op(LINK_ID, "op_b00000000001", OLD_B, {
      line: 5,
      line_text: "乙的正文。",
      text: `> [!info] 相关：[[新笔记#结论]]${DRAFT_PLACEHOLDER} %%ks:op_b00000000001%%`
    }),
    op(LINK_ID, "op_b00000000002", NEW_PATH, {
      line: 3,
      line_text: "新的正文。",
      text: `> [!info] 相关：[[旧笔记乙]]${DRAFT_PLACEHOLDER} %%ks:op_b00000000002%%`
    })
  ]
});

const SUPERSEDE_ITEM = baseItem(2, {
  relation: "supersede",
  risk_level: "high",
  confidence: 0.7,
  ops: [
    op(SUPERSEDE_ID, "op_c00000000001", OLD_A, {
      kind: "supersede_marker",
      line: 0,
      line_text: "",
      text: "> [!warning] 这一节已被 [[新笔记#结论]] 取代 %%ks:op_c00000000001%%"
    })
  ]
});

const LINK_EMPTY_ID = `${PROPOSAL_ID}_i007`;
const LINK_EMPTY_ITEM = baseItem(7, {
  relation: "link",
  draft: "",
  ops: [
    op(LINK_EMPTY_ID, "op_d00000000001", OLD_A, {
      line: 5,
      line_text: "旧的正文。",
      text: `> [!info] 相关：[[新笔记#结论]]${DRAFT_PLACEHOLDER} %%ks:op_d00000000001%%`
    })
  ]
});

const LINK_C_ID = `${PROPOSAL_ID}_i010`;
const LINK_C_ITEM = baseItem(10, {
  relation: "link",
  draft: "",
  ops: [
    op(LINK_C_ID, "op_f00000000001", OLD_B, {
      line: 5,
      line_text: "乙的正文。",
      text: `> [!info] 相关：[[新笔记#结论]]${DRAFT_PLACEHOLDER} %%ks:op_f00000000001%%`
    })
  ]
});

/** 第二条取代：给“要决定的条目”多一条，替代原来拿互链当三选一条目用的那些用例。 */
const SUPERSEDE_B_ID = `${PROPOSAL_ID}_i008`;
const SUPERSEDE_B_ITEM = baseItem(8, {
  relation: "supersede",
  risk_level: "high",
  old_section: section(OLD_B, "旧笔记乙 > 旧做法", "旧的做法。"),
  ops: [
    op(SUPERSEDE_B_ID, "op_e00000000001", OLD_B, {
      kind: "supersede_marker",
      line: 1,
      line_text: "## 旧做法",
      text: "> [!warning] 这一节已被 [[新笔记#结论]] 取代 %%ks:op_e00000000001%%"
    })
  ]
});

const RECORDED_ITEM = baseItem(3, { relation: "none", status: "recorded" });
const FAILED_1 = baseItem(4, { relation: "merge", status: "failed", status_detail: "locate_failed:old" });
const FAILED_2 = baseItem(5, { relation: "link", status: "failed", status_detail: "no_safe_position" });
const FAILED_3 = baseItem(6, { relation: "supersede", status: "failed", status_detail: "locate_failed:old" });

function makeProposal(items: ProposalItem[]): RelationProposal {
  return {
    proposal_id: PROPOSAL_ID,
    new_note_path: NEW_PATH,
    status: "pending",
    summary: "编造的摘要",
    analysis_run_id: null,
    notes: [],
    items,
    created_at: "2026-12-02T08:00:00+00:00"
  };
}

function freshSession(): ReviewSession {
  // 数组里故意打乱：后端给的序号才是顺序。
  return createReviewSession(makeProposal([
    LINK_ITEM, FAILED_1, MERGE_ITEM, RECORDED_ITEM, FAILED_2, SUPERSEDE_ITEM, FAILED_3
  ]));
}

/** 三条互链（序号 1、7、10），没有要决定的条目。 */
function linksSession(): ReviewSession {
  return createReviewSession(makeProposal([LINK_C_ITEM, LINK_ITEM, LINK_EMPTY_ITEM]));
}

function entry(session: ReviewSession, itemId: string) {
  const found = session.items.find((candidate) => candidate.item.item_id === itemId);
  assert.ok(found, `missing ${itemId}`);
  return found;
}

/** 给要决定的两条（合并、取代）点决定；互链不动。 */
function decideAll(session: ReviewSession, now: number): void {
  setDecision(session, MERGE_ID, "approve", now);
  setDecision(session, SUPERSEDE_ID, "skip", now);
}

// ---------------------------------------------------------------- 规则 1

test("1.1 pending items follow the backend ordinal, not risk or confidence", () => {
  const session = freshSession();
  // 按风险排会是 merge、supersede、link；按把握排 link 在最前。都不是。
  assert.deepEqual(session.items.map((item) => item.item.item_id), [MERGE_ID, LINK_ID, SUPERSEDE_ID]);
  assert.ok(session.items.every((item) => item.decision === null && item.elapsedMs === 0 && !item.selected));
});

test("1.1 merge and supersede go to the decide list, links to the link list, both by ordinal", () => {
  const session = createReviewSession(makeProposal([
    LINK_C_ITEM, SUPERSEDE_B_ITEM, LINK_ITEM, SUPERSEDE_ITEM, MERGE_ITEM, LINK_EMPTY_ITEM
  ]));
  assert.deepEqual(session.decideItems.map((item) => item.item.item_id), [MERGE_ID, SUPERSEDE_ID, SUPERSEDE_B_ID]);
  assert.deepEqual(session.linkItems.map((item) => item.item.item_id), [LINK_ID, LINK_EMPTY_ID, LINK_C_ID]);
  assert.ok(session.decideItems.every((item) => item.kind === "decide"));
  assert.ok(session.linkItems.every((item) => item.kind === "link"));
  assert.equal(session.linkListOpened, false);
  assert.equal(session.linkListElapsedMs, 0);
  // 万一出现别的关系，也归“要决定的”。
  const odd = baseItem(11, { relation: "none" });
  const withOdd = createReviewSession(makeProposal([odd]));
  assert.equal(withOdd.decideItems.length, 1);
  assert.equal(withOdd.linkItems.length, 0);
  assert.deepEqual(countReviewItems(makeProposal([LINK_ITEM, MERGE_ITEM, LINK_C_ITEM, RECORDED_ITEM, FAILED_1])), {
    decide: 1,
    link: 2
  });
});

test("1.1 recorded and compile-failed items are not review items; failures become one summary line", () => {
  const session = freshSession();
  const ids = session.items.map((item) => item.item.item_id);
  assert.ok(!ids.includes(RECORDED_ITEM.item_id));
  assert.ok(!ids.includes(FAILED_1.item_id));
  assert.deepEqual(session.compileFailures, {
    count: 3,
    reasons: [
      { detail: "locate_failed:old", count: 2 },
      { detail: "no_safe_position", count: 1 }
    ]
  });
  assert.equal(
    formatCompileFailures(session.compileFailures),
    "3 对有建议，但没法自动改："
    + "在旧笔记里找不到这一节的位置 ×2；"
    + "没有安全的位置可写（在属性区或代码块里） ×1。"
  );
  const clean = createReviewSession(makeProposal([MERGE_ITEM]));
  assert.equal(formatCompileFailures(clean.compileFailures), null);
});

test("1.1 a compile failure with an unknown detail is summarized verbatim", () => {
  const odd = baseItem(9, { status: "failed", status_detail: "brand_new_reason" });
  const session = createReviewSession(makeProposal([MERGE_ITEM, odd]));
  assert.equal(
    formatCompileFailures(session.compileFailures),
    "1 对有建议，但没法自动改：brand_new_reason ×1。"
  );
});

test("1.1 compile failures are also listed one per line, by ordinal", () => {
  const odd = baseItem(9, { status: "failed", status_detail: "brand_new_reason" });
  const blank = baseItem(12, { relation: "supersede", status: "failed", status_detail: null });
  const lines = compileFailureLines(makeProposal([FAILED_2, odd, MERGE_ITEM, FAILED_1, blank]));
  assert.deepEqual(lines, [
    "合并 · 〈结论〉→《旧笔记甲》〈小节〉：在旧笔记里找不到这一节的位置",
    "互链 · 〈结论〉→《旧笔记甲》〈小节〉：没有安全的位置可写（在属性区或代码块里）",
    "互链 · 〈结论〉→《旧笔记甲》〈小节〉：brand_new_reason",
    "取代 · 〈结论〉→《旧笔记甲》〈小节〉：没有给出原因"
  ]);
});

test("1.1 only a pending proposal can be reviewed", () => {
  assert.throws(
    () => createReviewSession({ ...makeProposal([MERGE_ITEM]), status: "executing" }),
    /only pending proposals/
  );
});

// ---------------------------------------------------------------- 规则 2

test("1.2 setDecision sets, changes and clears a decision", () => {
  const session = freshSession();
  setDecision(session, SUPERSEDE_ID, "approve", 0);
  assert.equal(entry(session, SUPERSEDE_ID).decision, "approve");
  setDecision(session, SUPERSEDE_ID, "skip", 0);
  assert.equal(entry(session, SUPERSEDE_ID).decision, "skip");
  setDecision(session, SUPERSEDE_ID, null, 0);
  assert.equal(entry(session, SUPERSEDE_ID).decision, null);
});

test("1.2 setDecision refuses items that are not pending in this proposal, and links", () => {
  const session = freshSession();
  assert.throws(() => setDecision(session, RECORDED_ITEM.item_id, "approve", 0), /not a pending item/);
  assert.throws(() => setDecision(session, FAILED_1.item_id, "approve", 0), /not a pending item/);
  assert.throws(() => setDecision(session, "nope", "reject", 0), /not a pending item/);
  // 互链没有三选一，只有勾没勾。
  assert.throws(() => setDecision(session, LINK_ID, "approve", 0), /is a link/);
  assert.equal(entry(session, LINK_ID).decision, null);
});

test("1.2 setLinkSelected ticks and unticks a link; it refuses decide items", () => {
  const session = freshSession();
  assert.equal(entry(session, LINK_ID).selected, false);
  setLinkSelected(session, LINK_ID, true);
  assert.equal(entry(session, LINK_ID).selected, true);
  setLinkSelected(session, LINK_ID, false);
  assert.equal(entry(session, LINK_ID).selected, false);
  assert.throws(() => setLinkSelected(session, MERGE_ID, true), /not a link/);
  assert.throws(() => setLinkSelected(session, RECORDED_ITEM.item_id, true), /not a pending item/);
});

// ---------------------------------------------------------------- 规则 3

test("1.3 merge and link drafts can be edited; supersede has no draft and throws", () => {
  const session = freshSession();
  assert.equal(entry(session, MERGE_ID).draftInput, "multi_line");
  assert.equal(entry(session, LINK_ID).draftInput, "single_line");
  assert.equal(entry(session, SUPERSEDE_ID).draftInput, null);
  assert.equal(entry(session, SUPERSEDE_ID).draft, null);

  assert.equal(setDraft(session, MERGE_ID, "改过的合并稿"), "改过的合并稿");
  assert.equal(entry(session, MERGE_ID).draft, "改过的合并稿");
  assert.throws(() => setDraft(session, SUPERSEDE_ID, "取代没有稿子"), /no draft to edit/);
  assert.equal(entry(session, SUPERSEDE_ID).draft, null);
});

test("1.3 a link note becomes ' —— ' + note; newlines turn into single spaces and edges are trimmed", () => {
  const session = freshSession();
  assert.equal(LINK_NOTE_PREFIX, " —— ");
  assert.equal(setDraft(session, LINK_ID, "区别在于范围"), " —— 区别在于范围");
  assert.equal(entry(session, LINK_ID).draft, " —— 区别在于范围");
  assert.equal(
    setDraft(session, LINK_ID, "  第一行\n第二行\r\n第三行\r第四行 \n"),
    " —— 第一行 第二行 第三行 第四行"
  );
  assert.equal(setDraft(session, LINK_ID, "空行\n\n之后"), " —— 空行  之后");
  // 输入框里显示的是说明本身。
  assert.equal(draftInputText(entry(session, LINK_ID)), "空行  之后");
  // 合并稿原样存，不去空白、不换行。
  assert.equal(setDraft(session, MERGE_ID, "  甲\n\n乙\r\n"), "  甲\n\n乙\r\n");
  assert.equal(draftInputText(entry(session, MERGE_ID)), "  甲\n\n乙\r\n");
});

test("1.3 a link note left empty (or only whitespace) is an empty draft; no draft_edited when the initial one is empty too", () => {
  const session = createReviewSession(makeProposal([LINK_EMPTY_ITEM]));
  assert.equal(entry(session, LINK_EMPTY_ID).draft, "");
  assert.equal(draftInputText(entry(session, LINK_EMPTY_ID)), "");
  assert.equal(setDraft(session, LINK_EMPTY_ID, "写了又删"), " —— 写了又删");
  assert.equal(setDraft(session, LINK_EMPTY_ID, " \n\t "), "");
  setLinkSelected(session, LINK_EMPTY_ID, true);
  const built = buildDecisionRequest(session);
  assert.ok(built.ok);
  assert.deepEqual(built.request.decisions, [{ item_id: LINK_EMPTY_ID, decision: "approve", decision_ms: 0 }]);
});

test("1.3 the input is restored from an initial ' —— note' draft; clearing it sends an empty draft_edited", () => {
  const session = freshSession();
  assert.equal(entry(session, LINK_ID).draft, LINK_DRAFT);
  assert.equal(draftInputText(entry(session, LINK_ID)), LINK_NOTE);
  setDraft(session, LINK_ID, "");
  decideAll(session, 0);
  setLinkSelected(session, LINK_ID, true);
  const built = buildDecisionRequest(session);
  assert.ok(built.ok);
  assert.equal(built.request.decisions[1].item_id, LINK_ID);
  assert.equal(built.request.decisions[1].draft_edited, "");
});

// ---------------------------------------------------------------- 规则 4

test("1.4 draft content is not validated in the plugin; the backend's 400 is the only check", () => {
  const session = freshSession();
  const sneaky = `含标记 %%ks:op_000000000000%% 含占位符 ${DRAFT_PLACEHOLDER} 含 <SCRIPT> ${"长".repeat(20001)}`;
  assert.equal(setDraft(session, MERGE_ID, sneaky), sneaky);
  decideAll(session, 0);
  const built = buildDecisionRequest(session);
  assert.ok(built.ok);
  assert.equal(built.request.decisions[0].draft_edited, sneaky);
});

// ---------------------------------------------------------------- 规则 5

test("1.5 previewOps substitutes the current draft and groups ops by note", () => {
  const session = freshSession();
  setDraft(session, LINK_ID, "  改过的说明 ");
  const preview = previewOps(LINK_ITEM, entry(session, LINK_ID).draft);
  assert.deepEqual(preview.map((note) => [note.note_path, note.role, note.ops.length]), [
    [OLD_B, "old", 1],
    [NEW_PATH, "new", 1]
  ]);
  assert.equal(
    preview[0].ops[0].text,
    "> [!info] 相关：[[新笔记#结论]] —— 改过的说明 %%ks:op_b00000000001%%"
  );
  assert.equal(preview[1].ops[0].text, "> [!info] 相关：[[旧笔记乙]] —— 改过的说明 %%ks:op_b00000000002%%");
  assert.equal(preview[0].ops[0].placement, "插在“乙的正文。”这一行后面。");

  const merge = previewOps(MERGE_ITEM, MERGE_DRAFT);
  assert.equal(
    merge[0].ops[0].text,
    `> [!info] 已并入 [[新笔记#结论]] 的内容 %%ks:op_a00000000001%%\n\n${MERGE_DRAFT}`
  );
  assert.equal(
    merge[0].ops[0].placement,
    "替换从“旧的正文。”到“旧的第二行。”的这些行；这段里已有的系统标记行会保留。"
  );
  assert.equal(merge[1].ops[0].text, MERGE_ITEM.ops[1].text);
});

test("1.5 placement quotes a single replaced line, and cuts a long anchor line short", () => {
  const single = baseItem(20, {
    relation: "merge",
    ops: [op("x", "op_x", OLD_A, { primitive: "replace_lines", line: 4, line_text: "唯一的一行", end_line: 4, end_text: "唯一的一行" })]
  });
  assert.equal(previewOps(single, "")[0].ops[0].placement, "替换“唯一的一行”这一行；这段里已有的系统标记行会保留。");
  const long = "一".repeat(36) + "二三四";
  const item = baseItem(21, { ops: [op("y", "op_y", OLD_A, { line: 9, line_text: `  ${long}  ` })] });
  assert.equal(previewOps(item, "")[0].ops[0].placement, `插在“${"一".repeat(36)}…”这一行后面。`);
});

test("1.5 an empty link note previews as the bare link with no stray dash", () => {
  const session = createReviewSession(makeProposal([LINK_EMPTY_ITEM]));
  const preview = previewOps(LINK_EMPTY_ITEM, entry(session, LINK_EMPTY_ID).draft);
  assert.equal(preview[0].ops[0].text, "> [!info] 相关：[[新笔记#结论]] %%ks:op_d00000000001%%");
  assert.ok(!preview[0].ops[0].text.includes("—"));
  setDraft(session, LINK_EMPTY_ID, "补一句");
  const filled = previewOps(LINK_EMPTY_ITEM, entry(session, LINK_EMPTY_ID).draft);
  assert.equal(filled[0].ops[0].text, "> [!info] 相关：[[新笔记#结论]] —— 补一句 %%ks:op_d00000000001%%");
});

test("1.5 previewOps substitutes literally like Python str.replace ($& and $1 are not special)", () => {
  const preview = previewOps(LINK_ITEM, " —— 价格 $& 和 $1 和 $$");
  assert.equal(
    preview[0].ops[0].text,
    "> [!info] 相关：[[新笔记#结论]] —— 价格 $& 和 $1 和 $$ %%ks:op_b00000000001%%"
  );
});

test("1.5 templates without a placeholder are shown as is; a missing draft leaves the template visible", () => {
  const supersede = previewOps(SUPERSEDE_ITEM, null);
  assert.equal(supersede.length, 1);
  assert.equal(supersede[0].role, "old");
  assert.equal(supersede[0].ops[0].text, SUPERSEDE_ITEM.ops[0].text);
  assert.equal(supersede[0].ops[0].placement, "插在笔记最前面。");
  const noDraft = previewOps(LINK_ITEM, null);
  assert.ok(noDraft[0].ops[0].text.includes(DRAFT_PLACEHOLDER));
});

// ---------------------------------------------------------------- 规则 6

test("1.6 activate, pause and resume accumulate time for the viewed item only", () => {
  const session = freshSession();
  activate(session, MERGE_ID, 1000);
  pause(session, 4000); // 面板失焦
  resume(session, 10_000); // 回来，接着计同一条
  setDecision(session, MERGE_ID, "approve", 12_500);
  assert.equal(entry(session, MERGE_ID).elapsedMs, 3000 + 2500);
  assert.equal(entry(session, LINK_ID).elapsedMs, 0);
  assert.equal(session.linkListElapsedMs, 0);
});

test("1.6 at most one thing is timed: activating another card or the link list stops the first", () => {
  const session = freshSession();
  activate(session, MERGE_ID, 0);
  activate(session, MERGE_ID, 500); // 已经在计它：不重置
  activateLinkList(session, 2000);
  assert.equal(session.activeItemId, null); // 展开清单：卡片收起
  activateLinkList(session, 2300); // 已经在计清单：不重置
  activate(session, SUPERSEDE_ID, 2600);
  assert.equal(session.linkListActive, false); // 点开卡片：清单收起
  pause(session, 3000);
  assert.equal(session.activeItemId, SUPERSEDE_ID);
  assert.deepEqual(session.items.map((item) => item.elapsedMs), [2000, 0, 400]);
  assert.equal(session.linkListElapsedMs, 600);
});

test("1.6 the link list: collapsing, pausing and re-opening accumulate like a card", () => {
  const session = freshSession();
  activateLinkList(session, 1000);
  assert.ok(session.linkListOpened && session.linkListActive);
  pause(session, 1500); // 面板失焦：清单还展开着，表停
  assert.ok(session.linkListActive);
  resume(session, 9000); // 回来：接着计清单
  collapseLinkList(session, 9300);
  assert.equal(session.linkListActive, false);
  assert.equal(session.linkListElapsedMs, 800);
  collapseLinkList(session, 20_000); // 已经收起：不动
  resume(session, 30_000); // 收起后面板回来：什么都不计
  assert.equal(session.runningSince, null);
  activateLinkList(session, 40_000);
  pause(session, 40_200);
  assert.equal(session.linkListElapsedMs, 1000);
  assert.ok(session.linkListOpened);
});

test("1.6 collapsing an open card stops its clock; collapsing a card that is not open does nothing", () => {
  const session = freshSession();
  activate(session, MERGE_ID, 0);
  collapseItem(session, SUPERSEDE_ID, 100);
  assert.equal(session.activeItemId, MERGE_ID);
  collapseItem(session, MERGE_ID, 700);
  assert.equal(session.activeItemId, null);
  assert.equal(session.runningSince, null);
  activate(session, MERGE_ID, 1000); // 再点开：接着累计
  pause(session, 1300);
  assert.equal(entry(session, MERGE_ID).elapsedMs, 1000);
  assert.throws(() => activate(session, LINK_ID, 0), /is a link/);
  assert.throws(() => collapseItem(session, LINK_ID, 0), /is a link/);
});

test("1.6 deciding stops the clock; re-opening the item keeps accumulating", () => {
  const session = freshSession();
  activate(session, MERGE_ID, 0);
  setDecision(session, MERGE_ID, "approve", 1000);
  assert.equal(session.activeItemId, null);
  pause(session, 5000);
  resume(session, 6000); // 停了表的条目不会因为面板回来而接着计
  assert.equal(entry(session, MERGE_ID).elapsedMs, 1000);
  activate(session, MERGE_ID, 20_000); // 再点开改稿
  setDraft(session, MERGE_ID, "改过的合并稿");
  setDecision(session, MERGE_ID, "approve", 20_700);
  assert.equal(entry(session, MERGE_ID).elapsedMs, 1700);
});

test("1.6 clearing a decision does not stop the clock; deciding a non-active item leaves the clock alone", () => {
  const session = freshSession();
  activate(session, MERGE_ID, 0);
  setDecision(session, SUPERSEDE_ID, "reject", 100); // 不是正在看的条目
  assert.equal(session.activeItemId, MERGE_ID);
  setDecision(session, MERGE_ID, null, 200);
  assert.equal(session.activeItemId, MERGE_ID);
  assert.equal(session.runningSince, 0);
  pause(session, 900);
  assert.equal(entry(session, MERGE_ID).elapsedMs, 900);
  assert.equal(entry(session, SUPERSEDE_ID).elapsedMs, 0);
});

test("1.6 ticking a link does not touch the clock", () => {
  const session = freshSession();
  activateLinkList(session, 0);
  setLinkSelected(session, LINK_ID, true);
  assert.ok(session.linkListActive);
  assert.equal(session.runningSince, 0);
});

test("1.6 resume with nothing active does nothing; activate while paused starts the clock", () => {
  const session = freshSession();
  pause(session, 0);
  resume(session, 100);
  assert.equal(session.runningSince, null);
  pause(session, 200);
  activate(session, MERGE_ID, 300); // 点了卡片：面板正被看着
  assert.equal(session.paused, false);
  pause(session, 800);
  assert.equal(entry(session, MERGE_ID).elapsedMs, 500);
  pause(session, 900);
  activateLinkList(session, 1000); // 展开清单也一样
  assert.equal(session.paused, false);
});

test("1.6 an item never opened is 0 ms; decision_ms is rounded; time running backwards counts as 0", () => {
  const session = createReviewSession(makeProposal([MERGE_ITEM, SUPERSEDE_ITEM, SUPERSEDE_B_ITEM]));
  activate(session, MERGE_ID, 0.25);
  setDecision(session, MERGE_ID, "approve", 1000.75); // 1000.5 → 1001
  activate(session, SUPERSEDE_ID, 5000);
  setDecision(session, SUPERSEDE_ID, "reject", 4000); // 时钟倒退
  setDecision(session, SUPERSEDE_B_ID, "skip", 6000); // 从没点开
  const built = buildDecisionRequest(session);
  assert.ok(built.ok);
  assert.deepEqual(built.request.decisions.map((decision) => decision.decision_ms), [1001, 0, 0]);
});

test("1.6 the running segment counts only once paused (the panel pauses before submitting)", () => {
  const session = freshSession();
  decideAll(session, 0);
  activate(session, MERGE_ID, 1000); // 决定之后又点开看
  const before = buildDecisionRequest(session);
  assert.ok(before.ok);
  assert.equal(before.request.decisions[0].decision_ms, 0);
  pause(session, 1800);
  const after = buildDecisionRequest(session);
  assert.ok(after.ok);
  assert.equal(after.request.decisions[0].decision_ms, 800);
});

test("1.6 the link list's time is split over the links: floor each, the remainder one by one from the front", () => {
  assert.deepEqual(splitLinkListMs(1000, 3), [334, 333, 333]);
  assert.deepEqual(splitLinkListMs(1001, 3), [334, 334, 333]);
  assert.deepEqual(splitLinkListMs(999, 3), [333, 333, 333]);
  assert.deepEqual(splitLinkListMs(2, 3), [1, 1, 0]);
  assert.deepEqual(splitLinkListMs(10_001, 26).reduce((sum, value) => sum + value, 0), 10_001);
  assert.deepEqual(splitLinkListMs(1000.5, 2), [501, 500]); // 先四舍五入成整数
  assert.deepEqual(splitLinkListMs(0, 3), [0, 0, 0]);
  assert.deepEqual(splitLinkListMs(500, 0), []);

  const session = linksSession();
  activateLinkList(session, 0);
  collapseLinkList(session, 400);
  activateLinkList(session, 1000);
  pause(session, 1600);
  assert.equal(session.linkListElapsedMs, 1000);
  setLinkSelected(session, LINK_EMPTY_ID, true);
  const built = buildDecisionRequest(session);
  assert.ok(built.ok);
  const ms = built.request.decisions.map((decision) => decision.decision_ms);
  assert.deepEqual(ms, [334, 333, 333]); // 按序号：1、7、10
  assert.equal(ms.reduce((sum, value) => sum! + value!, 0), session.linkListElapsedMs);
});

test("1.6 links get 0 ms each when the list was never opened", () => {
  const session = freshSession();
  activate(session, MERGE_ID, 0);
  setDecision(session, MERGE_ID, "approve", 900);
  setDecision(session, SUPERSEDE_ID, "skip", 900);
  const built = buildDecisionRequest(session);
  assert.ok(built.ok);
  assert.deepEqual(built.request.decisions.map((decision) => [decision.item_id, decision.decision_ms]), [
    [MERGE_ID, 900],
    [LINK_ID, 0],
    [SUPERSEDE_ID, 0]
  ]);
});

// ---------------------------------------------------------------- 规则 7

test("1.7 no request until every decide item is decided; only those are missing, links never block", () => {
  const session = freshSession();
  assert.deepEqual(buildDecisionRequest(session), { ok: false, missing: [MERGE_ID, SUPERSEDE_ID] });
  setDecision(session, SUPERSEDE_ID, "skip", 0);
  assert.deepEqual(buildDecisionRequest(session), { ok: false, missing: [MERGE_ID] });
  setDecision(session, MERGE_ID, "reject", 0);
  setDecision(session, SUPERSEDE_ID, "approve", 0);
  setDecision(session, MERGE_ID, null, 0); // 清空后又缺
  assert.deepEqual(buildDecisionRequest(session), { ok: false, missing: [MERGE_ID] });
  setDecision(session, MERGE_ID, "approve", 0);
  assert.equal(buildDecisionRequest(session).ok, true); // 一条互链都没勾也能提交
  // 只有互链：直接可以提交。
  assert.equal(buildDecisionRequest(linksSession()).ok, true);
});

test("1.7 a link's decision: ticked → approve; unticked after the list was opened → reject; list never opened → skip", () => {
  const ticked = linksSession();
  activateLinkList(ticked, 0);
  setLinkSelected(ticked, LINK_ID, true);
  const opened = buildDecisionRequest(ticked);
  assert.ok(opened.ok);
  assert.deepEqual(opened.request.decisions.map((decision) => [decision.item_id, decision.decision]), [
    [LINK_ID, "approve"],
    [LINK_EMPTY_ID, "reject"],
    [LINK_C_ID, "reject"]
  ]);

  const untouched = linksSession();
  const never = buildDecisionRequest(untouched);
  assert.ok(never.ok);
  assert.deepEqual(never.request.decisions.map((decision) => decision.decision), ["skip", "skip", "skip"]);
  // 每个待审条目各一条决定（后端要求）。
  assert.equal(never.request.decisions.length, untouched.items.length);

  // 打开过又收起：仍然算“看过”，没勾的记成拒绝。
  const collapsed = linksSession();
  activateLinkList(collapsed, 0);
  collapseLinkList(collapsed, 10);
  const afterCollapse = buildDecisionRequest(collapsed);
  assert.ok(afterCollapse.ok);
  assert.deepEqual(afterCollapse.request.decisions.map((decision) => decision.decision), ["reject", "reject", "reject"]);
});

test("1.7 draft_edited only for approve with a changed draft; reject and skip never carry it", () => {
  const session = freshSession();
  setDraft(session, MERGE_ID, "改过的合并稿");
  setDraft(session, LINK_ID, "改过的说明");
  setDecision(session, MERGE_ID, "approve", 0);
  activateLinkList(session, 0); // 打开过清单、没勾 → 拒绝
  setDecision(session, SUPERSEDE_ID, "approve", 0);
  pause(session, 0);
  const built = buildDecisionRequest(session);
  assert.ok(built.ok);
  assert.deepEqual(built.request, {
    reviewer: "human",
    decisions: [
      { item_id: MERGE_ID, decision: "approve", draft_edited: "改过的合并稿", decision_ms: 0 },
      { item_id: LINK_ID, decision: "reject", decision_ms: 0 },
      { item_id: SUPERSEDE_ID, decision: "approve", decision_ms: 0 }
    ]
  });

  // 清单没打开过 → 跳过，也不带。
  const skippedSession = freshSession();
  setDraft(skippedSession, LINK_ID, "改过的说明");
  decideAll(skippedSession, 0);
  const skipped = buildDecisionRequest(skippedSession);
  assert.ok(skipped.ok);
  assert.equal(skipped.request.decisions[1].decision, "skip");
  assert.ok(!("draft_edited" in skipped.request.decisions[1]));
});

test("1.7 a ticked link with a note carries draft_edited", () => {
  const session = freshSession();
  decideAll(session, 0);
  activateLinkList(session, 0);
  setLinkSelected(session, LINK_ID, true);
  setDraft(session, LINK_ID, "一个讲原理，一个讲实现");
  const built = buildDecisionRequest(session);
  assert.ok(built.ok);
  assert.deepEqual(built.request.decisions[1], {
    item_id: LINK_ID,
    decision: "approve",
    draft_edited: " —— 一个讲原理，一个讲实现",
    decision_ms: 0
  });
});

test("1.7 approving an unchanged draft (or one edited back to the original) sends no draft_edited", () => {
  const session = freshSession();
  setDraft(session, LINK_ID, "临时改一下");
  setDraft(session, LINK_ID, ` ${LINK_NOTE}\n`); // 改回原来的说明（首尾空白去掉后和初稿相同）
  decideAll(session, 0);
  setLinkSelected(session, LINK_ID, true);
  const built = buildDecisionRequest(session);
  assert.ok(built.ok);
  assert.equal(built.request.decisions[1].decision, "approve");
  for (const decision of built.request.decisions) {
    assert.ok(!("draft_edited" in decision), `${decision.item_id} must not carry draft_edited`);
  }
});

// ---------------------------------------------------------------- 汇总

test("summary counts: pairs, decide list, links, unchanged, failed, decided, ticked and what submitting does", () => {
  const items = [MERGE_ITEM, LINK_ITEM, SUPERSEDE_ITEM, SUPERSEDE_B_ITEM, LINK_EMPTY_ITEM, LINK_C_ITEM, RECORDED_ITEM, FAILED_1, FAILED_2];
  const session = createReviewSession(makeProposal(items));
  let summary = summarizeSession(session);
  assert.deepEqual(summary, {
    pairs: 9,
    decide: { total: 3, merge: 1, supersede: 2, other: 0, decided: 0 },
    links: { total: 3, selected: 0, listOpened: false },
    recorded: 1,
    failed: 2,
    afterSubmit: {
      write: 0, writeMerge: 0, writeSupersede: 0, writeLink: 0, writeOther: 0, noRepeat: 0, again: 0, linksUntouched: 3
    }
  });
  assert.equal(progressText(summary), "要决定的 3 条里已决定 0 条；互链勾选了 0 条。");
  assert.equal(missingText(summary), "还有 3 条没决定");
  assert.equal(afterSubmitText(summary), "提交后：不写入任何内容。互链清单你没有打开过，这 3 条这次不处理，下次分析还会再提。");

  setDecision(session, MERGE_ID, "approve", 0);
  setDecision(session, SUPERSEDE_ID, "approve", 0);
  setDecision(session, SUPERSEDE_B_ID, "skip", 0);
  activateLinkList(session, 0);
  setLinkSelected(session, LINK_C_ID, true);
  summary = summarizeSession(session);
  assert.deepEqual(summary.decide, { total: 3, merge: 1, supersede: 2, other: 0, decided: 3 });
  assert.deepEqual(summary.links, { total: 3, selected: 1, listOpened: true });
  assert.deepEqual(summary.afterSubmit, {
    write: 3, writeMerge: 1, writeSupersede: 1, writeLink: 1, writeOther: 0, noRepeat: 2, again: 1, linksUntouched: 0
  });
  assert.equal(progressText(summary), "要决定的 3 条里已决定 3 条；互链勾选了 1 条。");
  assert.equal(missingText(summary), null);
  assert.equal(afterSubmitText(summary), "提交后：写入 3 条（合并 1、取代 1、互链 1）；不再提 2 条；下次再提 1 条。");

  // 只有互链、什么都没勾。
  const links = linksSession();
  activateLinkList(links, 0);
  const onlyLinks = summarizeSession(links);
  assert.equal(progressText(onlyLinks), "互链勾选了 0 条。");
  assert.equal(missingText(onlyLinks), null);
  assert.equal(afterSubmitText(onlyLinks), "提交后：不写入任何内容；不再提 3 条。");
});

test("summary: the analysis result box drops the lines whose count is 0", () => {
  const full = summarizeSession(createReviewSession(makeProposal([
    MERGE_ITEM, LINK_ITEM, SUPERSEDE_ITEM, RECORDED_ITEM, FAILED_1, FAILED_2
  ])));
  assert.deepEqual(analysisResultLines(full), {
    intro: "模型把这篇笔记和库里的旧笔记比较了 6 对内容（一对 = 这篇笔记的一节 + 旧笔记的一节）：",
    lines: [
      "2 对建议合并或取代：要你逐条决定",
      "1 对建议加互链：可选，默认不写",
      "1 对不用动",
      "2 对有建议，但没法自动改（见最下面）"
    ],
    closing: "提交之前不会改任何笔记。"
  });
  const linksOnly = summarizeSession(linksSession());
  assert.deepEqual(analysisResultLines(linksOnly).lines, ["3 对建议加互链：可选，默认不写"]);
});

test("summary: the analysis job's counts add lines only when they are above 0", () => {
  assert.deepEqual(analysisCountLines({ sections_judged: 15, judge_failed_sections: 2, sections_over_limit: 3 }), {
    judged: "这篇笔记有 15 节参与了比较",
    notes: ["有 2 节这次没判成，再分析一次会重试", "有 3 节超过每篇上限，没有分析"]
  });
  assert.deepEqual(analysisCountLines({ sections_judged: 4, judge_failed_sections: 0 }), {
    judged: "这篇笔记有 4 节参与了比较",
    notes: []
  });
  assert.deepEqual(analysisCountLines({}), { judged: null, notes: [] });
  assert.deepEqual(analysisCountLines({ sections_judged: "15", sections_over_limit: null }), {
    judged: null,
    notes: []
  });
});

test("summary: links left out by the rules, one part per rule (in 对), zero parts dropped", () => {
  const all = {
    links_already_linked: 2,
    links_low_confidence: 9,
    links_diary: 1,
    links_same_old_note: 6,
    links_min_confidence_pct: 60
  };
  assert.deepEqual(linksFilteredByRules(all), {
    count: 18,
    text: "18 对建议过互链，按规则没有提：两篇之间已经有链接的 2 对；模型把握低于 0.60 的 9 对；日记之间的 1 对；"
      + "同一篇旧笔记只留一条，去掉 6 对"
  });
  assert.deepEqual(linksFilteredByRules({ ...all, links_already_linked: 0, links_diary: 0, links_min_confidence_pct: 55 }), {
    count: 15,
    text: "15 对建议过互链，按规则没有提：模型把握低于 0.55 的 9 对；同一篇旧笔记只留一条，去掉 6 对"
  });
  assert.deepEqual(linksFilteredByRules({ links_low_confidence: 3 }), {
    count: 3,
    text: "3 对建议过互链，按规则没有提：模型把握低于门槛的 3 对"
  });
  assert.equal(
    linksFilteredByRules({ links_already_linked: 0, links_low_confidence: 0, links_diary: 0, links_same_old_note: 0, links_min_confidence_pct: 60 }),
    null
  );
  assert.equal(linksFilteredByRules({ sections_judged: 15 }), null);
  assert.equal(linksFilteredByRules(null), null);
});

test("summary: the total compared equals the items plus the links left out by the rules, and the lines add up to it", () => {
  // 要决定 2、互链 1、不动 1、没法自动改 2：提案里 6 条。
  const summary = summarizeSession(createReviewSession(makeProposal([
    MERGE_ITEM, LINK_ITEM, SUPERSEDE_ITEM, RECORDED_ITEM, FAILED_1, FAILED_2
  ])));
  const sumOfLines = (lines: string[]) => lines.reduce((total, line) => total + Number(/^(\d+) 对/.exec(line)?.[1] ?? NaN), 0);

  // 有规则计数：6 + 18 = 24，“建议过互链，按规则没有提”放在“不用动”后面。
  const ruled = analysisResultLines(summary, linksFilteredByRules({
    links_already_linked: 2, links_low_confidence: 9, links_diary: 1, links_same_old_note: 6, links_min_confidence_pct: 60
  }));
  assert.equal(ruled.intro, "模型把这篇笔记和库里的旧笔记比较了 24 对内容（一对 = 这篇笔记的一节 + 旧笔记的一节）：");
  assert.deepEqual(ruled.lines, [
    "2 对建议合并或取代：要你逐条决定",
    "1 对建议加互链：可选，默认不写",
    "1 对不用动",
    "18 对建议过互链，按规则没有提：两篇之间已经有链接的 2 对；模型把握低于 0.60 的 9 对；日记之间的 1 对；"
      + "同一篇旧笔记只留一条，去掉 6 对",
    "2 对有建议，但没法自动改（见最下面）"
  ]);
  assert.equal(sumOfLines(ruled.lines), 24);

  // 任务里没有规则计数（旧数据）：总数就是条目数，没有那一行。
  const old = analysisResultLines(summary, linksFilteredByRules({ sections_judged: 2, items_pending: 3 }));
  assert.match(old.intro, /比较了 6 对内容/);
  assert.equal(old.lines.length, 4);
  assert.equal(sumOfLines(old.lines), 6);

  // 任务取不到：一样。
  const missing = analysisResultLines(summary, linksFilteredByRules(null));
  assert.deepEqual(missing, old);
  assert.deepEqual(analysisResultLines(summary), old);
});

// ---------------------------------------------------------------- 名字和标题

test("names: note name drops the folders and .md; section name is the last heading or 开头部分", () => {
  assert.equal(noteName("技术笔记/分布式系统/Raft 日志复制与快照.md"), "Raft 日志复制与快照");
  assert.equal(noteName("根目录笔记.md"), "根目录笔记");
  assert.equal(noteName("资料/v1.2 说明.MD"), "v1.2 说明");
  assert.equal(noteFolder("技术笔记/分布式系统/Raft 日志复制与快照.md"), "技术笔记/分布式系统");
  assert.equal(noteFolder("根目录笔记.md"), "");
  assert.equal(sectionName(section(OLD_A, "旧笔记甲 > 日志复制 > 冲突时怎么回退", "")), "冲突时怎么回退");
  assert.equal(sectionName(section(OLD_A, null, "")), "开头部分");
  assert.equal(sectionName(section(OLD_A, "", "")), "开头部分");
  assert.equal(headingTrail(section(OLD_A, "旧笔记甲 > 日志复制 > 冲突时怎么回退", "")), "旧笔记甲 › 日志复制 › 冲突时怎么回退");
  assert.equal(headingTrail(section(OLD_A, null, "")), "开头部分");
  assert.equal(pairTitle(LINK_ITEM), "〈结论〉→《旧笔记乙》〈开头部分〉");
  assert.equal(itemHeadline(MERGE_ITEM), "把〈结论〉合并到《旧笔记甲》的〈小节〉");
  assert.equal(itemHeadline(SUPERSEDE_ITEM), "用〈结论〉取代《旧笔记甲》的〈小节〉");
  assert.deepEqual(approvalEffect(MERGE_ITEM), [
    "《旧笔记甲》的〈小节〉：正文整段换成下面的合并稿。",
    "这篇笔记的〈结论〉：标题下加一行“已合并到……”的标记，原文保留。"
  ]);
  assert.deepEqual(approvalEffect(SUPERSEDE_ITEM), [
    "《旧笔记甲》的〈小节〉：标题下加一行“已被……取代”的标记，原文保留。",
    "这篇笔记不改。"
  ]);
  assert.equal(relationLabel("merge"), "合并");
  assert.equal(relationLabel("supersede"), "取代");
  assert.equal(relationLabel("link"), "互链");
  assert.equal(relationLabel("none"), "不用动");
});

test("names: “这一组包含 N 个小标题” counts heading lines, not # inside code blocks", () => {
  const grouped = [
    "## 快照",
    "正文",
    "### 什么时候打",
    "```bash",
    "# 这是注释，不是标题",
    "## 也不是",
    "```",
    "~~~~",
    "# 波浪线围栏里的也不算",
    "~~~",
    "还在围栏里",
    "~~~~",
    "### 怎么发",
    "#没有空格的不是标题",
    "    # 缩进四格的是代码，不是标题"
  ].join("\n");
  assert.equal(countHeadingLines(grouped), 3);
  assert.equal(subheadingNote(section(OLD_A, "甲 > 快照", grouped)), "这一组包含 3 个小标题");
  assert.equal(subheadingNote(section(OLD_A, "甲 > 结论", "## 结论\n\n只有一个标题。")), null);
  assert.equal(subheadingNote(section(OLD_A, null, "没有标题的开头部分")), null);
  assert.equal(countHeadingLines("# 一\r\n## 二\r#\n"), 3);
});

// ---------------------------------------------------------------- 规则 8

test("1.8 describeItem explains statuses and known details", () => {
  assert.equal(
    describeItem("stale", "old_note_changed"),
    "没有写入：旧笔记在审阅期间被改过。需要的话重新分析。"
  );
  assert.equal(
    describeItem("stale", "new_note_changed"),
    "没有写入：这篇笔记在审阅期间被改过。需要的话重新分析。"
  );
  assert.equal(
    describeItem("failed", "overlap"),
    "没有写入：它要改的行和前面批准的另一条重叠。"
  );
  assert.equal(
    describeItem("failed", "invalid_op:draft_link_multiline"),
    "没有写入：改动没有通过后端的检查（draft_link_multiline）。"
  );
  assert.equal(
    describeItem("failed", "step_failed:anchor_mismatch"),
    "没有写入：写进笔记时出错：要定位的那一行和分析时不一样了。"
  );
  assert.equal(describeItem("failed", "step_failed"), "没有写入：写进笔记时出错。");
  assert.equal(
    describeItem("stale", "step_stale"),
    "没有写入：写进去之前笔记又被改过。需要的话重新分析。"
  );
  assert.equal(
    describeItem("failed", "op_skipped"),
    "没有写入：它在另一篇笔记里的那一半没写成，所以这一半也没写。"
  );
  assert.equal(
    describeItem("partial", "partial:step_stale"),
    "只写进去一部分；其余没写，因为写进去之前笔记又被改过。"
    + "需要的话重新分析。"
  );
  assert.equal(describeItem("applied", null), "已写入。");
  assert.equal(describeItem("rejected"), "已拒绝；两节内容不变就不再提。");
  assert.equal(describeItem("skipped", ""), "这次没处理；下次分析这篇笔记时还会再提。");
  assert.equal(describeItem("approved", null), "已批准，等着写入。");
});

test("1.8 the status codes of the B.4 table in Chinese", () => {
  assert.equal(describeItem("rejected"), "已拒绝；两节内容不变就不再提。");
  assert.equal(describeItem("skipped"), "这次没处理；下次分析这篇笔记时还会再提。");
  assert.equal(describeItem("applied"), "已写入。");
  assert.equal(describeItem("partial"), "只写进去一部分。");
  assert.equal(describeItem("stale"), "没有写入：分析之后笔记被改过。需要的话重新分析。");
  const fragment = (detail: string) => describeItem("failed", detail);
  assert.equal(fragment("new_note_changed"), "没有写入：这篇笔记在审阅期间被改过。需要的话重新分析。");
  assert.equal(fragment("old_note_changed"), "没有写入：旧笔记在审阅期间被改过。需要的话重新分析。");
  assert.equal(fragment("overlap"), "没有写入：它要改的行和前面批准的另一条重叠。");
  assert.equal(fragment("op_skipped"), "没有写入：它在另一篇笔记里的那一半没写成，所以这一半也没写。");
  assert.equal(fragment("locate_failed:new"), "没有写入：在这篇笔记里找不到这一节的位置。");
  assert.equal(fragment("locate_failed:old"), "没有写入：在旧笔记里找不到这一节的位置。");
  assert.equal(fragment("empty_old_section"), "没有写入：旧的那一节只有标题没有正文，没有可以合并进去的地方。");
  assert.equal(fragment("no_safe_position"), "没有写入：没有安全的位置可写（在属性区或代码块里）。");
  assert.equal(fragment("unlinkable_path"), "没有写入：笔记路径里有会破坏链接的字符（# | ^ [ ]）。");
  assert.equal(fragment("same_note"), "没有写入：两节在同一篇笔记里。");
  assert.equal(fragment("note_missing"), "没有写入：有一篇笔记读不出来。");
  // 非失败的状态带上细节时：状态那句加括号。
  assert.equal(describeItem("rejected", "overlap"), "已拒绝；两节内容不变就不再提（它要改的行和前面批准的另一条重叠）。");
});

test("1.8 describeItem shows unknown details verbatim", () => {
  assert.equal(describeItem("failed", "something_new"), "没有写入：something_new");
  assert.equal(describeItem("partial", "partial:mystery"), "只写进去一部分：partial:mystery");
  assert.equal(
    describeItem("failed", "step_failed:new_code"),
    "没有写入：写进笔记时出错（new_code）。"
  );
  assert.equal(describeItem("applied", "odd"), "已写入：odd");
});

test("1.8 summarizeOutcome lists decide items and ticked links one by one, with the response's statuses", () => {
  const proposal = makeProposal([SUPERSEDE_ITEM, MERGE_ITEM, LINK_ITEM, RECORDED_ITEM, FAILED_1]);
  const views: ItemStatusView[] = [
    { item_id: MERGE_ID, status: "approved", status_detail: null },
    { item_id: LINK_ID, status: "stale", status_detail: "old_note_changed" },
    { item_id: SUPERSEDE_ID, status: "skipped", status_detail: null },
    { item_id: RECORDED_ITEM.item_id, status: "recorded", status_detail: null }
  ];
  const outcome = summarizeOutcome(proposal, views);
  assert.deepEqual(outcome.lines.map((line) => [line.item_id, line.status]), [
    [MERGE_ID, "approved"],
    [LINK_ID, "stale"],
    [SUPERSEDE_ID, "skipped"]
  ]);
  assert.equal(outcome.lines[1].title, "〈结论〉→《旧笔记乙》〈开头部分〉");
  assert.equal(outcome.lines[1].text, describeItem("stale", "old_note_changed"));
  assert.deepEqual(outcome.notWritten.map((line) => line.item_id), [LINK_ID]);
  assert.deepEqual(outcome.waiting.map((line) => line.item_id), [MERGE_ID]);
  assert.deepEqual(outcome.declined.map((line) => line.item_id), [SUPERSEDE_ID]);
  assert.equal(outcome.unselectedLinks, null);
  // 不给 views 时用提案里的状态。
  assert.deepEqual(summarizeOutcome(proposal).lines.map((line) => line.status), ["pending", "pending", "pending"]);
  assert.equal(countPendingItems(proposal), 3);
});

test("1.8 summarizeOutcome folds unticked links into one line and counts every outcome", () => {
  const proposal = makeProposal([MERGE_ITEM, LINK_ITEM, SUPERSEDE_ITEM, SUPERSEDE_B_ITEM, LINK_EMPTY_ITEM, LINK_C_ITEM, RECORDED_ITEM]);
  const statuses: ItemStatusView[] = [
    { item_id: MERGE_ID, status: "applied", status_detail: null },
    { item_id: LINK_ID, status: "applied", status_detail: null },
    { item_id: SUPERSEDE_ID, status: "failed", status_detail: "step_failed:anchor_mismatch" },
    { item_id: SUPERSEDE_B_ID, status: "rejected", status_detail: null },
    { item_id: LINK_EMPTY_ID, status: "rejected", status_detail: null },
    { item_id: LINK_C_ID, status: "rejected", status_detail: null }
  ];
  const outcome = summarizeOutcome(proposal, statuses);
  assert.deepEqual(outcome.lines.map((line) => line.item_id), [MERGE_ID, LINK_ID, SUPERSEDE_ID, SUPERSEDE_B_ID]);
  assert.deepEqual(outcome.written.map((line) => line.item_id), [MERGE_ID, LINK_ID]);
  assert.deepEqual(outcome.unselectedLinks, { count: 2, text: "互链清单里没勾的 2 条：已记为不要，两节内容不变就不再提。" });
  assert.deepEqual(outcome.counts, { written: 2, notWritten: 1, noRepeat: 3, again: 0, waiting: 0 });
  assert.equal(outcomeCountsText(outcome.counts), "写入 2 条；没写成 1 条；不再提 3 条；下次再提 0 条");
  assert.equal(describeProposalOutcome("partial", outcome.counts), "有 1 条没写成，原因见下面。");

  const skipped = summarizeOutcome(proposal, statuses.map((view) => (
    view.item_id === LINK_EMPTY_ID || view.item_id === LINK_C_ID ? { ...view, status: "skipped" as const } : view
  )));
  assert.equal(skipped.unselectedLinks?.text, "互链清单里没勾的 2 条：这次没处理，下次分析还会再提。");
  const mixed = summarizeOutcome(proposal, statuses.map((view) => (
    view.item_id === LINK_C_ID ? { ...view, status: "skipped" as const } : view
  )));
  assert.equal(mixed.unselectedLinks?.text, "互链清单里没勾的 2 条：1 条已记为不要，1 条这次没处理。");
});

test("1.8 the proposal's state in one sentence, never the raw status", () => {
  const counts = { written: 0, notWritten: 0, noRepeat: 0, again: 0, waiting: 0 };
  assert.equal(describeProposalOutcome("executing", { ...counts, waiting: 2 }), "还没写完，可以点“继续写入”。");
  assert.equal(describeProposalOutcome("done", { ...counts, written: 3 }), "全部写完。");
  assert.equal(describeProposalOutcome("done", { ...counts, noRepeat: 3 }), "已提交，这次没有要写入的内容。");
  assert.equal(describeProposalOutcome("stale", { ...counts, notWritten: 2, written: 1 }), "有 2 条没写成，原因见下面。");
  assert.equal(
    outcomeCountsText({ written: 1, notWritten: 0, noRepeat: 0, again: 2, waiting: 3 }),
    "写入 1 条；没写成 0 条；不再提 0 条；下次再提 2 条；还没写 3 条"
  );
});

test("W13: linksNotSelected gives the line only when something was left out", () => {
  assert.deepEqual(linksNotSelected({ links_not_selected: 4 }), {
    count: 4,
    text: "4 对过了规则，整篇再挑一遍时没有留下：只是同主题，或说不出点过去能得到什么"
  });
  assert.equal(linksNotSelected({ links_not_selected: 0 }), null);
  assert.equal(linksNotSelected({ sections_judged: 3 }), null);
  assert.equal(linksNotSelected({ links_not_selected: "4" }), null);
  assert.equal(linksNotSelected(null), null);
});

test("W13: the total includes the pairs left out by the selection, and the lines still add up", () => {
  const summary = summarizeSession(createReviewSession(makeProposal([
    MERGE_ITEM, LINK_ITEM, SUPERSEDE_ITEM, RECORDED_ITEM, FAILED_1, FAILED_2
  ])));
  const sumOfLines = (lines: string[]) => lines.reduce((total, line) => total + Number(/^(\d+) 对/.exec(line)?.[1] ?? NaN), 0);
  const counts = {
    links_already_linked: 2, links_low_confidence: 9, links_diary: 1, links_same_old_note: 6, links_min_confidence_pct: 60,
    links_select_on: 1, links_select_input: 5, links_not_selected: 4
  };
  const result = analysisResultLines(summary, linksFilteredByRules(counts), linksNotSelected(counts));
  // 6 + 18 + 4 = 28
  assert.equal(result.intro, "模型把这篇笔记和库里的旧笔记比较了 28 对内容（一对 = 这篇笔记的一节 + 旧笔记的一节）：");
  assert.equal(result.lines[4], "4 对过了规则，整篇再挑一遍时没有留下：只是同主题，或说不出点过去能得到什么");
  assert.equal(sumOfLines(result.lines), 28);
  // 没有取舍计数：和原来一样。
  const without = analysisResultLines(summary, null, null);
  assert.equal(sumOfLines(without.lines), 6);
});

test("W13: a failed selection adds a note, a successful one does not", () => {
  assert.deepEqual(analysisCountLines({ links_select_on: 1, links_select_failed: 1 }).notes, [
    "这次没能把互链再挑一遍，下面的互链是按规则留下的"
  ]);
  assert.deepEqual(analysisCountLines({ links_select_on: 1, links_select_failed: 0 }).notes, []);
  assert.deepEqual(analysisCountLines({ sections_judged: 2 }).notes, []);
});

test("W13: linksWereSelected needs the switch on and no failure", () => {
  assert.equal(linksWereSelected({ links_select_on: 1, links_select_failed: 0 }), true);
  assert.equal(linksWereSelected({ links_select_on: 1, links_select_failed: 1 }), false);
  assert.equal(linksWereSelected({ links_select_on: 0, links_select_failed: 0 }), false);
  assert.equal(linksWereSelected({ sections_judged: 2 }), false);
  assert.equal(linksWereSelected(null), false);
});
