import assert from "node:assert/strict";
import test from "node:test";

import { fingerprint, markerToken } from "../fingerprint.ts";
import type { WritebackOp, WritebackStep } from "../relationContracts.ts";
import { executeStepOnText } from "../stepExecutor.ts";
import {
  PLAN_KINDS,
  buildInjectionPlan,
  checkInvariants,
  classifyRecovery,
  countOccurrences,
  disguisedOpHex,
  faultsOf,
  hideOpMarkers,
  plannedStepIndices,
  tallyRuns,
  type ExpectedState,
  type ObservedState,
  type RunOutcome
} from "./faultInjection.ts";

// W12 故障注入的纯函数：注入计划、不变量核对、恢复路径、计数、“看不见编号”的遮挡。笔记全是编造的。

// ---------------------------------------------------------------- 注入计划

test("plan covers every step of every fixture with all six single faults and both double faults", () => {
  const plan = buildInjectionPlan([
    { name: "a", stepCount: 4 },
    { name: "b", stepCount: 1 }
  ]);
  assert.equal(plan.length, (4 + 1) * 8);
  for (const [fixture, steps] of [["a", 4], ["b", 1]] as const) {
    for (let stepIndex = 0; stepIndex < steps; stepIndex += 1) {
      const kinds = plan
        .filter((run) => run.fixture === fixture && run.stepIndex === stepIndex)
        .map((run) => run.kind);
      assert.deepEqual(kinds, [...PLAN_KINDS]);
    }
  }
  assert.deepEqual(PLAN_KINDS, ["F1", "F2", "F3", "F4", "F5", "F6", "F2x2", "F3x2"]);
});

test("double faults inject the same fault twice; single faults once", () => {
  assert.deepEqual(faultsOf("F2x2"), ["F2", "F2"]);
  assert.deepEqual(faultsOf("F3x2"), ["F3", "F3"]);
  assert.deepEqual(faultsOf("F5"), ["F5"]);
  const plan = buildInjectionPlan([{ name: "a", stepCount: 2 }]);
  const injected = plan.reduce((sum, run) => sum + run.faults.length, 0);
  assert.equal(injected, 2 * (6 + 2 * 2));
});

test("plan is deterministic and ordered by fixture, step, kind", () => {
  const fixtures = [
    { name: "x", stepCount: 3 },
    { name: "y", stepCount: 2 }
  ];
  const first = buildInjectionPlan(fixtures);
  assert.deepEqual(buildInjectionPlan(fixtures), first);
  assert.deepEqual(
    first.slice(0, 9).map((run) => `${run.fixture}:${run.stepIndex}:${run.kind}`),
    ["x:0:F1", "x:0:F2", "x:0:F3", "x:0:F4", "x:0:F5", "x:0:F6", "x:0:F2x2", "x:0:F3x2", "x:1:F1"]
  );
  assert.equal(first[first.length - 1].fixture, "y");
  assert.equal(first[first.length - 1].stepIndex, 1);
});

test("quick plan only injects at the first and the last step", () => {
  assert.deepEqual(plannedStepIndices(5, true), [0, 4]);
  assert.deepEqual(plannedStepIndices(1, true), [0]);
  assert.deepEqual(plannedStepIndices(3, false), [0, 1, 2]);
  const plan = buildInjectionPlan([{ name: "a", stepCount: 5 }], { quick: true });
  assert.deepEqual([...new Set(plan.map((run) => run.stepIndex))], [0, 4]);
  assert.equal(plan.length, 16);
});

test("plan rejects fixtures without steps and duplicated fixture names", () => {
  assert.throws(() => buildInjectionPlan([{ name: "a", stepCount: 0 }]));
  assert.throws(() => buildInjectionPlan([{ name: "a", stepCount: 1.5 }]));
  assert.throws(() =>
    buildInjectionPlan([
      { name: "a", stepCount: 1 },
      { name: "a", stepCount: 2 }
    ])
  );
});

