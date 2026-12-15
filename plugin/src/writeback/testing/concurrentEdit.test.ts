import assert from "node:assert/strict";
import test from "node:test";

import { OP_ID_PATTERN, fingerprint, markerToken, normalizedPhysicalLines } from "../fingerprint.ts";
import type { WritebackOp, WritebackStep } from "../relationContracts.ts";
import { executeStepOnText } from "../stepExecutor.ts";
import {
  EDIT_CELLS,
  U1_SUFFIX,
  U2_LINE,
  applyEdit,
  buildEditPlan,
  cellTitle,
  checkEditFingerprint,
  checkEditInvariants,
  describeFirstOp,
  dropForeignMarkerLines,
  editToken,
  foreignMarkerLine,
  foreignOpId,
  invariantsFor,
  summarySentence,
  tallyEdits,
  totalTally,
  type EditExpected,
  type EditKind,
  type AckedStep,
  type EditObserved,
  type EditRunOutcome
} from "./concurrentEdit.ts";
import { countOccurrences } from "./faultInjection.ts";

// E7 并发编辑注入的纯函数：注入计划、四种编辑落在哪、K1–K6 的核对、计数和总数那句话。笔记全是编造的。

// ---------------------------------------------------------------- 注入计划

test("plan covers every step with four edits at two moments, in a fixed order", () => {
  const plan = buildEditPlan([
    { name: "a", stepCount: 3 },
    { name: "b", stepCount: 1 }
  ]);
  assert.equal(plan.length, (3 + 1) * 4 * 2);
  assert.deepEqual(
    plan.slice(0, 9).map((run) => `${run.fixture}:${run.stepIndex}:${run.edit}${run.moment}`),
    ["a:0:U1T1", "a:0:U1T2", "a:0:U2T1", "a:0:U2T2", "a:0:U3T1", "a:0:U3T2", "a:0:U4T1", "a:0:U4T2", "a:1:U1T1"]
  );
  for (const [fixture, steps] of [["a", 3], ["b", 1]] as const) {
    for (let stepIndex = 0; stepIndex < steps; stepIndex += 1) {
      const cells = plan
        .filter((run) => run.fixture === fixture && run.stepIndex === stepIndex)
        .map((run) => `${run.edit}${run.moment}`);
      assert.deepEqual(cells, [...EDIT_CELLS]);
    }
  }
  assert.deepEqual(buildEditPlan([{ name: "a", stepCount: 3 }, { name: "b", stepCount: 1 }]), plan);
  assert.equal(cellTitle("U3T2"), "U3·T2");
});

test("quick plan only injects at the first and the last step; bad fixtures are rejected", () => {
  const plan = buildEditPlan([{ name: "a", stepCount: 5 }], { quick: true });
  assert.deepEqual([...new Set(plan.map((run) => run.stepIndex))], [0, 4]);
  assert.equal(plan.length, 16);
  assert.throws(() => buildEditPlan([{ name: "a", stepCount: 0 }]));
  assert.throws(() => buildEditPlan([{ name: "a", stepCount: 1 }, { name: "a", stepCount: 2 }]));
});

test("every run gets its own token", () => {
  const plan = buildEditPlan([{ name: "a", stepCount: 2 }, { name: "b", stepCount: 3 }]);
  const tokens = plan.map(editToken);
  assert.equal(new Set(tokens).size, plan.length);
  assert.equal(editToken({ fixture: "demo", stepIndex: 0, edit: "U2", moment: "T1" }), "ce-demo-s1-U2-T1");
});

// ---------------------------------------------------------------- 编辑落在哪

const NOTE_PATH = "流程/发布.md";
const NOTE = "# 发布\n\n## 发布检查\n\n发布前先跑冒烟测试。\n确认监控没有告警。\n\n## 回滚\n\n回滚按手册执行。\n";
// 逻辑行：1 # 发布｜2 ## 发布检查｜3 发布前先跑冒烟测试。｜4 确认监控没有告警。｜5 ## 回滚｜6 回滚按手册执行。
const OP_MERGE = "op_aaaaaaaaaaa1";
const OP_LINK = "op_bbbbbbbbbbb2";
const OP_TOP = "op_ccccccccccc3";
const TOKEN = "ce-test-s1-U1-T1";

