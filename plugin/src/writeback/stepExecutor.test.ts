import assert from "node:assert/strict";
import path from "node:path";
import test from "node:test";

import type { App } from "obsidian";

import {
  fingerprint,
  isBlankLine,
  logicalLines,
  markerToken,
  normalizedPhysicalLines
} from "./fingerprint.ts";
import type { OpKind, WritebackOp, WritebackStep } from "./relationContracts.ts";
import { executeStepOnText, runWritebackStep, type StepTextExecution } from "./stepExecutor.ts";

// 夹具全是编造的文本。

const NOTE_PATH = "项目/旧笔记.md";
const OP_A = "op_aaaaaaaaaaa1";
const OP_B = "op_bbbbbbbbbbb2";
const OP_C = "op_ccccccccccc3";
const OP_M = "op_ddddddddddd4";
const OP_OTHER = "op_eeeeeeeeeee5";

function link(opId: string): string {
  return `> [!info] 相关：[[笔记B#小节]] —— 口径不同 ${markerToken(opId)}`;
}

function supersede(opId: string): string {
  return `> [!warning] 这一节已被 [[新笔记#结论]] 取代 ${markerToken(opId)}`;
}

function mergedHead(opId: string): string {
  return `> [!info] 已并入 [[新笔记#结论]] 的内容 ${markerToken(opId)}`;
}

function insertOp(opId: string, line: number, lineText: string, text?: string, kind: OpKind = "link"): WritebackOp {
  return {
    op_id: opId,
    item_id: `item_${opId.slice(3)}`,
    note_path: NOTE_PATH,
    kind,
    primitive: "insert_after",
    line,
    line_text: lineText,
    end_line: null,
    end_text: null,
    text: text ?? link(opId),
    status: "planned"
  };
}

function replaceOp(
  opId: string,
  line: number,
  lineText: string,
  endLine: number,
  endText: string,
  body: string
): WritebackOp {
  return {
    op_id: opId,
    item_id: `item_${opId.slice(3)}`,
    note_path: NOTE_PATH,
    kind: "merge_body",
    primitive: "replace_lines",
    line,
    line_text: lineText,
    end_line: endLine,
    end_text: endText,
    text: `${mergedHead(opId)}\n${body}`,
    status: "planned"
  };
}

function stepFor(base: string, ops: WritebackOp[]): WritebackStep {
  return {
    step_id: "step_0001",
    proposal_id: "prop_0001",
    seq: 0,
    note_path: NOTE_PATH,
    base_fingerprint: fingerprint(base),
    ops
  };
}

function run(data: string, ops: WritebackOp[], base: string = data): StepTextExecution {
  return executeStepOnText(data, stepFor(base, ops));
}

function assertApplied(execution: StepTextExecution, expected: string): void {
  assert.equal(execution.result.outcome, "applied", JSON.stringify(execution.result));
  assert.equal(execution.text, expected);
  assert.equal(execution.result.after_fingerprint, fingerprint(execution.text));
}

function assertUnchanged(
  data: string,
  execution: StepTextExecution,
  outcome: string,
  errorCode?: string
): void {
  assert.equal(execution.result.outcome, outcome, JSON.stringify(execution.result));
  if (errorCode !== undefined) {
    assert.equal(execution.result.error_code, errorCode, JSON.stringify(execution.result));
  }
  assert.equal(execution.text, data);
}

function countOccurrences(text: string, needle: string): number {
  return text.split(needle).length - 1;
}

const BASE = "# 标题\n\n第一段 alpha。\n- 列表项\n\n## 小节\n正文 beta。\n";
// 逻辑行：1 "# 标题"，2 "第一段 alpha。"，3 "- 列表项"，4 "## 小节"，5 "正文 beta。"

// ---------------------------------------------------------------- 基本写入、幂等、作废

test("executor inserts a link marker after the anchored logical line and reports both fingerprints", () => {
  const execution = run(BASE, [insertOp(OP_A, 3, "- 列表项")]);
  assertApplied(
    execution,
    `# 标题\n\n第一段 alpha。\n- 列表项\n\n${link(OP_A)}\n\n## 小节\n正文 beta。\n`
  );
  assert.equal(execution.result.observed_fingerprint, fingerprint(BASE));
  assert.equal(execution.result.after_fingerprint, fingerprint(BASE));
});

test("executor is idempotent: the second run is already_applied, text unchanged, each marker once", () => {
  const ops = [insertOp(OP_A, 1, "# 标题"), insertOp(OP_B, 4, "## 小节", supersede(OP_B), "supersede_marker")];
  const first = run(BASE, ops);
  assert.equal(first.result.outcome, "applied");
  const second = executeStepOnText(first.text, stepFor(BASE, ops));
  assertUnchanged(first.text, second, "already_applied");
  assert.equal(second.result.observed_fingerprint, fingerprint(first.text));
  assert.equal(countOccurrences(first.text, markerToken(OP_A)), 1);
  assert.equal(countOccurrences(first.text, markerToken(OP_B)), 1);
});

