import type { App, TFile } from "obsidian";

import {
  OP_ID_PATTERN,
  fingerprint,
  isBlankLine,
  isMarkerLine,
  logicalLines,
  markerToken,
  normalizedPhysicalLines,
  type LogicalLine
} from "./fingerprint.ts";
import type { StepAckRequest, StepErrorCode, WritebackOp, WritebackStep } from "./relationContracts.ts";

// 关系提案的步骤执行器（W2 卡 14.3）。一步 = 一篇笔记 = 一次 Vault.process；
// 全部判断都在回调里，顺序固定：校验 → 找操作编号 → 比指纹 → 核对定位 → 重叠 → 安全位置 → 写入 → 自检。
// 正常执行和崩溃恢复走同一段代码：先找编号再比指纹，所以重复执行不会把笔记改两次。
// 除了 applied，其余结果一律原样返回传入的 data。

/** 字段就是 StepAckRequest 的字段，可以直接拿去回报。 */
export type StepExecutionResult = StepAckRequest;

export interface StepTextExecution {
  text: string;
  result: StepExecutionResult;
}

const BOM = "\uFEFF";
// 按 UTF-16 码元计（JS 的 string.length），和后端 text_length() 一致。
const MAX_OP_TEXT_LENGTH = 20000;
const SCRIPT_PATTERN = /<\s*\/?\s*script/i;
const MARKER_PREFIX = "%%ks:op_";
const DRAFT_PLACEHOLDER = "{{draft}}";
const FINGERPRINT_PATTERN = /^fp1:[0-9a-f]{64}$/;
const OP_KINDS = new Set(["link", "supersede_marker", "merged_marker", "merge_body"]);
const MARKER_ONLY_KINDS = new Set(["link", "supersede_marker", "merged_marker"]);
// 属性区：开头放宽（"---" 后面跟空格也算），结尾只认正好 "---"。两边都往“多算属性区”的方向偏。
const FRONTMATTER_OPEN = /^---[ \t]*$/;
const FRONTMATTER_CLOSE = "---";
// 代码围栏：前缀允许缩进、引用块的 ">"，开头还允许列表标记；配对按“同一种符号、长度不短于开头”。
const FENCE_OPEN = /^[ \t>]*(?:(?:[-+*]|[0-9]{1,9}[.)])[ \t]+)?(`{3,}|~{3,})(.*)$/;
const FENCE_CLOSE = /^[ \t>]*(`{3,}|~{3,})[ \t]*$/;

interface WorkLine {
  content: string;
  eol: string;
  norm: string;
  /** null = 原文的行；否则是写入它的那组操作（同一定位行的插入共用一组）。 */
  group: string | null;
}

interface Frontmatter {
  openIndex: number;
  /** -1 表示没闭合。 */
  closeIndex: number;
}

class StepFailure extends Error {
  readonly code: StepErrorCode;

  constructor(code: StepErrorCode, message: string) {
    super(message);
    this.code = code;
  }
}