function op(fields: Partial<WritebackOp> & Pick<WritebackOp, "op_id" | "kind" | "primitive" | "line" | "line_text" | "text">): WritebackOp {
  return { item_id: "p_i000", note_path: NOTE_PATH, end_line: null, end_text: null, status: "planned", ...fields };
}

function mergeOp(line: number, lineText: string, endLine: number, endText: string): WritebackOp {
  return op({
    op_id: OP_MERGE,
    kind: "merge_body",
    primitive: "replace_lines",
    line,
    line_text: lineText,
    end_line: endLine,
    end_text: endText,
    text: `> [!info] 已并入 [[收件箱/新]] 的内容 ${markerToken(OP_MERGE)}\n\n## 合并后的小节\n\n合并后的正文。`
  });
}

function linkOp(opId: string, line: number, lineText: string): WritebackOp {
  return op({
    op_id: opId,
    kind: "link",
    primitive: "insert_after",
    line,
    line_text: lineText,
    text: `> [!info] 相关：[[收件箱/新]] ${markerToken(opId)}`
  });
}

function stepOf(text: string, ...ops: WritebackOp[]): WritebackStep {
  return { step_id: "step_000000000001", proposal_id: "p", seq: 0, note_path: NOTE_PATH, base_fingerprint: fingerprint(text), ops };
}

const REPLACE3 = (): WritebackStep => stepOf(NOTE, mergeOp(2, "## 发布检查", 4, "确认监控没有告警。"));
const REPLACE2 = (): WritebackStep => stepOf(NOTE, mergeOp(5, "## 回滚", 6, "回滚按手册执行。"));
const INSERT = (): WritebackStep => stepOf(NOTE, linkOp(OP_LINK, 4, "确认监控没有告警。"));
const INSERT_TOP = (): WritebackStep => stepOf(NOTE, linkOp(OP_TOP, 0, ""));

function edited(step: WritebackStep, edit: EditKind, text = NOTE, injected?: string): { text: string; where: string; injectedLine: string | null } {
  const result = applyEdit(text, step, edit, TOKEN, injected);
  assert.ok(result.ok, result.ok ? "" : result.reason);
  return result;
}

test("U1 edits the middle line of a 3+ line range, the first line of a shorter range, or the anchor line", () => {
  const suffix = `${U1_SUFFIX}[${TOKEN}]`;
  assert.equal(edited(REPLACE3(), "U1").text, NOTE.replace("发布前先跑冒烟测试。", `发布前先跑冒烟测试。${suffix}`));
  assert.equal(edited(REPLACE2(), "U1").text, NOTE.replace("## 回滚", `## 回滚${suffix}`));
  assert.equal(edited(INSERT(), "U1").text, NOTE.replace("确认监控没有告警。", `确认监控没有告警。${suffix}`));
  assert.equal(edited(INSERT_TOP(), "U1").text, NOTE.replace("# 发布", `# 发布${suffix}`));
  // 4 行的范围取第 2 行（line + floor((4 - 1) / 2)）。
  const four = stepOf(NOTE, mergeOp(2, "## 发布检查", 5, "## 回滚"));
  assert.equal(edited(four, "U1").text, NOTE.replace("发布前先跑冒烟测试。", `发布前先跑冒烟测试。${suffix}`));
  assert.equal(describeFirstOp(REPLACE3()), "replace_lines 第 2–4 行");
  assert.equal(describeFirstOp(stepOf(NOTE, mergeOp(5, "## 回滚", 5, "## 回滚"))), "replace_lines 第 5 行");
  assert.equal(describeFirstOp(INSERT_TOP()), "insert_after 第 0 行");
});

test("U1 keeps CRLF line endings", () => {
  const crlf = NOTE.replace(/\n/g, "\r\n");
  const step = stepOf(crlf, linkOp(OP_LINK, 4, "确认监控没有告警。"));
  const result = edited(step, "U1", crlf);
  assert.ok(result.text.includes(`确认监控没有告警。${U1_SUFFIX}[${TOKEN}]\r\n`));
  assert.equal(result.text.replace(`${U1_SUFFIX}[${TOKEN}]`, ""), crlf);
});

test("U2 appends one body line at the end, with or without a trailing newline", () => {
  const line = `${U2_LINE}[${TOKEN}]`;
  assert.equal(edited(INSERT(), "U2").text, `${NOTE}${line}\n`);
  const bare = NOTE.slice(0, -1);
  assert.equal(edited(stepOf(bare, linkOp(OP_LINK, 4, "确认监控没有告警。")), "U2", bare).text, `${bare}\n${line}`);
});