test("executor looks for operation ids before fingerprints: an edited note that already has the marker is already_applied", () => {
  const ops = [insertOp(OP_A, 2, "第一段 alpha。")];
  const first = run(BASE, ops);
  const edited = first.text.replace("正文 beta。", "正文 beta，用户后来改过。");
  assertUnchanged(edited, executeStepOnText(edited, stepFor(BASE, ops)), "already_applied");
});

test("executor marks the step stale when one body character changed and writes nothing", () => {
  const edited = BASE.replace("alpha", "alphb");
  const execution = run(edited, [insertOp(OP_A, 2, "第一段 alphb。")], BASE);
  assertUnchanged(edited, execution, "stale");
  assert.equal(execution.result.observed_fingerprint, fingerprint(edited));
});

test("executor is not stale when only blank lines or other system marker lines were added or removed", () => {
  const otherMarker = `> [!warning] 别的提案 ${markerToken(OP_OTHER)}`;
  const reshaped = `# 标题\n第一段 alpha。\n\n \n- 列表项\n## 小节\n\n${otherMarker}\n正文 beta。\n`;
  const ops = [insertOp(OP_A, 4, "## 小节")];
  assertApplied(
    run(reshaped, ops, BASE),
    `# 标题\n第一段 alpha。\n\n \n- 列表项\n## 小节\n\n${otherMarker}\n\n${link(OP_A)}\n\n正文 beta。\n`
  );
  // 反过来：基础版本里有别的标记行，执行时已经被删掉。
  assertApplied(
    run(BASE, ops, reshaped),
    `# 标题\n\n第一段 alpha。\n- 列表项\n\n## 小节\n\n${link(OP_A)}\n\n正文 beta。\n`
  );
});

// ---------------------------------------------------------------- 定位

test("executor fails with anchor_mismatch when line_text or end_text does not match, and writes nothing", () => {
  assertUnchanged(BASE, run(BASE, [insertOp(OP_A, 2, "# 标题")]), "failed", "anchor_mismatch");
  assertUnchanged(BASE, run(BASE, [insertOp(OP_A, 6, "不存在的行")]), "failed", "anchor_mismatch");
  assertUnchanged(
    BASE,
    run(BASE, [replaceOp(OP_M, 2, "第一段 alpha。", 3, "- 别的列表项", "新内容")]),
    "failed",
    "anchor_mismatch"
  );
  // 一个操作对得上、另一个对不上：整步都不写。
  assertUnchanged(
    BASE,
    run(BASE, [insertOp(OP_A, 1, "# 标题"), insertOp(OP_B, 5, "正文 gamma。")]),
    "failed",
    "anchor_mismatch"
  );
});

// ---------------------------------------------------------------- 插在最前

test("executor inserts at line 0 at the very top without a leading blank line", () => {
  assertApplied(run("# 标题\n正文\n", [insertOp(OP_A, 0, "")]), `${link(OP_A)}\n\n# 标题\n正文\n`);
  // 开头本来就有空行：不再补后空行。
  assertApplied(run("\n# 标题\n正文\n", [insertOp(OP_A, 0, "")]), `${link(OP_A)}\n\n# 标题\n正文\n`);
});

test("executor keeps the BOM at the very start when inserting at line 0", () => {
  const data = "\uFEFF# 标题\r\n正文\r\n";
  const execution = run(data, [insertOp(OP_A, 0, "")]);
  assertApplied(execution, `\uFEFF${link(OP_A)}\r\n\r\n# 标题\r\n正文\r\n`);
  assert.equal(countOccurrences(execution.text, "\uFEFF"), 1);
});

test("executor refuses line 0 when the first logical line opens a properties block", () => {
  const data = "---\ntitle: 示例\n---\n# 标题\n正文\n";
  assertUnchanged(data, run(data, [insertOp(OP_A, 0, "")]), "failed", "anchor_mismatch");
  const padded = "\n---\ntitle: 示例\n---\n# 标题\n";
  assertUnchanged(padded, run(padded, [insertOp(OP_A, 0, "")]), "failed", "anchor_mismatch");
});

// ---------------------------------------------------------------- 叠放和顺序

test("executor stacks a new marker after the last existing marker line following the anchor", () => {
  const existing = `> [!info] 早先的链接 ${markerToken(OP_OTHER)}`;
  const data = `# 标题\n\n${existing}\n\n正文\n`;
  assertApplied(
    run(data, [insertOp(OP_A, 1, "# 标题")]),
    `# 标题\n\n${existing}\n\n${link(OP_A)}\n\n正文\n`
  );
  // 文件最前已有标记行时，line 0 也排在它后面。
  const top = `${existing}\n# 标题\n`;
  assertApplied(run(top, [insertOp(OP_A, 0, "")]), `${existing}\n\n${link(OP_A)}\n\n# 标题\n`);
});

