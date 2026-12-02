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
  buildDecisionRequest,
  countPendingItems,
  createReviewSession,
  describeItem,
  draftInputText,
  formatCompileFailures,
  pause,
  previewOps,
  resume,
  setDecision,
  setDraft,
  summarizeOutcome,
  type ReviewSession
} from "./reviewModel.ts";

// 提案、笔记、章节全是编造的。规则编号指 W7 卡“任务方案”第 1 节。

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

function entry(session: ReviewSession, itemId: string) {
  const found = session.items.find((candidate) => candidate.item.item_id === itemId);
  assert.ok(found, `missing ${itemId}`);
  return found;
}

function decideAll(session: ReviewSession, now: number): void {
  setDecision(session, MERGE_ID, "approve", now);
  setDecision(session, LINK_ID, "reject", now);
  setDecision(session, SUPERSEDE_ID, "skip", now);
}

// ---------------------------------------------------------------- 规则 1

test("1.1 pending items follow the backend ordinal, not risk or confidence", () => {
  const session = freshSession();
  // 按风险排会是 merge、supersede、link；按把握排 link 在最前。都不是。
  assert.deepEqual(session.items.map((item) => item.item.item_id), [MERGE_ID, LINK_ID, SUPERSEDE_ID]);
  assert.ok(session.items.every((item) => item.decision === null && item.elapsedMs === 0));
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
    "3 items could not be turned into a change and cannot be approved: "
    + "the old section could not be found in its note ×2; "
    + "there is no safe place to write (front matter or code block) ×1."
  );
  const clean = createReviewSession(makeProposal([MERGE_ITEM]));
  assert.equal(formatCompileFailures(clean.compileFailures), null);
});

test("1.1 a compile failure with an unknown detail is summarized verbatim", () => {
  const odd = baseItem(9, { status: "failed", status_detail: "brand_new_reason" });
  const session = createReviewSession(makeProposal([MERGE_ITEM, odd]));
  assert.equal(
    formatCompileFailures(session.compileFailures),
    "1 item could not be turned into a change and cannot be approved: brand_new_reason ×1."
  );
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
  setDecision(session, LINK_ID, "approve", 0);
  assert.equal(entry(session, LINK_ID).decision, "approve");
  setDecision(session, LINK_ID, "skip", 0);
  assert.equal(entry(session, LINK_ID).decision, "skip");
  setDecision(session, LINK_ID, null, 0);
  assert.equal(entry(session, LINK_ID).decision, null);
});

test("1.2 setDecision refuses items that are not pending in this proposal", () => {
  const session = freshSession();
  assert.throws(() => setDecision(session, RECORDED_ITEM.item_id, "approve", 0), /not a pending item/);
  assert.throws(() => setDecision(session, FAILED_1.item_id, "approve", 0), /not a pending item/);
  assert.throws(() => setDecision(session, "nope", "reject", 0), /not a pending item/);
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
  assert.equal(LINK_NOTE_PREFIX, " \u2014\u2014 ");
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
  setDecision(session, LINK_EMPTY_ID, "approve", 0);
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
  setDecision(session, LINK_ID, "approve", 0);
  const built = buildDecisionRequest(session);
  assert.ok(built.ok);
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
  assert.equal(preview[0].ops[0].placement, "Inserted after the line “乙的正文。”.");

  const merge = previewOps(MERGE_ITEM, MERGE_DRAFT);
  assert.equal(
    merge[0].ops[0].text,
    `> [!info] 已并入 [[新笔记#结论]] 的内容 %%ks:op_a00000000001%%\n\n${MERGE_DRAFT}`
  );
  assert.equal(
    merge[0].ops[0].placement,
    "Replaces the lines from “旧的正文。” to “旧的第二行。”; system marker lines already in that range are kept."
  );
  assert.equal(merge[1].ops[0].text, MERGE_ITEM.ops[1].text);
});

test("1.5 an empty link note previews as the bare link with no stray dash", () => {
  const session = createReviewSession(makeProposal([LINK_EMPTY_ITEM]));
  const preview = previewOps(LINK_EMPTY_ITEM, entry(session, LINK_EMPTY_ID).draft);
  assert.equal(preview[0].ops[0].text, "> [!info] 相关：[[新笔记#结论]] %%ks:op_d00000000001%%");
  assert.ok(!preview[0].ops[0].text.includes("\u2014"));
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
  assert.equal(supersede[0].ops[0].placement, "Inserted at the top of the note.");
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
});