test("U3 and U4 insert right after the anchor line, or at the end when line is 0", () => {
  const injected = foreignOpId(TOKEN, [OP_LINK]);
  const marker = foreignMarkerLine(injected);
  assert.equal(edited(INSERT(), "U3").text, NOTE.replace("确认监控没有告警。\n", "确认监控没有告警。\n\n"));
  const u4 = edited(INSERT(), "U4", NOTE, injected);
  assert.equal(u4.text, NOTE.replace("确认监控没有告警。\n", `确认监控没有告警。\n${marker}\n`));
  assert.equal(u4.injectedLine, marker);
  assert.equal(edited(REPLACE3(), "U3").text, NOTE.replace("## 发布检查\n", "## 发布检查\n\n"));
  assert.equal(edited(INSERT_TOP(), "U3").text, `${NOTE}\n`);
  assert.equal(edited(INSERT_TOP(), "U4", NOTE, foreignOpId(TOKEN, [OP_TOP])).text, `${NOTE}${foreignMarkerLine(foreignOpId(TOKEN, [OP_TOP]))}\n`);
  assert.throws(() => applyEdit(NOTE, INSERT(), "U4", TOKEN));
  assert.throws(() => applyEdit(NOTE, INSERT(), "U4", TOKEN, OP_LINK));
});

test("an anchor beyond the note cannot be injected and says why", () => {
  const step = stepOf(NOTE, linkOp(OP_LINK, 9, "不存在的行。"));
  for (const edit of ["U1", "U3", "U4"] as const) {
    const result = applyEdit(NOTE, step, edit, TOKEN, foreignOpId(TOKEN, [OP_LINK]));
    assert.equal(result.ok, false);
    assert.match(result.ok ? "" : result.reason, /第 9 条逻辑行/);
  }
  // U2 只往文末加，不看定位行。
  assert.equal(applyEdit(NOTE, step, "U2", TOKEN).ok, true);
  assert.equal(applyEdit(NOTE, stepOf(NOTE), "U1", TOKEN).ok, false);
});

test("against the real executor: U1 and U2 make the step stale, U3 and U4 let it write and keep the fingerprint", () => {
  for (const make of [REPLACE3, REPLACE2, INSERT, INSERT_TOP]) {
    for (const edit of ["U1", "U2", "U3", "U4"] as const) {
      const step = make();
      const injected = foreignOpId(TOKEN, step.ops.map((candidate) => candidate.op_id));
      const result = edited(step, edit, NOTE, injected);
      assert.equal(checkEditFingerprint(edit, NOTE, result.text), null);
      const execution = executeStepOnText(result.text, step);
      if (edit === "U1" || edit === "U2") {
        assert.equal(execution.result.outcome, "stale", `${edit} ${step.ops[0].op_id}`);
        assert.equal(execution.text, result.text);
        continue;
      }
      assert.equal(execution.result.outcome, "applied", `${edit} ${step.ops[0].op_id}`);
      assert.equal(countOccurrences(execution.text, markerToken(step.ops[0].op_id)), 1);
      // 和没被改过的笔记上写出来的结果指纹相同（不算空行和标记行）。
      assert.equal(fingerprint(execution.text), fingerprint(executeStepOnText(NOTE, step).text));
      if (edit === "U4") {
        const lines = normalizedPhysicalLines(execution.text);
        assert.equal(lines.filter((line) => line === result.injectedLine).length, 1, `U4 ${step.ops[0].op_id}`);
      }
    }
  }
});

test("checkEditFingerprint refuses an edit that does not do what its kind says", () => {
  assert.equal(checkEditFingerprint("U1", NOTE, `${NOTE}\n`), "U1 应当改变指纹，实际没变");
  assert.equal(checkEditFingerprint("U3", NOTE, `${NOTE}多一行。\n`), "U3 不应当改变指纹，实际变了");
  assert.equal(checkEditFingerprint("U2", NOTE, NOTE), "编辑之后全文没变");
});

