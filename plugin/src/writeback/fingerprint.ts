import { createHash } from "crypto";

// 笔记规范化与指纹（W2 卡 14.1）。后端 backend/app/writeback/fingerprint.py 是同一套规则，
// 两边都由 backend/tests/fixtures/writeback_vectors.json 锁住。
// 只用显式字符集和 ASCII 正则：不用 \s、trim()、splitlines 一类“各语言自带的空白定义”。

export const FINGERPRINT_PREFIX = "fp1:";
export const MARKER_PATTERN = /%%ks:op_[0-9a-f]{12}%%/;
export const OP_ID_PATTERN = /^op_[0-9a-f]{12}$/;

const BOM = "\uFEFF";

export interface LogicalLine {
  /** 逻辑行号，从 1 起。 */
  n: number;
  /** 物理行号（text.split("\n") 的下标 + 1）。 */
  physical: number;
  /** 去掉行尾一个 \r（第 1 行再去掉开头一个 BOM）之后的文本。 */
  text: string;
}

/** 物理行：按 "\n" 切开，每行去掉行尾的一个 "\r"，第 1 行去掉开头的一个 U+FEFF。 */
export function normalizedPhysicalLines(text: string): string[] {
  const lines = text.split("\n");
  for (let index = 0; index < lines.length; index += 1) {
    let line = lines[index];
    if (line.endsWith("\r")) {
      line = line.slice(0, -1);
    }
    if (index === 0 && line.startsWith(BOM)) {
      line = line.slice(BOM.length);
    }
    lines[index] = line;
  }
  return lines;
}

/** 空行：只由 " "、"\t"、"\u3000" 组成（含空串）。 */
export function isBlankLine(line: string): boolean {
  for (let index = 0; index < line.length; index += 1) {
    const ch = line[index];
    if (ch !== " " && ch !== "\t" && ch !== "\u3000") {
      return false;
    }
  }
  return true;
}

/** 标记行：行内任何位置含 %%ks:op_<12 位小写十六进制>%%。 */
export function isMarkerLine(line: string): boolean {
  return MARKER_PATTERN.test(line);
}

export function logicalLines(text: string): LogicalLine[] {
  const result: LogicalLine[] = [];
  const lines = normalizedPhysicalLines(text);
  for (let index = 0; index < lines.length; index += 1) {
    const line = lines[index];
    if (isBlankLine(line) || isMarkerLine(line)) {
      continue;
    }
    result.push({ n: result.length + 1, physical: index + 1, text: line });
  }
  return result;
}

export function canonicalize(text: string): string {
  return logicalLines(text).map((line) => line.text).join("\n");
}

export function fingerprint(text: string): string {
  return FINGERPRINT_PREFIX + createHash("sha256").update(canonicalize(text), "utf8").digest("hex");
}

export function markerToken(opId: string): string {
  return `%%ks:${opId}%%`;
}

/** 在整篇文本里找这个操作的标记串，不看位置。 */
export function containsMarker(text: string, opId: string): boolean {
  return text.includes(markerToken(opId));
}