test("1.6 at most one item is timed: activating another stops the first", () => {
  const session = freshSession();
  activate(session, MERGE_ID, 0);
  activate(session, MERGE_ID, 500); // 已经在计它：不重置
  activate(session, LINK_ID, 2000);
  activate(session, SUPERSEDE_ID, 2600);
  pause(session, 3000);
  assert.equal(session.activeItemId, SUPERSEDE_ID);
  assert.deepEqual(session.items.map((item) => item.elapsedMs), [2000, 600, 400]);
});

test("1.6 deciding stops the clock; re-opening the item keeps accumulating", () => {
  const session = freshSession();
  activate(session, LINK_ID, 0);
  setDecision(session, LINK_ID, "approve", 1000);
  assert.equal(session.activeItemId, null);
  pause(session, 5000);
  resume(session, 6000); // 停了表的条目不会因为面板回来而接着计
  assert.equal(entry(session, LINK_ID).elapsedMs, 1000);
  activate(session, LINK_ID, 20_000); // 再点开改稿
  setDraft(session, LINK_ID, "改过的说明");
  setDecision(session, LINK_ID, "approve", 20_700);
  assert.equal(entry(session, LINK_ID).elapsedMs, 1700);
});

test("1.6 clearing a decision does not stop the clock; deciding a non-active item leaves the clock alone", () => {
  const session = freshSession();
  activate(session, MERGE_ID, 0);
  setDecision(session, LINK_ID, "reject", 100); // 不是正在看的条目
  assert.equal(session.activeItemId, MERGE_ID);
  setDecision(session, MERGE_ID, null, 200);
  assert.equal(session.activeItemId, MERGE_ID);
  assert.equal(session.runningSince, 0);
  pause(session, 900);
  assert.equal(entry(session, MERGE_ID).elapsedMs, 900);
  assert.equal(entry(session, LINK_ID).elapsedMs, 0);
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
});