test("executor keeps ops order for several inserts on the same anchor line", () => {
  const data = "# 标题\n第一段\n第二段\n";
  assertApplied(
    run(data, [insertOp(OP_A, 2, "第一段"), insertOp(OP_B, 2, "第一段")]),
    `# 标题\n第一段\n\n${link(OP_A)}\n\n${link(OP_B)}\n\n第二段\n`
  );
  assertApplied(
    run(data, [insertOp(OP_B, 2, "第一段"), insertOp(OP_A, 2, "第一段")]),
    `# 标题\n第一段\n\n${link(OP_B)}\n\n${link(OP_A)}\n\n第二段\n`
  );
});

test("executor writes ops on different anchors in one step exactly like writing them one by one", () => {
  const ops = [
    insertOp(OP_A, 1, "# 标题"),
    insertOp(OP_B, 5, "正文 beta。", supersede(OP_B), "supersede_marker"),
    insertOp(OP_C, 3, "- 列表项"),
    insertOp(OP_OTHER, 0, "")
  ];
  const together = run(BASE, ops);
  assert.equal(together.result.outcome, "applied");
  for (const order of [[0, 1, 2, 3], [3, 2, 1, 0], [1, 3, 0, 2]]) {
    let text = BASE;
    for (const index of order) {
      const single = executeStepOnText(text, stepFor(BASE, [ops[index]]));
      assert.equal(single.result.outcome, "applied");
      text = single.text;
    }
    assert.equal(text, together.text, `order ${order.join(",")}`);
  }
  assert.equal(
    together.text,
    `${link(OP_OTHER)}\n\n# 标题\n\n${link(OP_A)}\n\n第一段 alpha。\n- 列表项\n\n${link(OP_C)}\n\n## 小节\n`
      + `正文 beta。\n\n${supersede(OP_B)}\n`
  );
});

// ---------------------------------------------------------------- 补空行

test("executor pads blank lines around the block: between body lines, next to blank lines, next to headings", () => {
  assertApplied(run("甲\n乙\n", [insertOp(OP_A, 1, "甲")]), `甲\n\n${link(OP_A)}\n\n乙\n`);
  assertApplied(run("甲\n\n乙\n", [insertOp(OP_A, 1, "甲")]), `甲\n\n${link(OP_A)}\n\n乙\n`);
  assertApplied(run("甲\n\t\n乙\n", [insertOp(OP_A, 1, "甲")]), `甲\n\n${link(OP_A)}\n\t\n乙\n`);
  assertApplied(
    run("# 标题\n## 小节\n", [insertOp(OP_A, 1, "# 标题")]),
    `# 标题\n\n${link(OP_A)}\n\n## 小节\n`
  );
  // 替换：前后已经是空行就不再补。
  assertApplied(
    run("# 旧\n\n旧正文\n\n## 其他\n", [replaceOp(OP_M, 2, "旧正文", 2, "旧正文", "新正文")]),
    `# 旧\n\n${mergedHead(OP_M)}\n新正文\n\n## 其他\n`
  );
});

test("executor pads blank lines at the file start and the file end, keeping the trailing newline state", () => {
  assertApplied(run("甲\n乙\n", [insertOp(OP_A, 0, "")]), `${link(OP_A)}\n\n甲\n乙\n`);
  assertApplied(run("甲\n乙\n", [insertOp(OP_A, 2, "乙")]), `甲\n乙\n\n${link(OP_A)}\n`);
  assertApplied(run("甲\n乙", [insertOp(OP_A, 2, "乙")]), `甲\n乙\n\n${link(OP_A)}`);
  assertApplied(run("甲\n乙\n\n\n", [insertOp(OP_A, 2, "乙")]), `甲\n乙\n\n${link(OP_A)}\n\n\n`);
  // 操作文本自带的首尾空行不算数，空行只由补空行规则决定。
  assertApplied(run("甲\n乙", [insertOp(OP_A, 1, "甲", `\n${link(OP_A)}\n \n`)]), `甲\n\n${link(OP_A)}\n\n乙`);
});

// ---------------------------------------------------------------- 替换

test("executor replace keeps marker lines from the range after the new content and changes the fingerprint", () => {
  const kept = `> [!info] 相关 ${markerToken(OP_OTHER)}`;
  const data = `# 旧\n\n## 结论\n旧的结论 delta。\n\n${kept}\n\n- 依据一\n\n## 其他\n内容\n`;
  // 逻辑行：1 "# 旧"，2 "## 结论"，3 "旧的结论 delta。"，4 "- 依据一"，5 "## 其他"，6 "内容"
  const ops = [replaceOp(OP_M, 3, "旧的结论 delta。", 4, "- 依据一", "新的结论 gamma。\n- 依据一")];
  const execution = run(data, ops);
  assertApplied(
    execution,
    `# 旧\n\n## 结论\n\n${mergedHead(OP_M)}\n新的结论 gamma。\n- 依据一\n\n${kept}\n\n## 其他\n内容\n`
  );
  assert.notEqual(execution.result.after_fingerprint, fingerprint(data));
  assert.equal(execution.result.observed_fingerprint, fingerprint(data));
  assertUnchanged(execution.text, executeStepOnText(execution.text, stepFor(data, ops)), "already_applied");
});