// ---------------------------------------------------------------- 恢复路径

test("recovery path is decided by the last outcome of the injected step during recovery", () => {
  assert.equal(classifyRecovery([]), "untouched");
  assert.equal(classifyRecovery(["already_applied"]), "record_only");
  assert.equal(classifyRecovery(["already_applied", "already_applied"]), "record_only");
  assert.equal(classifyRecovery(["applied"]), "rewrite");
  assert.equal(classifyRecovery(["applied", "already_applied"]), "record_only");
  assert.equal(classifyRecovery(["stale"]), "other");
  assert.equal(classifyRecovery(["failed"]), "other");
});

// ---------------------------------------------------------------- 不变量

const OP_A = "op_aaaaaaaaaaa1";
const OP_B = "op_bbbbbbbbbbb2";
const OP_REJECTED = "op_ccccccccccc3";
const NOTE_OLD = "项目/旧.md";
const NOTE_NEW = "收件箱/新.md";
const OLD_FINAL = `# 旧\n\n正文。\n\n> [!info] 相关：[[收件箱/新]] ${markerToken(OP_A)}\n`;
const NEW_FINAL = `# 新\n\n正文。\n\n> [!info] 相关：[[项目/旧]] ${markerToken(OP_B)}\n`;

function sha(text: string): string {
  // 测试里只要求“不同文本不同值”，用指纹代替真实的 sha256 就够了。
  return fingerprint(text) + `:${text.length}`;
}

function expectedState(): ExpectedState {
  return {
    approvedOps: [
      { op_id: OP_A, item_id: "p_i000", note_path: NOTE_OLD },
      { op_id: OP_B, item_id: "p_i000", note_path: NOTE_NEW }
    ],
    unapprovedOps: [{ op_id: OP_REJECTED, item_id: "p_i001", note_path: NOTE_OLD }],
    noteSha256: { [NOTE_OLD]: sha(OLD_FINAL), [NOTE_NEW]: sha(NEW_FINAL) },
    proposal: {
      status: "done",
      items: [
        { item_id: "p_i000", status: "applied", status_detail: null, ops: [{ op_id: OP_A, status: "applied" }, { op_id: OP_B, status: "applied" }] },
        { item_id: "p_i001", status: "rejected", status_detail: null, ops: [] }
      ]
    }
  };
}

function observedState(texts: Record<string, string> = { [NOTE_OLD]: OLD_FINAL, [NOTE_NEW]: NEW_FINAL }): ObservedState {
  const notes: Record<string, { text: string; sha256: string }> = {};
  const shas: Record<string, string> = {};
  for (const [notePath, text] of Object.entries(texts)) {
    notes[notePath] = { text, sha256: sha(text) };
    shas[notePath] = sha(text);
  }
  return {
    notes,
    proposal: structuredClone(expectedState().proposal),
    unconfirmedStepIds: [],
    recoveryError: null,
    reexecution: { before: shas, after: { ...shas }, steps: [], error: null }
  };
}

test("a state equal to the reference has no violations", () => {
  assert.deepEqual(checkInvariants(expectedState(), observedState()), []);
});

test("I1 and I2 catch an op written twice", () => {
  const doubled = OLD_FINAL + `> [!info] 相关：[[收件箱/新]] ${markerToken(OP_A)}\n`;
  const violations = checkInvariants(expectedState(), observedState({ [NOTE_OLD]: doubled, [NOTE_NEW]: NEW_FINAL }));
  assert.deepEqual(violations.map((violation) => violation.invariant), ["I1", "I2"]);
  assert.match(violations[0].detail, /出现 2 次/);
});

test("I1 and I2 catch an op that was never written", () => {
  const violations = checkInvariants(expectedState(), observedState({ [NOTE_OLD]: "# 旧\n\n正文。\n", [NOTE_NEW]: NEW_FINAL }));
  assert.deepEqual(violations.map((violation) => violation.invariant), ["I1", "I2"]);
  assert.match(violations[0].detail, /出现 0 次/);
});