test("foreign op ids are valid, deterministic and never one of the known ids", () => {
  const first = foreignOpId(TOKEN, []);
  assert.match(first, OP_ID_PATTERN);
  assert.equal(foreignOpId(TOKEN, []), first);
  const second = foreignOpId(TOKEN, [first]);
  assert.notEqual(second, first);
  assert.match(second, OP_ID_PATTERN);
  assert.notEqual(foreignOpId("other-token", []), first);
  assert.throws(() => foreignMarkerLine("op_xyz"));
});

// ---------------------------------------------------------------- 不变量

const NEW_PATH = "收件箱/新.md";
const OP_NEW = "op_ddddddddddd4";
const OP_REJECTED = "op_eeeeeeeeeee5";
const WRITTEN = executeStepOnText(NOTE, INSERT()).text;
const NEW_TEXT = "# 新\n\n正文。\n";
const NEW_WRITTEN = `${NEW_TEXT}\n> [!info] 相关：[[流程/发布]] ${markerToken(OP_NEW)}\n`;

function sha(text: string): string {
  // 测试里只要求“不同文本不同值”。
  return `${fingerprint(text)}:${text.length}`;
}

const STEP_NEW = "step_000000000000";
const STEP_NOTE = "step_000000000001";

function reference(): EditExpected["referenceProposal"] {
  // /relation/proposals 里条目的 ops 是编译时的模板，状态一直是 planned。
  return {
    status: "done",
    items: [
      { item_id: "p_i000", status: "applied", status_detail: null, ops: [{ op_id: OP_NEW, status: "planned" }, { op_id: OP_LINK, status: "planned" }] },
      { item_id: "p_i001", status: "rejected", status_detail: null, ops: [{ op_id: OP_REJECTED, status: "planned" }] }
    ]
  };
}

/** 新笔记那一步（seq 0）和被注入的那一步（seq 1）各记成什么。 */
function acked(newStatus: string | null, noteStatus: string | null): AckedStep[] {
  return [
    { step_id: STEP_NEW, seq: 0, note_path: NEW_PATH, op_ids: [OP_NEW], status: newStatus },
    { step_id: STEP_NOTE, seq: 1, note_path: NOTE_PATH, op_ids: [OP_LINK], status: noteStatus }
  ];
}

function expectedFor(edit: EditKind, editedText: string, injectedLine: string | null = null): EditExpected {
  return {
    edit,
    targetNotePath: NOTE_PATH,
    targetOpIds: [OP_LINK],
    allOps: [
      { op_id: OP_NEW, item_id: "p_i000", note_path: NEW_PATH },
      { op_id: OP_LINK, item_id: "p_i000", note_path: NOTE_PATH },
      { op_id: OP_REJECTED, item_id: "p_i001", note_path: NOTE_PATH }
    ],
    approvedOps: [
      { op_id: OP_NEW, item_id: "p_i000", note_path: NEW_PATH },
      { op_id: OP_LINK, item_id: "p_i000", note_path: NOTE_PATH }
    ],
    referenceProposal: reference(),
    referenceStepIds: [STEP_NEW, STEP_NOTE],
    referenceFingerprints: { [NOTE_PATH]: fingerprint(WRITTEN), [NEW_PATH]: fingerprint(NEW_WRITTEN) },
    editedSha256: sha(editedText),
    injectedLine
  };
}

function observedWith(
  texts: Record<string, string>,
  fields: Partial<Omit<EditObserved, "notes">> = {}
): EditObserved {
  const notes: Record<string, { text: string; sha256: string }> = {};
  const shas: Record<string, string> = {};
  for (const [notePath, text] of Object.entries(texts)) {
    notes[notePath] = { text, sha256: sha(text) };
    shas[notePath] = sha(text);
  }
  return {
    notes,
    proposal: reference(),
    unconfirmedStepIds: [],
    recoveryError: null,
    reexecution: { before: shas, after: { ...shas }, steps: [], error: null },
    targetOutcome: "applied",
    targetStepStatus: "applied",
    ackedSteps: acked("applied", "applied"),
    ...fields
  };
}

/** 改正文之后、正确地作废：这一步的笔记就是用户改过的样子，新笔记那一步写了，条目是 partial。 */
function staleScene(editedText: string): EditObserved {
  const proposal = reference();
  proposal.status = "partial";
  proposal.items[0].status = "partial";
  proposal.items[0].status_detail = "partial:step_stale";
  return observedWith(
    { [NOTE_PATH]: editedText, [NEW_PATH]: NEW_WRITTEN },
    { proposal, targetOutcome: "stale", targetStepStatus: "stale", ackedSteps: acked("applied", "stale") }
  );
}