test("executor replace at the first line moves the BOM to the new first line", () => {
  const data = "\uFEFF旧第一行\n第二行\n";
  assertApplied(
    run(data, [replaceOp(OP_M, 1, "旧第一行", 1, "旧第一行", "新内容")]),
    `\uFEFF${mergedHead(OP_M)}\n新内容\n\n第二行\n`
  );
});

test("executor puts an insert right before a replaced range ahead of the merged content", () => {
  const data = "# 旧\n## 结论\n旧的结论。\n- 依据\n## 其他\n";
  const ops = [
    replaceOp(OP_M, 3, "旧的结论。", 4, "- 依据", "新结论。"),
    insertOp(OP_A, 2, "## 结论", supersede(OP_A), "supersede_marker")
  ];
  assertApplied(
    run(data, ops),
    `# 旧\n## 结论\n\n${supersede(OP_A)}\n\n${mergedHead(OP_M)}\n新结论。\n\n## 其他\n`
  );
});

// ---------------------------------------------------------------- 换行和 BOM

test("executor writes CRLF for new lines in a CRLF note and leaves untouched lines byte for byte", () => {
  const data = "# 标题\r\n\r\n第一段 alpha。\r\n## 小节\r\n正文 beta。\r\n";
  const execution = run(data, [insertOp(OP_A, 1, "# 标题"), insertOp(OP_B, 3, "## 小节")]);
  assertApplied(
    execution,
    `# 标题\r\n\r\n${link(OP_A)}\r\n\r\n第一段 alpha。\r\n## 小节\r\n\r\n${link(OP_B)}\r\n\r\n正文 beta。\r\n`
  );
  assert.equal(execution.text.replaceAll("\r\n", "").includes("\n"), false);
  assertApplied(run("甲\r\n乙", [insertOp(OP_A, 2, "乙")]), `甲\r\n乙\r\n\r\n${link(OP_A)}`);
  // 行中间的单个 \r 和行尾多出来的 \r 都是原文，保持不动。
  assertApplied(
    run("甲\r乙\r\n丙\r\r\n丁\r\n", [insertOp(OP_A, 3, "丁")]),
    `甲\r乙\r\n丙\r\r\n丁\r\n\r\n${link(OP_A)}\r\n`
  );
});

test("executor applies CRLF to replaced content and keeps preserved marker lines as they were", () => {
  const kept = `> [!info] 相关 ${markerToken(OP_OTHER)}`;
  const data = `## 结论\r\n旧正文\r\n${kept}\r\n旧尾巴\r\n## 其他\r\n`;
  assertApplied(
    run(data, [replaceOp(OP_M, 2, "旧正文", 3, "旧尾巴", "新正文")]),
    `## 结论\r\n\r\n${mergedHead(OP_M)}\r\n新正文\r\n\r\n${kept}\r\n\r\n## 其他\r\n`
  );
});

// ---------------------------------------------------------------- 重叠

test("executor fails with overlap when a replaced range holds another anchor or two ranges intersect", () => {
  const data = "# 旧\n## 结论\n旧的结论。\n- 依据\n## 其他\n正文\n";
  const replace = replaceOp(OP_M, 3, "旧的结论。", 4, "- 依据", "新结论。");
  assertUnchanged(data, run(data, [replace, insertOp(OP_A, 3, "旧的结论。")]), "failed", "overlap");
  assertUnchanged(data, run(data, [insertOp(OP_A, 4, "- 依据"), replace]), "failed", "overlap");
  assertUnchanged(
    data,
    run(data, [replace, replaceOp(OP_B, 4, "- 依据", 6, "正文", "别的内容")]),
    "failed",
    "overlap"
  );
  // 紧挨着、不相交的两段替换可以一起做。
  const both = run(data, [replace, replaceOp(OP_B, 5, "## 其他", 6, "正文", "别的内容")]);
  assert.equal(both.result.outcome, "applied");
});

// ---------------------------------------------------------------- 安全位置

test("executor fails with unsafe_position inside an unclosed code fence", () => {
  const data = "# 标题\n```js\nconst a = 1;\n";
  assertUnchanged(data, run(data, [insertOp(OP_A, 3, "const a = 1;")]), "failed", "unsafe_position");
  assertUnchanged(data, run(data, [insertOp(OP_A, 2, "```js")]), "failed", "unsafe_position");
});

test("executor does not treat a tilde line inside a backtick fence as the closing fence", () => {
  const unclosed = "# 标题\n```\n代码\n~~~\n看似在外面\n";
  assertUnchanged(unclosed, run(unclosed, [insertOp(OP_A, 5, "看似在外面")]), "failed", "unsafe_position");
  assertUnchanged(unclosed, run(unclosed, [insertOp(OP_A, 4, "~~~")]), "failed", "unsafe_position");

  const closed = "# 标题\n```\n~~~\n代码\n```\n正文\n";
  assertUnchanged(closed, run(closed, [insertOp(OP_A, 4, "代码")]), "failed", "unsafe_position");
  assertApplied(
    run(closed, [insertOp(OP_A, 5, "```")]),
    `# 标题\n\`\`\`\n~~~\n代码\n\`\`\`\n\n${link(OP_A)}\n\n正文\n`
  );

  // 长围栏只认不短于开头的同种符号：```` 里的 ``` 不算闭合。
  const long = "````\n```\n代码\n````\n正文\n";
  assertUnchanged(long, run(long, [insertOp(OP_A, 3, "代码")]), "failed", "unsafe_position");
  assert.equal(run(long, [insertOp(OP_A, 4, "````")]).result.outcome, "applied");
  // ```code``` 是行内代码，不开围栏。
  const inline = "```code```\n正文\n";
  assert.equal(run(inline, [insertOp(OP_A, 2, "正文")]).result.outcome, "applied");
});