/** W2 卡 14.3 第 1 条：返回错误说明，合法时返回 null。 */
export function validateStep(step: WritebackStep): string | null {
  if (!isRecord(step)) {
    return "step must be an object";
  }
  if (typeof step.note_path !== "string" || step.note_path === "") {
    return "step.note_path must be a non-empty string";
  }
  if (typeof step.base_fingerprint !== "string" || !FINGERPRINT_PATTERN.test(step.base_fingerprint)) {
    return "step.base_fingerprint must look like fp1:<64 hex>";
  }
  if (!Array.isArray(step.ops) || step.ops.length === 0) {
    return "step.ops must be a non-empty array";
  }
  const seenOpIds = new Set<string>();
  for (let index = 0; index < step.ops.length; index += 1) {
    const op = step.ops[index] as WritebackOp;
    const label = `ops[${index}]`;
    if (!isRecord(op)) {
      return `${label} must be an object`;
    }
    if (typeof op.op_id !== "string" || !OP_ID_PATTERN.test(op.op_id)) {
      return `${label}.op_id must look like op_<12 hex>`;
    }
    if (seenOpIds.has(op.op_id)) {
      return `${label}.op_id ${op.op_id} appears more than once`;
    }
    seenOpIds.add(op.op_id);
    if (typeof op.item_id !== "string") {
      return `${label}.item_id must be a string`;
    }
    if (op.note_path !== step.note_path) {
      return `${label}.note_path does not match step.note_path`;
    }
    if (!OP_KINDS.has(op.kind)) {
      return `${label}.kind is not a known kind`;
    }
    if (!Number.isInteger(op.line) || op.line < 0) {
      return `${label}.line must be a non-negative integer`;
    }
    if (typeof op.line_text !== "string") {
      return `${label}.line_text must be a string`;
    }
    if (op.primitive === "insert_after") {
      if (op.end_line !== undefined && op.end_line !== null) {
        return `${label}: insert_after must not carry end_line`;
      }
      if (op.end_text !== undefined && op.end_text !== null) {
        return `${label}: insert_after must not carry end_text`;
      }
      if (op.line === 0 && op.line_text !== "") {
        return `${label}: insert_after with line 0 must have an empty line_text`;
      }
    } else if (op.primitive === "replace_lines") {
      if (!Number.isInteger(op.end_line) || typeof op.end_text !== "string") {
        return `${label}: replace_lines needs an integer end_line and a string end_text`;
      }
      if (op.line < 1 || op.line > (op.end_line as number)) {
        return `${label}: replace_lines needs 1 <= line <= end_line`;
      }
      if (!isLogicalLineText(op.end_text)) {
        return `${label}.end_text must be a single non-blank, non-marker line`;
      }
    } else {
      return `${label}.primitive is not a known primitive`;
    }
    // 只加标记的操作绝不能替换正文；合并稿只能整段替换。
    const expectedPrimitive = op.kind === "merge_body" ? "replace_lines" : "insert_after";
    if (op.primitive !== expectedPrimitive) {
      return `${label}: a ${op.kind} op must use ${expectedPrimitive}`;
    }
    if (op.line >= 1 && !isLogicalLineText(op.line_text)) {
      return `${label}.line_text must be a single non-blank, non-marker line`;
    }
    const textError = validateOpText(op);
    if (textError) {
      return `${label}: ${textError}`;
    }
  }
  return null;
}

/** 纯函数：字符串进，字符串和结果出。除了 applied，返回的 text 就是传入的 data。 */
export function executeStepOnText(data: string, step: WritebackStep): StepTextExecution {
  const validationError = validateStep(step);
  if (validationError) {
    return unchanged(data, failed("invalid_step", validationError, fingerprint(data)));
  }
  const ops = step.ops;

  for (const op of ops) {
    if (data.includes(markerToken(op.op_id))) {
      return unchanged(data, { outcome: "already_applied", observed_fingerprint: fingerprint(data) });
    }
  }

  const observed = fingerprint(data);
  if (observed !== step.base_fingerprint) {
    return unchanged(data, { outcome: "stale", observed_fingerprint: observed });
  }

  const logical = logicalLines(data);
  const norms = normalizedPhysicalLines(data);
  try {
    checkAnchors(ops, logical);
    checkOverlap(ops);
    checkSafePositions(ops, logical, norms);
    const text = applyOps(data, ops, logical, norms);

    for (const op of ops) {
      if (!text.includes(markerToken(op.op_id))) {
        throw new StepFailure("internal", `self-check: marker of ${op.op_id} is missing after writing`);
      }
    }
    const after = fingerprint(text);
    const hasReplace = ops.some((op) => op.primitive === "replace_lines");
    if (!hasReplace && after !== step.base_fingerprint) {
      throw new StepFailure("internal", "self-check: a step without replace_lines changed the fingerprint");
    }
    return {
      text,
      result: { outcome: "applied", observed_fingerprint: observed, after_fingerprint: after }
    };
  } catch (error) {
    if (error instanceof StepFailure) {
      return unchanged(data, failed(error.code, error.message, observed));
    }
    throw error;
  }
}

/** 薄包装：按 note_path 找文件，用一次 Vault.process 跑纯函数。 */
export async function runWritebackStep(app: App, step: WritebackStep): Promise<StepExecutionResult> {
  try {
    const validationError = validateStep(step);
    if (validationError) {
      return failed("invalid_step", validationError);
    }
    const file = app.vault.getAbstractFileByPath(step.note_path);
    if (!isVaultFileLike(file)) {
      return failed("note_not_found", `Note was not found in the current vault: ${step.note_path}`);
    }
    // 回调可能被调用多次（Obsidian 发现内容在两次读写之间变了会重来），以最后一次为准。
    const last: { result: StepExecutionResult | null } = { result: null };
    await app.vault.process(file, (data: string) => {
      last.result = null;
      const execution = executeStepOnText(data, step);
      last.result = execution.result;
      return execution.text;
    });
    if (last.result === null) {
      return failed("internal", "Vault.process returned without running the step");
    }
    return last.result;
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    return failed("exception", message);
  }
}