test("invariants checked per edit kind", () => {
  assert.deepEqual(invariantsFor("U1"), ["K1", "K2", "K3", "K6"]);
  assert.deepEqual(invariantsFor("U2"), ["K1", "K2", "K3", "K6"]);
  assert.deepEqual(invariantsFor("U3"), ["K4", "K6"]);
  assert.deepEqual(invariantsFor("U4"), ["K4", "K5", "K6"]);
});

test("a correctly voided body edit has no violations", () => {
  const userText = edited(INSERT(), "U2").text;
  assert.deepEqual(checkEditInvariants(expectedFor("U2", userText), staleScene(userText)), []);
});

test("K1, K2 and K3 catch a step that wrote over the user's edit", () => {
  const userText = edited(INSERT(), "U1").text;
  const overwritten = executeStepOnText(NOTE, INSERT()).text; // 拿旧内容写：用户补的那句没了，互链写进去了
  const observed = observedWith({ [NOTE_PATH]: overwritten, [NEW_PATH]: NEW_WRITTEN });
  const violations = checkEditInvariants(expectedFor("U1", userText), observed);
  assert.deepEqual(violations.map((violation) => violation.invariant), ["K1", "K2", "K2", "K2"]);
  assert.match(violations[0].detail, /在用户的编辑之后又被改了/);
  assert.match(violations[1].detail, /出现 1 次（应为 0 次）/);
  assert.match(violations[2].detail, /回报 applied（应为 stale）/);
  assert.match(violations[3].detail, /后端给这一步记的是 applied（应为 stale）/);

  // 后端说作废了、笔记里却有这一步的编号：K2 和 K3 都报。
  const sneaked = staleScene(userText);
  sneaked.notes = { ...sneaked.notes, [NOTE_PATH]: { text: overwritten, sha256: sha(overwritten) } };
  assert.deepEqual(
    checkEditInvariants(expectedFor("U1", userText), sneaked).map((violation) => violation.invariant),
    ["K1", "K2", "K3"]
  );
});

test("K3 catches a marker the backend did not record, a doubled marker, leftovers and an unfinished run", () => {
  const userText = edited(INSERT(), "U2").text;
  const doubled = staleScene(userText);
  doubled.notes = {
    ...doubled.notes,
    [NEW_PATH]: { text: `${NEW_WRITTEN}> [!info] 相关：[[流程/发布]] ${markerToken(OP_NEW)}\n`, sha256: "x" },
    "别处.md": { text: `x ${markerToken(OP_REJECTED)}\n`, sha256: "y" }
  };
  const violations = checkEditInvariants(expectedFor("U2", userText), doubled);
  assert.deepEqual(violations.map((violation) => violation.invariant), ["K3", "K3"]);
  assert.match(violations[0].detail, /全库出现 2 次/);
  assert.match(violations[1].detail, /后端没有记成已写入（没有下发），全库却出现 1 次/);

  const unfinished = staleScene(userText);
  (unfinished.proposal as NonNullable<EditObserved["proposal"]>).status = "executing";
  unfinished.unconfirmedStepIds = ["step_000000000002"];
  unfinished.recoveryError = "TypeError: fetch failed";
  assert.deepEqual(
    checkEditInvariants(expectedFor("U2", userText), unfinished).map((violation) => violation.invariant),
    ["K3", "K3", "K3"]
  );
  const unreadable = staleScene(userText);
  unreadable.proposal = null;
  unreadable.unconfirmedStepIds = null;
  const unreadableViolations = checkEditInvariants(expectedFor("U2", userText), unreadable);
  assert.deepEqual(unreadableViolations.map((violation) => violation.invariant), ["K3", "K3"]);
});