test("executor fails with unsafe_position for a replace range that cuts into a code fence", () => {
  const data = "## 结论\n```\n代码\n```\n正文\n";
  assertUnchanged(
    data,
    run(data, [replaceOp(OP_M, 3, "代码", 5, "正文", "新内容")]),
    "failed",
    "unsafe_position"
  );
  // 整段围栏都在范围里是可以的。
  assert.equal(run(data, [replaceOp(OP_M, 2, "```", 5, "正文", "新内容")]).result.outcome, "applied");
});

test("executor fails with unsafe_position inside the properties block", () => {
  const data = "---\ntitle: 示例\ntags: [a]\n---\n# 标题\n正文\n";
  assertUnchanged(data, run(data, [insertOp(OP_A, 2, "title: 示例")]), "failed", "unsafe_position");
  assertUnchanged(data, run(data, [insertOp(OP_A, 1, "---")]), "failed", "unsafe_position");
  assertUnchanged(
    data,
    run(data, [replaceOp(OP_M, 4, "---", 5, "# 标题", "新内容")]),
    "failed",
    "unsafe_position"
  );
  assertApplied(
    run(data, [insertOp(OP_A, 4, "---")]),
    `---\ntitle: 示例\ntags: [a]\n---\n\n${link(OP_A)}\n\n# 标题\n正文\n`
  );
  const unclosed = "---\ntitle: 示例\n# 标题\n正文\n";
  assertUnchanged(unclosed, run(unclosed, [insertOp(OP_A, 4, "正文")]), "failed", "unsafe_position");
});

// ---------------------------------------------------------------- 非法步骤

test("executor rejects invalid steps with invalid_step and writes nothing", () => {
  const good = insertOp(OP_A, 1, "# 标题");
  const cases: { name: string; step: WritebackStep }[] = [
    { name: "empty ops", step: stepFor(BASE, []) },
    { name: "missing own marker", step: stepFor(BASE, [{ ...good, text: "> [!info] 没有标记" }]) },
    {
      name: "marker op with a non-blank line lacking the marker",
      step: stepFor(BASE, [{ ...good, text: `${link(OP_A)}\n第二行没有标记` }])
    },
    { name: "note_path mismatch", step: stepFor(BASE, [{ ...good, note_path: "别的/笔记.md" }]) },
    {
      name: "replace_lines without end_line",
      step: stepFor(BASE, [{ ...replaceOp(OP_M, 2, "第一段 alpha。", 3, "- 列表项", "新"), end_line: null }])
    },
    {
      name: "replace_lines with end_line before line",
      step: stepFor(BASE, [replaceOp(OP_M, 3, "- 列表项", 2, "第一段 alpha。", "新")])
    },
    {
      name: "merge_body whose first non-blank line lacks the marker",
      step: stepFor(BASE, [{ ...replaceOp(OP_M, 2, "第一段 alpha。", 2, "第一段 alpha。", "新"), text: `新内容\n${mergedHead(OP_M)}` }])
    },
    { name: "duplicate op_id", step: stepFor(BASE, [good, { ...good, line: 2, line_text: "第一段 alpha。" }]) },
    { name: "malformed op_id", step: stepFor(BASE, [{ ...good, op_id: "op_AAAAAAAAAAA1", text: "x %%ks:op_AAAAAAAAAAA1%%" }]) },
    {
      name: "text carrying another op's marker",
      step: stepFor(BASE, [{ ...good, text: `${link(OP_A)} ${markerToken(OP_OTHER)}` }])
    },
    { name: "script tag", step: stepFor(BASE, [{ ...good, text: `${link(OP_A)} <SCRIPT>` }]) },
    { name: "text over 20000 characters", step: stepFor(BASE, [{ ...good, text: `${link(OP_A)}${"字".repeat(20000)}` }]) },
    {
      name: "astral characters count as two UTF-16 units",
      step: stepFor(BASE, [{ ...good, text: `${link(OP_A)}${"😀".repeat(10000)}` }])
    },
    { name: "unrendered draft placeholder", step: stepFor(BASE, [{ ...good, text: `${link(OP_A)} {{draft}}` }]) },
    { name: "blank line_text for line >= 1", step: stepFor(BASE, [{ ...good, line_text: " " }]) },
    {
      name: "marker line as end_text",
      step: stepFor(BASE, [{ ...replaceOp(OP_M, 2, "第一段 alpha。", 3, "- 列表项", "新"), end_text: link(OP_OTHER) }])
    },
    { name: "multi-line line_text", step: stepFor(BASE, [{ ...good, line_text: "# 标题\n第一段 alpha。" }]) },
    { name: "line 0 with a non-empty line_text", step: stepFor(BASE, [{ ...good, line: 0, line_text: "# 标题" }]) },
    { name: "insert_after carrying end_line", step: stepFor(BASE, [{ ...good, end_line: 2 }]) },
    { name: "negative line", step: stepFor(BASE, [{ ...good, line: -1 }]) },
    { name: "unknown primitive", step: stepFor(BASE, [{ ...good, primitive: "delete_lines" as never }]) },
    { name: "unknown kind", step: stepFor(BASE, [{ ...good, kind: "tag" as never }]) },
    {
      name: "link op with replace_lines",
      step: stepFor(BASE, [{ ...replaceOp(OP_M, 2, "第一段 alpha。", 3, "- 列表项", "新"), kind: "link", text: link(OP_M) }])
    },
    {
      name: "merge_body op with insert_after",
      step: stepFor(BASE, [insertOp(OP_M, 1, "# 标题", `${mergedHead(OP_M)}\n新增的正文`, "merge_body")])
    },
    { name: "malformed base fingerprint", step: { ...stepFor(BASE, [good]), base_fingerprint: "sha256:abc" } }
  ];
  for (const { name, step } of cases) {
    const execution = executeStepOnText(BASE, step);
    assert.equal(execution.result.outcome, "failed", name);
    assert.equal(execution.result.error_code, "invalid_step", `${name}: ${JSON.stringify(execution.result)}`);
    assert.equal(execution.text, BASE, name);
  }
  // 长度按 UTF-16 码元计（和后端 text_length() 一致）：正好 20000 可以。
  const filler = "字".repeat(20000 - link(OP_A).length);
  assert.equal(run(BASE, [{ ...good, text: `${link(OP_A)}${filler}` }]).result.outcome, "applied");
});