// ---------------------------------------------------------------- 校验

function validateOpText(op: WritebackOp): string | null {
  const text = op.text;
  if (typeof text !== "string") {
    return "text must be a string";
  }
  if (text.length > MAX_OP_TEXT_LENGTH) {
    return `text is longer than ${MAX_OP_TEXT_LENGTH} characters`;
  }
  if (SCRIPT_PATTERN.test(text)) {
    return "text must not contain <script";
  }
  if (text.includes(DRAFT_PLACEHOLDER)) {
    return `text still contains ${DRAFT_PLACEHOLDER}`;
  }
  const token = markerToken(op.op_id);
  if (!text.includes(token)) {
    return "text does not contain its own marker";
  }
  // 定稿里的 "%%ks:op_" 只能是本操作自己的标记串（模板只带自己的编号，用户的稿子里不许有）。
  // 否则别的步骤会在这篇笔记里“找到自己的编号”而误判成已经写过。
  for (let at = text.indexOf(MARKER_PREFIX); at >= 0; at = text.indexOf(MARKER_PREFIX, at + 1)) {
    if (!text.startsWith(token, at)) {
      return "text contains a %%ks:op_ string that is not its own marker";
    }
  }
  const nonBlank = splitTextLines(text).filter((line) => !isBlankLine(line));
  if (MARKER_ONLY_KINDS.has(op.kind)) {
    if (nonBlank.some((line) => !line.includes(token))) {
      return `every non-blank line of a ${op.kind} op must carry its marker`;
    }
  } else if (nonBlank.length === 0 || !nonBlank[0].includes(token)) {
    return "the first non-blank line of a merge_body op must carry its marker";
  }
  return null;
}

/** line >= 1 的定位原文必须长得像逻辑行：单行、不是空行、不是标记行。 */
function isLogicalLineText(text: string): boolean {
  return !text.includes("\n") && !isBlankLine(text) && !isMarkerLine(text);
}

// ---------------------------------------------------------------- 定位、重叠、安全位置

function checkAnchors(ops: WritebackOp[], logical: LogicalLine[]): void {
  for (const op of ops) {
    if (op.primitive === "insert_after" && op.line === 0) {
      if (logical.length > 0 && FRONTMATTER_OPEN.test(logical[0].text)) {
        throw new StepFailure(
          "anchor_mismatch",
          `${op.op_id}: cannot insert at the top of a note that starts with a properties block`
        );
      }
      continue;
    }
    if (!logicalLineMatches(logical, op.line, op.line_text)) {
      throw new StepFailure("anchor_mismatch", `${op.op_id}: logical line ${op.line} does not match line_text`);
    }
    if (op.primitive === "replace_lines") {
      const endLine = op.end_line as number;
      if (!logicalLineMatches(logical, endLine, op.end_text as string)) {
        throw new StepFailure("anchor_mismatch", `${op.op_id}: logical line ${endLine} does not match end_text`);
      }
    }
  }
}

function logicalLineMatches(logical: LogicalLine[], line: number, expected: string): boolean {
  return line >= 1 && line <= logical.length && logical[line - 1].text === expected;
}

function checkOverlap(ops: WritebackOp[]): void {
  for (let i = 0; i < ops.length; i += 1) {
    const range = ops[i];
    if (range.primitive !== "replace_lines") {
      continue;
    }
    const start = range.line;
    const end = range.end_line as number;
    for (let j = 0; j < ops.length; j += 1) {
      if (j === i) {
        continue;
      }
      const other = ops[j];
      const otherStart = other.line;
      const otherEnd = other.primitive === "replace_lines" ? (other.end_line as number) : other.line;
      if (otherStart <= end && start <= otherEnd) {
        throw new StepFailure(
          "overlap",
          `${other.op_id} (line ${otherStart}) falls inside the range ${start}..${end} replaced by ${range.op_id}`
        );
      }
    }
  }
}

