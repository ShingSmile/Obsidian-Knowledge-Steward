import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { readFileSync } from "node:fs";
import test from "node:test";

import {
  canonicalize,
  containsMarker,
  fingerprint,
  isBlankLine,
  isMarkerLine,
  logicalLines,
  markerToken
} from "./fingerprint.ts";

// 两端共用的测试向量（backend/tests/fixtures/writeback_vectors.json，只读）。
const VECTORS_URL = new URL("../../../backend/tests/fixtures/writeback_vectors.json", import.meta.url);

interface FingerprintCase {
  name: string;
  text: string;
  logical_lines: { n: number; physical: number; text: string }[];
  canonical: string;
  fingerprint: string;
}

interface OpIdCase {
  proposal_id: string;
  item_id: string;
  note_path: string;
  op_id: string;
  marker: string;
}

interface Vectors {
  version: number;
  fingerprint_cases: FingerprintCase[];
  equal_fingerprint_groups: string[][];
  distinct_from_plain_lf: string[];
  op_id_cases: OpIdCase[];
}

const vectors = JSON.parse(readFileSync(VECTORS_URL, "utf8")) as Vectors;
const casesByName = new Map(vectors.fingerprint_cases.map((entry) => [entry.name, entry]));

test("vector file is version 1 and has fingerprint cases", () => {
  assert.equal(vectors.version, 1);
  assert.ok(vectors.fingerprint_cases.length >= 10);
});

test("every fingerprint vector reproduces logical_lines, canonical and fingerprint", () => {
  for (const entry of vectors.fingerprint_cases) {
    assert.deepEqual(logicalLines(entry.text), entry.logical_lines, `${entry.name}: logical_lines`);
    assert.equal(canonicalize(entry.text), entry.canonical, `${entry.name}: canonical`);
    assert.equal(fingerprint(entry.text), entry.fingerprint, `${entry.name}: fingerprint`);
  }
});

test("equal_fingerprint_groups are equal inside each group", () => {
  for (const group of vectors.equal_fingerprint_groups) {
    const prints = group.map((name) => {
      const entry = casesByName.get(name);
      assert.ok(entry, `missing vector ${name}`);
      return fingerprint(entry.text);
    });
    for (const value of prints) {
      assert.equal(value, prints[0], `group ${group.join(",")}`);
    }
  }
});

test("distinct_from_plain_lf cases differ from the plain_lf baseline", () => {
  const baseline = fingerprint(casesByName.get("plain_lf")!.text);
  for (const name of vectors.distinct_from_plain_lf) {
    const entry = casesByName.get(name);
    assert.ok(entry, `missing vector ${name}`);
    assert.notEqual(fingerprint(entry.text), baseline, name);
  }
});

test("op_id_cases: markerToken builds the marker and containsMarker finds it anywhere in a line", () => {
  for (const entry of vectors.op_id_cases) {
    // 编号由后端生成；这里顺便核对向量自身的推导，确认标记串格式一致。
    const derived = "op_" + createHash("sha256")
      .update(`${entry.proposal_id}:${entry.item_id}:${entry.note_path}`, "utf8")
      .digest("hex")
      .slice(0, 12);
    assert.equal(derived, entry.op_id);
    assert.equal(markerToken(entry.op_id), entry.marker);

    const note = `# 标题\n\n> [!info] 相关：[[别的笔记]] —— 说明 ${entry.marker}\n正文\n`;
    assert.equal(containsMarker(note, entry.op_id), true);
    assert.equal(containsMarker(`句子中间 ${entry.marker} 也算`, entry.op_id), true);
    assert.equal(containsMarker("# 标题\n正文\n", entry.op_id), false);
    assert.equal(isMarkerLine(`前缀 ${entry.marker}`), true);
  }
  assert.equal(containsMarker("%%ks:op_0123456789ab%%", "op_0123456789ac"), false);
});

test("blank lines are only space, tab and ideographic space; marker lines need 12 lowercase hex digits", () => {
  assert.equal(isBlankLine(""), true);
  assert.equal(isBlankLine(" \t\u3000"), true);
  assert.equal(isBlankLine("\u00A0"), false);
  assert.equal(isBlankLine("\u2028"), false);
  assert.equal(isBlankLine("\uFEFF"), false);
  assert.equal(isBlankLine("\r"), false);
  assert.equal(isMarkerLine("x %%ks:op_0123456789ab%% y"), true);
  assert.equal(isMarkerLine("%%ks:op_0123456789AB%%"), false);
  assert.equal(isMarkerLine("%%ks:op_0123456789a%%"), false);
  assert.equal(isMarkerLine("%%ks:op_0123456789abc%%"), false);
});