test("1.6 an item never opened is 0 ms; decision_ms is rounded; time running backwards counts as 0", () => {
  const session = freshSession();
  activate(session, MERGE_ID, 0.25);
  setDecision(session, MERGE_ID, "approve", 1000.75); // 1000.5 → 1001
  activate(session, LINK_ID, 5000);
  setDecision(session, LINK_ID, "reject", 4000); // 时钟倒退
  setDecision(session, SUPERSEDE_ID, "skip", 6000); // 从没点开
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

// ---------------------------------------------------------------- 规则 7

test("1.7 no request until every pending item is decided; the missing ones are listed", () => {
  const session = freshSession();
  assert.deepEqual(buildDecisionRequest(session), { ok: false, missing: [MERGE_ID, LINK_ID, SUPERSEDE_ID] });
  setDecision(session, LINK_ID, "skip", 0);
  assert.deepEqual(buildDecisionRequest(session), { ok: false, missing: [MERGE_ID, SUPERSEDE_ID] });
  setDecision(session, MERGE_ID, "reject", 0);
  setDecision(session, SUPERSEDE_ID, "approve", 0);
  setDecision(session, MERGE_ID, null, 0); // 清空后又缺
  assert.deepEqual(buildDecisionRequest(session), { ok: false, missing: [MERGE_ID] });
});

test("1.7 draft_edited only for approve with a changed draft; reject and skip never carry it", () => {
  const session = freshSession();
  setDraft(session, MERGE_ID, "改过的合并稿");
  setDraft(session, LINK_ID, "改过的说明");
  setDecision(session, MERGE_ID, "approve", 0);
  setDecision(session, LINK_ID, "reject", 0);
  setDecision(session, SUPERSEDE_ID, "approve", 0);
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

  setDecision(session, LINK_ID, "skip", 0);
  const skipped = buildDecisionRequest(session);
  assert.ok(skipped.ok);
  assert.ok(!("draft_edited" in skipped.request.decisions[1]));
});

test("1.7 approving an unchanged draft (or one edited back to the original) sends no draft_edited", () => {
  const session = freshSession();
  setDraft(session, LINK_ID, "临时改一下");
  setDraft(session, LINK_ID, ` ${LINK_NOTE}\n`); // 改回原来的说明（首尾空白去掉后和初稿相同）
  decideAll(session, 0);
  setDecision(session, LINK_ID, "approve", 0);
  const built = buildDecisionRequest(session);
  assert.ok(built.ok);
  for (const decision of built.request.decisions) {
    assert.ok(!("draft_edited" in decision), `${decision.item_id} must not carry draft_edited`);
  }
});

// ---------------------------------------------------------------- 规则 8

test("1.8 describeItem explains statuses and known details", () => {
  assert.equal(
    describeItem("stale", "old_note_changed"),
    "Not written: the old note was edited during review. Re-analyze if it is still needed."
  );
  assert.equal(
    describeItem("stale", "new_note_changed"),
    "Not written: the new note was edited during review. Re-analyze if it is still needed."
  );
  assert.equal(
    describeItem("failed", "overlap"),
    "Not written: it touches the same lines as an earlier approved item."
  );
  assert.equal(
    describeItem("failed", "invalid_op:draft_link_multiline"),
    "Not written: the change did not pass the backend checks (draft_link_multiline)."
  );
  assert.equal(
    describeItem("failed", "step_failed:anchor_mismatch"),
    "Not written: writing to the note failed: the target line no longer matches."
  );
  assert.equal(describeItem("failed", "step_failed"), "Not written: writing to the note failed.");
  assert.equal(
    describeItem("stale", "step_stale"),
    "Not written: the note changed before it could be written. Re-analyze if it is still needed."
  );
  assert.equal(
    describeItem("failed", "op_skipped"),
    "Not written: its other half (in the other note) was not written, so this half was skipped."
  );
  assert.equal(
    describeItem("partial", "partial:step_stale"),
    "Only partly written; the rest was not because the note changed before it could be written. "
    + "Re-analyze if it is still needed."
  );
  assert.equal(describeItem("applied", null), "Written to the notes.");
  assert.equal(describeItem("rejected"), "Rejected; the same suggestion will not be proposed again.");
  assert.equal(describeItem("skipped", ""), "Skipped; it can come up again the next time this note is analyzed.");
  assert.equal(describeItem("approved", null), "Approved; waiting to be written.");
});

test("1.8 describeItem shows unknown details verbatim", () => {
  assert.equal(describeItem("failed", "something_new"), "Not written: something_new");
  assert.equal(describeItem("partial", "partial:mystery"), "Partly written: partial:mystery");
  assert.equal(
    describeItem("failed", "step_failed:new_code"),
    "Not written: writing to the note failed (new_code)."
  );
  assert.equal(describeItem("applied", "odd"), "Written: odd");
});

test("1.8 summarizeOutcome lists reviewed items with the response's statuses", () => {
  const proposal = makeProposal([SUPERSEDE_ITEM, MERGE_ITEM, LINK_ITEM, RECORDED_ITEM, FAILED_1]);
  const views: ItemStatusView[] = [
    { item_id: MERGE_ID, status: "approved", status_detail: null },
    { item_id: LINK_ID, status: "stale", status_detail: "old_note_changed" },
    { item_id: SUPERSEDE_ID, status: "skipped", status_detail: null },
    { item_id: RECORDED_ITEM.item_id, status: "recorded", status_detail: null }
  ];
  const lines = summarizeOutcome(proposal, views);
  assert.deepEqual(lines.map((line) => [line.item_id, line.status]), [
    [MERGE_ID, "approved"],
    [LINK_ID, "stale"],
    [SUPERSEDE_ID, "skipped"]
  ]);
  assert.equal(lines[1].title, `${NEW_PATH} › 新笔记 > 结论 → ${OLD_B}`);
  assert.equal(lines[1].text, describeItem("stale", "old_note_changed"));
  // 不给 views 时用提案里的状态。
  assert.deepEqual(summarizeOutcome(proposal).map((line) => line.status), ["pending", "pending", "pending"]);
  assert.equal(countPendingItems(proposal), 3);
});