function checkSafePositions(ops: WritebackOp[], logical: LogicalLine[], norms: string[]): void {
  const frontmatter = detectFrontmatter(logical, norms);
  const fenceStart = frontmatter ? (frontmatter.closeIndex < 0 ? norms.length : frontmatter.closeIndex + 1) : 0;
  const fenceOpenAfter = computeFenceOpenAfter(norms, fenceStart);

  // gap = 插在物理行下标 gap 之后（-1 = 文件最前）。
  const gapProblem = (gap: number): string | null => {
    if (frontmatter && (frontmatter.closeIndex < 0 || gap < frontmatter.closeIndex)) {
      return "the properties block";
    }
    if (gap >= 0 && fenceOpenAfter[gap]) {
      return "an unclosed code fence";
    }
    return null;
  };

  for (const op of ops) {
    let problem: string | null;
    if (op.primitive === "insert_after") {
      const anchor = op.line === 0 ? -1 : logical[op.line - 1].physical - 1;
      problem = gapProblem(anchor) ?? gapProblem(originalInsertionGap(norms, anchor));
    } else {
      const first = logical[op.line - 1].physical - 1;
      const last = logical[(op.end_line as number) - 1].physical - 1;
      problem = gapProblem(first - 1) ?? gapProblem(last);
    }
    if (problem) {
      throw new StepFailure("unsafe_position", `${op.op_id}: the target position is inside ${problem}`);
    }
  }
}

function detectFrontmatter(logical: LogicalLine[], norms: string[]): Frontmatter | null {
  if (logical.length === 0 || !FRONTMATTER_OPEN.test(logical[0].text)) {
    return null;
  }
  const openIndex = logical[0].physical - 1;
  for (let index = openIndex + 1; index < norms.length; index += 1) {
    if (norms[index] === FRONTMATTER_CLOSE) {
      return { openIndex, closeIndex: index };
    }
  }
  return { openIndex, closeIndex: -1 };
}

/** 每个物理行之后是否处在没闭合的代码围栏里。 */
function computeFenceOpenAfter(norms: string[], startIndex: number): boolean[] {
  const openAfter: boolean[] = new Array(norms.length).fill(false);
  let open: { ch: string; len: number } | null = null;
  for (let index = startIndex; index < norms.length; index += 1) {
    const line = norms[index];
    if (open === null) {
      const match = FENCE_OPEN.exec(line);
      // 反引号围栏的 info string 里不能有反引号（```code``` 是行内代码，不是围栏）。
      if (match && !(match[1][0] === "`" && match[2].includes("`"))) {
        open = { ch: match[1][0], len: match[1].length };
      }
    } else {
      const match = FENCE_CLOSE.exec(line);
      if (match && match[1][0] === open.ch && match[1].length >= open.len) {
        open = null;
      }
    }
    openAfter[index] = open !== null;
  }
  return openAfter;
}

/** 在原文上算 insert_after 的实际落点：anchor 之后紧跟的空行和标记行里最后一个标记行（没有就是 anchor）。 */
function originalInsertionGap(norms: string[], anchor: number): number {
  let gap = anchor;
  for (let index = anchor + 1; index < norms.length; index += 1) {
    if (isMarkerLine(norms[index])) {
      gap = index;
    } else if (!isBlankLine(norms[index])) {
      break;
    }
  }
  return gap;
}

// ---------------------------------------------------------------- 写入

function applyOps(data: string, ops: WritebackOp[], logical: LogicalLine[], norms: string[]): string {
  const raw = data.split("\n");
  const hasBom = raw[0].startsWith(BOM);
  const fileEol = raw.length > 1 && raw[0].endsWith("\r") ? "\r\n" : "\n";
  const work: WorkLine[] = raw.map((piece, index) => {
    let content = piece;
    let eol = "";
    if (index < raw.length - 1) {
      if (piece.endsWith("\r")) {
        content = piece.slice(0, -1);
        eol = "\r\n";
      } else {
        eol = "\n";
      }
    }
    if (index === 0 && hasBom) {
      content = content.slice(BOM.length);
    }
    return { content, eol, norm: norms[index], group: null };
  });

  // 定位行从大到小；同一定位行按 ops 里的先后（sort 是稳定的）。
  const order = ops.map((op, index) => ({ op, index }));
  order.sort((left, right) => right.op.line - left.op.line || left.index - right.index);

  // 大定位行先写，写入点都在小定位行的物理位置之后，所以原文行的下标在用到时还没变。
  for (const { op, index } of order) {
    if (op.primitive === "insert_after") {
      applyInsert(work, op, logical, fileEol);
    } else {
      applyReplace(work, op, logical, fileEol, `replace:${index}`);
    }
  }

  for (let index = 0; index < work.length - 1; index += 1) {
    if (work[index].eol === "") {
      // 原来的最后一行后面接了新行：补上换行（行尾已有一个 \r 的只补 \n）。
      work[index].eol = work[index].content.endsWith("\r") ? "\n" : fileEol;
    }
  }
  // 原文的最后一段（最后一个 "\n" 之后）永远没有换行；写完后最后一行也不带，结尾有无换行和原文一致。
  work[work.length - 1].eol = "";
  if (hasBom) {
    work[0].content = BOM + work[0].content;
  }
  return work.map((line) => line.content + line.eol).join("");
}