// ---------------------------------------------------------------- 只加标记不改指纹、自检

test("executor keeps base_fingerprint for steps without replace_lines", () => {
  const data = "\uFEFF# 标题\r\n\r\n正文一\r\n- 列表\r\n## 小节\r\n正文二";
  const ops = [
    insertOp(OP_A, 0, ""),
    insertOp(OP_B, 2, "正文一", supersede(OP_B), "supersede_marker"),
    insertOp(OP_C, 5, "正文二", `> [!info] 这一节已合并到 [[旧笔记#结论]] ${markerToken(OP_C)}`, "merged_marker")
  ];
  const execution = run(data, ops);
  assert.equal(execution.result.outcome, "applied");
  assert.equal(fingerprint(execution.text), fingerprint(data));
  assert.equal(execution.result.after_fingerprint, execution.result.observed_fingerprint);
});

test("executor rejects merge_body with insert_after as invalid_step before it could change the fingerprint", () => {
  // 这类步骤以前要靠第 8 条自检拦成 internal；现在校验阶段就拦下，自检只剩最后一道保险。
  const ops = [insertOp(OP_M, 1, "# 标题", `${mergedHead(OP_M)}\n新增的正文`, "merge_body")];
  assertUnchanged(BASE, run(BASE, ops), "failed", "invalid_step");
});

// ---------------------------------------------------------------- 随机用例

function mulberry32(seed: number): () => number {
  let state = seed >>> 0;
  return () => {
    state = (state + 0x6d2b79f5) >>> 0;
    let value = state;
    value = Math.imul(value ^ (value >>> 15), value | 1);
    value ^= value + Math.imul(value ^ (value >>> 7), value | 61);
    return ((value ^ (value >>> 14)) >>> 0) / 4294967296;
  };
}

function isSubsequenceWithExtras(original: string[], result: string[], isExtra: (line: string) => boolean): boolean {
  let index = 0;
  for (const line of result) {
    if (index < original.length && line === original[index]) {
      index += 1;
    } else if (!isExtra(line)) {
      return false;
    }
  }
  return index === original.length;
}