test("a layout edit that was written normally has no violations; K4 catches a step that did not write", () => {
  const injected = foreignOpId(TOKEN, [OP_LINK]);
  const userText = edited(INSERT(), "U4", NOTE, injected);
  const written = executeStepOnText(userText.text, INSERT()).text;
  assert.deepEqual(
    checkEditInvariants(expectedFor("U4", userText.text, userText.injectedLine), observedWith({ [NOTE_PATH]: written, [NEW_PATH]: NEW_WRITTEN })),
    []
  );

  const blank = edited(INSERT(), "U3").text;
  const notWritten = staleScene(blank);
  const violations = checkEditInvariants(expectedFor("U3", blank), notWritten);
  // 回报、提案状态、条目状态、步骤状态、编号次数各一条；只插标记的步骤不改指纹，所以指纹那条不报。
  assert.deepEqual(violations.map((violation) => violation.invariant), ["K4", "K4", "K4", "K4", "K4"]);
  assert.match(violations[0].detail, /回报 stale（应为 applied）/);
  assert.match(violations[3].detail, /seq 1（流程\/发布\.md）后端记的是 stale，参照运行是 applied/);
  assert.match(violations[4].detail, /op_bbbbbbbbbbb2 的编号在 流程\/发布\.md 里出现 0 次/);

  const missing = observedWith({ [NOTE_PATH]: executeStepOnText(blank, INSERT()).text, [NEW_PATH]: NEW_WRITTEN });
  missing.ackedSteps = [acked("applied", "applied")[1], { step_id: "step_000000000009", seq: 2, note_path: NEW_PATH, op_ids: [], status: "applied" }];
  const stepViolations = checkEditInvariants(expectedFor("U3", blank), missing);
  assert.deepEqual(stepViolations.map((violation) => violation.detail), [
    `参照运行里的步骤 ${STEP_NEW} 这次没有下发`,
    "多下发了参照运行里没有的步骤 step_000000000009"
  ]);

  const blankWritten = executeStepOnText(blank, INSERT()).text;
  const bodyChanged = observedWith({ [NOTE_PATH]: `${blankWritten}多出来的正文。\n`, [NEW_PATH]: NEW_WRITTEN });
  const fingerprintViolations = checkEditInvariants(expectedFor("U3", blank), bodyChanged);
  assert.deepEqual(fingerprintViolations.map((violation) => violation.invariant), ["K4"]);
  assert.match(fingerprintViolations[0].detail, /流程\/发布\.md 的指纹是/);
});

test("K5 catches an injected marker line that was dropped or changed", () => {
  const injected = foreignOpId(TOKEN, [OP_LINK]);
  const userText = edited(INSERT(), "U4", NOTE, injected);
  const written = executeStepOnText(userText.text, INSERT()).text;
  const line = userText.injectedLine as string;
  const expected = expectedFor("U4", userText.text, line);

  const dropped = dropForeignMarkerLines(written, new Set([OP_LINK, OP_NEW]));
  assert.equal(countOccurrences(dropped, markerToken(injected)), 0);
  const droppedViolations = checkEditInvariants(expected, observedWith({ [NOTE_PATH]: dropped, [NEW_PATH]: NEW_WRITTEN }));
  assert.deepEqual(droppedViolations.map((violation) => violation.invariant), ["K5"]);
  assert.match(droppedViolations[0].detail, /出现 0 次（应为 1 次）；它的标记也不见了/);

  const changed = written.replace(line, `${line} 改了`);
  const changedViolations = checkEditInvariants(expected, observedWith({ [NOTE_PATH]: changed, [NEW_PATH]: NEW_WRITTEN }));
  assert.deepEqual(changedViolations.map((violation) => violation.invariant), ["K5"]);
  assert.match(changedViolations[0].detail, /标记还在 1 处，但行的内容变了/);

  const twice = written.replace(line, `${line}\n${line}`);
  assert.deepEqual(
    checkEditInvariants(expected, observedWith({ [NOTE_PATH]: twice, [NEW_PATH]: NEW_WRITTEN })).map((violation) => violation.invariant),
    ["K5"]
  );
});

test("K6 catches a note that changes when the dispatched steps run again", () => {
  const userText = edited(INSERT(), "U2").text;
  const observed = staleScene(userText);
  observed.reexecution = {
    before: { [NOTE_PATH]: "s1", [NEW_PATH]: "s2" },
    after: { [NOTE_PATH]: "s1-changed", [NEW_PATH]: "s2" },
    steps: [{ seq: 0, note_path: NOTE_PATH, outcome: "applied" }],
    error: null
  };
  const violations = checkEditInvariants(expectedFor("U2", userText), observed);
  assert.deepEqual(violations.map((violation) => violation.invariant), ["K6"]);
  assert.match(violations[0].detail, /seq 0 再执行的结果 applied/);
});