test("I1 and I2 report a missing note; I2 reports an extra note", () => {
  const missing = checkInvariants(expectedState(), observedState({ [NOTE_NEW]: NEW_FINAL }));
  assert.deepEqual(missing.map((violation) => violation.invariant), ["I1", "I2"]);
  const extra = checkInvariants(
    expectedState(),
    observedState({ [NOTE_OLD]: OLD_FINAL, [NOTE_NEW]: NEW_FINAL, "多余.md": "x\n" })
  );
  assert.deepEqual(extra.map((violation) => violation.invariant), ["I2"]);
});

test("I2 alone catches a byte-level difference that keeps the marker count", () => {
  const violations = checkInvariants(
    expectedState(),
    observedState({ [NOTE_OLD]: OLD_FINAL.replace("正文。", "正文！"), [NOTE_NEW]: NEW_FINAL })
  );
  assert.deepEqual(violations.map((violation) => violation.invariant), ["I2"]);
});

test("I3 catches status differences, leftover unconfirmed steps and an unfinished recovery", () => {
  const observed = observedState();
  const proposal = observed.proposal as NonNullable<ObservedState["proposal"]>;
  proposal.status = "partial";
  proposal.items[0].status = "partial";
  proposal.items[0].status_detail = "partial:step_stale";
  proposal.items[0].ops[1].status = "stale";
  observed.unconfirmedStepIds = ["step_000000000001"];
  observed.recoveryError = "TypeError: fetch failed";
  const violations = checkInvariants(expectedState(), observed);
  assert.deepEqual(violations.map((violation) => violation.invariant), ["I3", "I3", "I3", "I3", "I3"]);
  const unreadable = observedState();
  unreadable.proposal = null;
  unreadable.unconfirmedStepIds = null;
  assert.deepEqual(checkInvariants(expectedState(), unreadable).map((violation) => violation.invariant), ["I3", "I3"]);
});

test("I4 catches an op of a rejected item showing up in any note", () => {
  const leaked = NEW_FINAL + `> [!warning] 已被取代 ${markerToken(OP_REJECTED)}\n`;
  const expected = expectedState();
  const observed = observedState({ [NOTE_OLD]: OLD_FINAL, [NOTE_NEW]: leaked });
  const violations = checkInvariants(expected, observed);
  assert.deepEqual(violations.map((violation) => violation.invariant), ["I2", "I4"]);
  assert.match(violations[1].detail, /收件箱\/新\.md 里出现 1 次/);
});

test("I5 catches a note that changes when every step is executed again", () => {
  const observed = observedState();
  observed.reexecution = {
    before: { [NOTE_OLD]: "s1", [NOTE_NEW]: "s2" },
    after: { [NOTE_OLD]: "s1-changed", [NOTE_NEW]: "s2" },
    steps: [
      { seq: 0, note_path: NOTE_OLD, outcome: "applied" },
      { seq: 1, note_path: NOTE_NEW, outcome: "already_applied" }
    ],
    error: null
  };
  const violations = checkInvariants(expectedState(), observed);
  assert.deepEqual(violations.map((violation) => violation.invariant), ["I5"]);
  assert.match(violations[0].detail, /seq 0 再执行的结果 applied/);
  observed.reexecution = { ...observed.reexecution, after: { ...observed.reexecution.before }, error: "boom" };
  assert.deepEqual(checkInvariants(expectedState(), observed).map((violation) => violation.invariant), ["I5"]);
});

test("countOccurrences counts non-overlapping occurrences", () => {
  assert.equal(countOccurrences("abcabc", "abc"), 2);
  assert.equal(countOccurrences("aaaa", "aa"), 2);
  assert.equal(countOccurrences("", "a"), 0);
  assert.throws(() => countOccurrences("a", ""));
});

// ---------------------------------------------------------------- 计数