function applyInsert(work: WorkLine[], op: WritebackOp, logical: LogicalLine[], fileEol: string): void {
  const group = `insert:${op.line}`;
  const anchor = op.line === 0 ? -1 : logical[op.line - 1].physical - 1;
  // 只看原文的行和同一定位行刚插入的行；别的定位行写进来的行不算（它们一定在更后面）。
  let insertAt = anchor + 1;
  for (let index = anchor + 1; index < work.length; index += 1) {
    const line = work[index];
    if (line.group !== null && line.group !== group) {
      break;
    }
    if (isMarkerLine(line.norm)) {
      insertAt = index + 1;
    } else if (!isBlankLine(line.norm)) {
      break;
    }
  }
  const block = splitTextLines(op.text);
  const lines = padBlock(
    block.map((content) => newLine(content, fileEol, group)),
    insertAt > 0 ? work[insertAt - 1] : null,
    insertAt < work.length ? work[insertAt] : null,
    fileEol,
    group
  );
  work.splice(insertAt, 0, ...lines);
}

function applyReplace(
  work: WorkLine[],
  op: WritebackOp,
  logical: LogicalLine[],
  fileEol: string,
  group: string
): void {
  const first = logical[op.line - 1].physical - 1;
  const last = logical[(op.end_line as number) - 1].physical - 1;
  const lines = splitTextLines(op.text).map((content) => newLine(content, fileEol, group));
  // 范围内原有的标记行原样保留，接在新内容后面，各隔一个空行。
  for (const kept of work.slice(first, last + 1)) {
    if (isMarkerLine(kept.norm)) {
      lines.push(newLine("", fileEol, group));
      lines.push({ ...kept, group });
    }
  }
  const padded = padBlock(
    lines,
    first > 0 ? work[first - 1] : null,
    last + 1 < work.length ? work[last + 1] : null,
    fileEol,
    group
  );
  work.splice(first, last - first + 1, ...padded);
}

/** 前一行不是空行就在块前补一个空行；后一行存在且不是空行就在块后补一个。文件最前、文件末尾不补。 */
function padBlock(
  block: WorkLine[],
  previous: WorkLine | null,
  next: WorkLine | null,
  fileEol: string,
  group: string
): WorkLine[] {
  const result = block.slice();
  if (previous && !isBlankLine(previous.norm)) {
    result.unshift(newLine("", fileEol, group));
  }
  if (next && !isBlankLine(next.norm)) {
    result.push(newLine("", fileEol, group));
  }
  return result;
}

function newLine(content: string, eol: string, group: string): WorkLine {
  return { content, eol, norm: content, group };
}

/** 操作文本按 "\n" 切行，每行去掉行尾一个 "\r"，再去掉首尾的空行（块前后的空行由补空行规则决定）。 */
function splitTextLines(text: string): string[] {
  const lines = text.split("\n").map((line) => (line.endsWith("\r") ? line.slice(0, -1) : line));
  let start = 0;
  let end = lines.length;
  while (start < end && isBlankLine(lines[start])) {
    start += 1;
  }
  while (end > start && isBlankLine(lines[end - 1])) {
    end -= 1;
  }
  return lines.slice(start, end);
}

// ---------------------------------------------------------------- 小工具

function unchanged(data: string, result: StepExecutionResult): StepTextExecution {
  return { text: data, result };
}

function failed(code: StepErrorCode, error: string, observed?: string): StepExecutionResult {
  const result: StepExecutionResult = { outcome: "failed", error_code: code, error };
  if (observed !== undefined) {
    result.observed_fingerprint = observed;
  }
  return result;
}

function isRecord(value: unknown): value is Record<string, any> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function isVaultFileLike(value: unknown): value is TFile {
  return (
    typeof value === "object"
    && value !== null
    && typeof (value as { path?: unknown }).path === "string"
    && typeof (value as { basename?: unknown }).basename === "string"
    && typeof (value as { extension?: unknown }).extension === "string"
    && typeof (value as { stat?: unknown }).stat === "object"
    && (value as { stat?: unknown }).stat !== null
  );
}