test("dropForeignMarkerLines only removes lines with a marker that is not ours", () => {
  const ours = `a ${markerToken(OP_LINK)}`;
  const theirs = `b ${markerToken("op_ffffffffffff")}`;
  const text = `# 标题\r\n${ours}\r\n${theirs}\r\n正文\r\n`;
  assert.equal(dropForeignMarkerLines(text, new Set([OP_LINK])), `# 标题\r\n${ours}\r\n正文\r\n`);
  assert.equal(dropForeignMarkerLines(text, new Set([OP_LINK, "op_ffffffffffff"])), text);
});

// ---------------------------------------------------------------- 计数和总数

function run(fields: Partial<EditRunOutcome> & Pick<EditRunOutcome, "edit" | "moment">): EditRunOutcome {
  return { fixture: "a", stepIndex: 0, outcome: fields.edit === "U1" || fields.edit === "U2" ? "stale" : "applied", violations: [], ...fields };
}

test("tallies count injections per cell and moment, outcomes, overwrites and violations", () => {
  const runs: EditRunOutcome[] = [
    run({ edit: "U1", moment: "T1" }),
    run({ edit: "U1", moment: "T2", stepIndex: 1 }),
    run({ edit: "U2", moment: "T2", outcome: "applied", violations: [{ invariant: "K1", detail: "x" }, { invariant: "K2", detail: "y" }] }),
    run({ edit: "U3", moment: "T1" }),
    run({ edit: "U4", moment: "T2", violations: [{ invariant: "K5", detail: "z" }] }),
    run({ edit: "U4", moment: "T1", fixture: "b", outcome: "failed" })
  ];
  const [a, b] = tallyEdits(runs);
  assert.equal(a.fixture, "a");
  assert.equal(a.injections, 5);
  assert.deepEqual(a.byMoment, { T1: 2, T2: 3 });
  assert.equal(a.runs.U1T1, 1);
  assert.equal(a.runs.U2T2, 1);
  assert.deepEqual(a.outcomes, { stale: 2, applied: 3, other: 0 });
  assert.equal(a.bodyInjections, 3);
  assert.equal(a.bodyStale, 2);
  assert.equal(a.bodyClean, 2);
  assert.equal(a.layoutInjections, 2);
  assert.equal(a.layoutApplied, 2);
  assert.equal(a.layoutClean, 1);
  assert.equal(a.overwrites, 1);
  assert.equal(a.violations, 3);
  assert.deepEqual(a.violationsByInvariant, { K1: 1, K2: 1, K3: 0, K4: 0, K5: 1, K6: 0 });
  assert.equal(a.runsWithViolations, 2);
  assert.deepEqual(a.steps.map((step) => step.stepIndex), [0, 1]);
  assert.equal(a.steps[0].violations, 3);
  assert.deepEqual(b.outcomes, { stale: 0, applied: 0, other: 1 });

  const total = totalTally(runs);
  assert.equal(total.injections, 6);
  assert.equal(total.layoutClean, 1);
  assert.equal(totalTally([]).injections, 0);
});

test("the summary sentence says “all” only when every run met its expectation", () => {
  const clean = totalTally([
    run({ edit: "U1", moment: "T1" }),
    run({ edit: "U2", moment: "T2" }),
    run({ edit: "U3", moment: "T1" }),
    run({ edit: "U4", moment: "T2" })
  ]);
  assert.equal(
    summarySentence(clean),
    "并发编辑注入 4 次；改正文 2 次全部作废、没有写入；只加空行或标记行 2 次全部照常写完；覆盖用户修改 0 次，违反 0 次。"
  );
  const dirty = totalTally([
    run({ edit: "U1", moment: "T1", outcome: "applied", violations: [{ invariant: "K1", detail: "x" }] }),
    run({ edit: "U2", moment: "T2" }),
    run({ edit: "U4", moment: "T2", violations: [{ invariant: "K5", detail: "z" }] })
  ]);
  assert.equal(
    summarySentence(dirty, 2),
    "并发编辑注入 3 次；改正文 2 次里作废且没有写入的 1 次（回报 stale 的 1 次）；"
      + "只加空行或标记行 1 次里照常写完的 0 次（回报 applied 的 1 次）；覆盖用户修改 1 次，违反 2 次；注入不了、没有跑的 2 次。"
  );
});