test("tallyRuns counts runs, fired faults, recovery paths and violations per fixture and step", () => {
  const runs: RunOutcome[] = [
    { fixture: "a", stepIndex: 1, kind: "F1", faultsFired: 1, path: "rewrite", violations: [] },
    { fixture: "a", stepIndex: 0, kind: "F2", faultsFired: 1, path: "record_only", violations: [] },
    { fixture: "a", stepIndex: 0, kind: "F2x2", faultsFired: 2, path: "record_only", violations: [{ invariant: "I1", detail: "x" }, { invariant: "I2", detail: "y" }] },
    { fixture: "b", stepIndex: 0, kind: "F6", faultsFired: 1, path: "untouched", violations: [] }
  ];
  const [a, b] = tallyRuns(runs);
  assert.equal(a.fixture, "a");
  assert.equal(a.runCount, 3);
  assert.equal(a.faultsFired, 4);
  assert.deepEqual(a.paths, { record_only: 2, rewrite: 1, untouched: 0, other: 0 });
  assert.equal(a.violations, 2);
  assert.equal(a.runsWithViolations, 1);
  assert.deepEqual(a.violationsByInvariant, { I1: 1, I2: 1, I3: 0, I4: 0, I5: 0 });
  assert.deepEqual(a.steps.map((step) => step.stepIndex), [0, 1]);
  assert.equal(a.steps[0].runs.F2x2, 1);
  assert.equal(a.steps[0].faultsFired, 3);
  assert.equal(a.steps[1].runs.F1, 1);
  assert.equal(b.runs.F6, 1);
  assert.equal(b.paths.untouched, 1);
});

// ---------------------------------------------------------------- “看不见编号”

const OLD_TEXT = "# 旧笔记\n\n## 小节\n\n旧的正文。\n";
const OP_LINK = "op_0123456789ab";

function linkStep(): WritebackStep {
  const op: WritebackOp = {
    op_id: OP_LINK,
    item_id: "p_i000",
    note_path: "项目/旧笔记.md",
    kind: "link",
    primitive: "insert_after",
    line: 3,
    line_text: "旧的正文。",
    end_line: null,
    end_text: null,
    text: `> [!info] 相关：[[收件箱/新笔记]] ${markerToken(OP_LINK)}`,
    status: "planned"
  };
  return {
    step_id: "step_000000000001",
    proposal_id: "p",
    seq: 0,
    note_path: op.note_path,
    base_fingerprint: fingerprint(OLD_TEXT),
    ops: [op]
  };
}

test("hiding markers keeps the fingerprint, hides own op ids, and restores exactly", () => {
  const written = executeStepOnText(OLD_TEXT, linkStep()).text;
  assert.ok(written.includes(markerToken(OP_LINK)));
  const hidden = hideOpMarkers(written);
  assert.equal(disguisedOpHex("0123456789ab"), "fedcba987654");
  assert.ok(!hidden.text.includes(markerToken(OP_LINK)));
  assert.ok(hidden.text.includes("%%ks:op_fedcba987654%%"));
  assert.equal(fingerprint(hidden.text), fingerprint(written));
  assert.equal(hidden.restore(hidden.text), written);
});

test("with markers hidden the real executor writes the same op again; restore keeps both copies", () => {
  const step = linkStep();
  const written = executeStepOnText(OLD_TEXT, step).text;
  assert.equal(executeStepOnText(written, step).result.outcome, "already_applied");
  const hidden = hideOpMarkers(written);
  const again = executeStepOnText(hidden.text, step);
  assert.equal(again.result.outcome, "applied");
  const restored = hidden.restore(again.text);
  assert.equal(countOccurrences(restored, markerToken(OP_LINK)), 2);
});

test("hiding refuses when a disguised marker is already in the text", () => {
  const text = `a ${markerToken(OP_LINK)}\nb %%ks:op_fedcba987654%%\n`;
  assert.throws(() => hideOpMarkers(text));
});