test("executor random cases: markers once, fingerprint kept, rerun is a no-op, original lines intact", () => {
  const random = mulberry32(20261201);
  const pick = <T>(items: T[]): T => items[Math.floor(random() * items.length)];
  const hex = (prefix: string): string => {
    let value = prefix;
    while (value.length < 12) {
      value += "0123456789abcdef"[Math.floor(random() * 16)];
    }
    return value;
  };
  const contentLines = [
    (n: number) => `# 标题 ${n}`,
    (n: number) => `## 小节 ${n}`,
    (n: number) => `正文 ${n} alpha。`,
    (n: number) => `- 列表项 ${n}`,
    (n: number) => `1. 第 ${n} 步`,
    (n: number) => `> 引用 ${n}`,
    (n: number) => `混合 text ${n} 😀 行尾空格 `
  ];
  const blankLines = ["", "", " ", "\t", "\u3000", "  \t"];
  const kinds: OpKind[] = ["link", "supersede_marker", "merged_marker"];

  const caseCount = 300;
  for (let caseIndex = 0; caseIndex < caseCount; caseIndex += 1) {
    const eol = random() < 0.3 ? "\r\n" : "\n";
    const physical: string[] = [];
    const size = 1 + Math.floor(random() * 12);
    for (let index = 0; index < size; index += 1) {
      const roll = random();
      if (roll < 0.55) {
        physical.push(pick(contentLines)(index));
      } else if (roll < 0.85) {
        physical.push(pick(blankLines));
      } else {
        physical.push(`> [!info] 早先的标记 ${index} %%ks:op_${hex("e")}%%`);
      }
    }
    if (!physical.some((line) => !isBlankLine(line) && !line.includes("%%ks:"))) {
      physical.push("保底正文");
    }
    let data = physical.join(eol);
    if (random() < 0.6) {
      data += eol;
    }
    if (random() < 0.2) {
      data = `\uFEFF${data}`;
    }

    const logical = logicalLines(data);
    const opCount = 1 + Math.floor(random() * 4);
    const ops: WritebackOp[] = [];
    for (let index = 0; index < opCount; index += 1) {
      const opId = `op_${hex("a")}`;
      const line = Math.floor(random() * (logical.length + 1));
      const kind = pick(kinds);
      let text = `> [!info] 随机 ${caseIndex}-${index} ${markerToken(opId)}`;
      if (random() < 0.2) {
        text = `\n${text}\n${pick(blankLines)}`;
      }
      ops.push(insertOp(opId, line, line === 0 ? "" : logical[line - 1].text, text, kind));
    }
    const label = `case ${caseIndex}: ${JSON.stringify(data)} ${JSON.stringify(ops.map((op) => op.line))}`;
    const step = stepFor(data, ops);

    const first = executeStepOnText(data, step);
    assert.equal(first.result.outcome, "applied", `${label} ${JSON.stringify(first.result)}`);
    const tokens = ops.map((op) => markerToken(op.op_id));
    for (const token of tokens) {
      assert.equal(countOccurrences(first.text, token), 1, label);
    }
    assert.equal(fingerprint(first.text), step.base_fingerprint, label);

    const second = executeStepOnText(first.text, step);
    assert.equal(second.result.outcome, "already_applied", label);
    assert.equal(second.text, first.text, label);

    assert.deepEqual(
      logicalLines(first.text).map((line) => line.text),
      logical.map((line) => line.text),
      label
    );
    assert.ok(
      isSubsequenceWithExtras(
        normalizedPhysicalLines(data),
        normalizedPhysicalLines(first.text),
        (line) => isBlankLine(line) || tokens.some((token) => line.includes(token))
      ),
      `${label}: original physical lines must survive in order`
    );
    assert.equal(first.text.startsWith("\uFEFF"), data.startsWith("\uFEFF"), label);
    assert.equal(countOccurrences(first.text, "\uFEFF"), countOccurrences(data, "\uFEFF"), label);
    assert.equal(first.text.endsWith("\n"), data.endsWith("\n"), label);
    if (eol === "\r\n") {
      assert.equal(first.text.replaceAll("\r\n", "").includes("\n"), false, label);
    } else {
      assert.equal(first.text.includes("\r"), false, label);
    }

    // 一步写完 = 按 ops 顺序逐个单独写。
    let sequential = data;
    for (const op of ops) {
      const single = executeStepOnText(sequential, stepFor(data, [op]));
      assert.equal(single.result.outcome, "applied", label);
      sequential = single.text;
    }
    assert.equal(sequential, first.text, label);
  }
});

// ---------------------------------------------------------------- 包装层（假 App）

function createFakeTFile(vaultPath: string): Record<string, unknown> {
  return {
    path: vaultPath,
    basename: path.posix.basename(vaultPath).replace(/\.(md|markdown)$/i, ""),
    extension: path.posix.extname(vaultPath).replace(/^\./, ""),
    stat: {}
  };
}

interface FakeVaultOptions {
  /** 模拟 Obsidian 重跑回调：拿到第一次的输出和原文，返回第二次回调看到的内容。 */
  secondCall?: (firstOutput: string, original: string) => string;
  /** 让回调在里面抛异常（传进去的 data 不是字符串）。 */
  breakCallback?: boolean;
  /** process 自己失败，不调用回调。 */
  failProcess?: boolean;
}

function createFakeVault(
  files: Record<string, string>,
  options: FakeVaultOptions = {}
): { app: App; read: (vaultPath: string) => string | undefined; callbackCalls: () => number } {
  const store = new Map(Object.entries(files));
  let calls = 0;
  const app = {
    vault: {
      getAbstractFileByPath: (vaultPath: string) => (store.has(vaultPath) ? createFakeTFile(vaultPath) : null),
      // 照 Vault.process 的语义：读 → 调回调 → 写回调的返回值。
      process: async (file: { path: string }, fn: (data: string) => string) => {
        if (options.failProcess) {
          throw new Error("disk is not available");
        }
        const current = store.get(file.path) ?? "";
        calls += 1;
        let output = fn(options.breakCallback ? (null as unknown as string) : current);
        if (options.secondCall) {
          calls += 1;
          output = fn(options.secondCall(output, current));
        }
        store.set(file.path, output);
        return output;
      }
    }
  } as unknown as App;
  return { app, read: (vaultPath) => store.get(vaultPath), callbackCalls: () => calls };
}

test("runWritebackStep writes through one Vault.process call", async () => {
  const vault = createFakeVault({ [NOTE_PATH]: BASE });
  const result = await runWritebackStep(vault.app, stepFor(BASE, [insertOp(OP_A, 3, "- 列表项")]));
  assert.equal(result.outcome, "applied");
  assert.equal(result.observed_fingerprint, fingerprint(BASE));
  assert.equal(result.after_fingerprint, fingerprint(BASE));
  assert.equal(vault.read(NOTE_PATH), `# 标题\n\n第一段 alpha。\n- 列表项\n\n${link(OP_A)}\n\n## 小节\n正文 beta。\n`);
  assert.equal(vault.callbackCalls(), 1);

  const again = await runWritebackStep(vault.app, stepFor(BASE, [insertOp(OP_A, 3, "- 列表项")]));
  assert.equal(again.outcome, "already_applied");
  assert.equal(countOccurrences(vault.read(NOTE_PATH) ?? "", markerToken(OP_A)), 1);
});

test("runWritebackStep reports note_not_found when the note is missing", async () => {
  const vault = createFakeVault({ "别的.md": BASE });
  const result = await runWritebackStep(vault.app, stepFor(BASE, [insertOp(OP_A, 1, "# 标题")]));
  assert.equal(result.outcome, "failed");
  assert.equal(result.error_code, "note_not_found");
  assert.equal(vault.read("别的.md"), BASE);
  assert.equal(vault.callbackCalls(), 0);
});

test("runWritebackStep reports exception when the callback throws and leaves the file unchanged", async () => {
  const vault = createFakeVault({ [NOTE_PATH]: BASE }, { breakCallback: true });
  const result = await runWritebackStep(vault.app, stepFor(BASE, [insertOp(OP_A, 1, "# 标题")]));
  assert.equal(result.outcome, "failed");
  assert.equal(result.error_code, "exception");
  assert.ok(result.error);
  assert.equal(vault.read(NOTE_PATH), BASE);

  const broken = createFakeVault({ [NOTE_PATH]: BASE }, { failProcess: true });
  const failedProcess = await runWritebackStep(broken.app, stepFor(BASE, [insertOp(OP_A, 1, "# 标题")]));
  assert.equal(failedProcess.error_code, "exception");
  assert.equal(broken.read(NOTE_PATH), BASE);
});

test("runWritebackStep follows the last callback when Vault.process calls it twice", async () => {
  // 第二次回调前用户改了正文：以第二次为准 → stale，文件就是用户的版本。
  const userEdit = BASE.replace("正文 beta。", "正文 beta，刚改的。");
  const edited = createFakeVault({ [NOTE_PATH]: BASE }, { secondCall: () => userEdit });
  const staleResult = await runWritebackStep(edited.app, stepFor(BASE, [insertOp(OP_A, 1, "# 标题")]));
  assert.equal(edited.callbackCalls(), 2);
  assert.equal(staleResult.outcome, "stale");
  assert.equal(staleResult.observed_fingerprint, fingerprint(userEdit));
  assert.equal(edited.read(NOTE_PATH), userEdit);

  // 第二次看到的是第一次已经写好的内容 → already_applied，标记只有一份。
  const replayed = createFakeVault({ [NOTE_PATH]: BASE }, { secondCall: (firstOutput) => firstOutput });
  const replayResult = await runWritebackStep(replayed.app, stepFor(BASE, [insertOp(OP_A, 1, "# 标题")]));
  assert.equal(replayResult.outcome, "already_applied");
  assert.equal(countOccurrences(replayed.read(NOTE_PATH) ?? "", markerToken(OP_A)), 1);

  // 第一次看到别人改过的内容（stale），第二次看到原样：以第二次为准 → applied。
  const recovered = createFakeVault({ [NOTE_PATH]: userEdit }, { secondCall: () => BASE });
  const appliedResult = await runWritebackStep(recovered.app, stepFor(BASE, [insertOp(OP_A, 1, "# 标题")]));
  assert.equal(appliedResult.outcome, "applied");
  assert.equal(recovered.read(NOTE_PATH), `# 标题\n\n${link(OP_A)}\n\n第一段 alpha。\n- 列表项\n\n## 小节\n正文 beta。\n`);
});

test("runWritebackStep rejects an invalid step before touching the vault", async () => {
  const vault = createFakeVault({ [NOTE_PATH]: BASE });
  const result = await runWritebackStep(vault.app, stepFor(BASE, []));
  assert.equal(result.outcome, "failed");
  assert.equal(result.error_code, "invalid_step");
  assert.equal(vault.callbackCalls(), 0);
});
