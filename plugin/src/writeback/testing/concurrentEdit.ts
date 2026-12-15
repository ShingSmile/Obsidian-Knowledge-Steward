import { createHash } from "crypto";

import { OP_ID_PATTERN, fingerprint, logicalLines, markerToken, normalizedPhysicalLines } from "../fingerprint.ts";
import type { StepOutcome, WritebackStep } from "../relationContracts.ts";
import { countOccurrences, plannedStepIndices, type ObservedState, type OpRef, type ProposalState } from "./faultInjection.ts";

// E7“批准之后笔记又被改动”的注入：纯函数部分。注入计划、按一步的第一个操作算出四种编辑各改在哪、
// 不变量 K1–K6 的核对、计数和最后那句总数。真实的后端进程、假 App 的包装和注入本身在
// scripts/writebackConcurrentEdit.ts；这里不读写文件、不连网络，只给脚本和单测用（不进插件的打包入口）。

// ---------------------------------------------------------------- 编辑、时刻和注入计划

/**
 * U1 改操作范围里的正文（行尾加一段文字）；U2 文末追加一行正文；
 * U3 定位行后面插一个空行；U4 定位行后面插一行别的提案的标记行。U1、U2 改指纹，U3、U4 不改。
 */
export type EditKind = "U1" | "U2" | "U3" | "U4";
/** T1 这一步的 Vault.process 被调用之前；T2 Vault.process 读出内容、调过一次回调之后、写之前。 */
export type EditMoment = "T1" | "T2";

export const EDIT_KINDS: readonly EditKind[] = ["U1", "U2", "U3", "U4"];
export const EDIT_MOMENTS: readonly EditMoment[] = ["T1", "T2"];

export const EDIT_LABELS: Record<EditKind, string> = {
  U1: "改操作范围里的正文：replace_lines 改范围里的一行（3 行以上取中间一行，否则第一行），insert_after 改定位行（line 0 改第一条逻辑行），在行尾加一段文字",
  U2: "在文末追加一行正文（非空、不带标记）",
  U3: "只加空行：紧跟在第一个操作的定位行后面插一个空行（line 0 时加在文末）",
  U4: "只加标记行：同样的位置插一行别的提案的互链（带一个不属于这份提案的操作标记）"
};

export const MOMENT_LABELS: Record<EditMoment, string> = {
  T1: "写入之前：编辑落在这一步的 Vault.process 被调用之前",
  T2: "读和写之间：Vault.process 读出内容、调一次回调（结果丢掉），这时编辑落盘，再重读、再调一次回调，写回第二次的返回值"
};

/** 改正文的两种（指纹变，期望这一步作废、不写）。 */
export function changesBody(edit: EditKind): boolean {
  return edit === "U1" || edit === "U2";
}

/** 表里一格：一种编辑 × 一个时刻。 */
export type EditCell = `${EditKind}${EditMoment}`;

export const EDIT_CELLS: readonly EditCell[] = EDIT_KINDS.flatMap((edit) =>
  EDIT_MOMENTS.map((moment) => `${edit}${moment}` as EditCell)
);

export function cellOf(edit: EditKind, moment: EditMoment): EditCell {
  return `${edit}${moment}`;
}

/** 表头里的写法：U1·T1。 */
export function cellTitle(cell: EditCell): string {
  return `${cell.slice(0, 2)}·${cell.slice(2)}`;
}

export interface PlannedEdit {
  fixture: string;
  /** 参照运行里步骤的下标（从 0 起，就是 seq）。 */
  stepIndex: number;
  edit: EditKind;
  moment: EditMoment;
}

/**
 * 确定的注入计划：按夹具、步骤、编辑（U1–U4）、时刻（T1、T2）的顺序，每一步 × 四种编辑 × 两个时刻。
 * quick 时每份夹具只要第一步和最后一步（和 W12 的 --quick 一样）。不用随机数。
 */
export function buildEditPlan(
  fixtures: ReadonlyArray<{ name: string; stepCount: number }>,
  options: { quick?: boolean } = {}
): PlannedEdit[] {
  const names = new Set<string>();
  const plan: PlannedEdit[] = [];
  for (const fixture of fixtures) {
    if (names.has(fixture.name)) {
      throw new Error(`fixture ${fixture.name} appears more than once`);
    }
    names.add(fixture.name);
    for (const stepIndex of plannedStepIndices(fixture.stepCount, options.quick ?? false)) {
      for (const edit of EDIT_KINDS) {
        for (const moment of EDIT_MOMENTS) {
          plan.push({ fixture: fixture.name, stepIndex, edit, moment });
        }
      }
    }
  }
  return plan;
}

/** 这一轮唯一的记号，写进注入的文字里，事后在笔记里找得到。 */
export function editToken(run: PlannedEdit): string {
  return `ce-${run.fixture}-s${run.stepIndex + 1}-${run.edit}-${run.moment}`;
}

// ---------------------------------------------------------------- 编辑落在哪、改成什么

/** U1 在行尾加的固定文字（后面再跟本轮的记号）。 */
export const U1_SUFFIX = "（批准之后用户又补了一句）";
/** U2 追加的那一行（后面再跟本轮的记号）。 */
export const U2_LINE = "批准之后用户在文末补的一行。";

/** 一个不属于这份提案的操作编号：由本轮记号算出来，撞上提案里的编号就换一个。 */
export function foreignOpId(token: string, knownOpIds: Iterable<string>): string {
  const known = new Set(knownOpIds);
  for (let salt = 0; ; salt += 1) {
    const hex = createHash("sha256").update(`foreign:${token}:${salt}`, "utf8").digest("hex").slice(0, 12);
    const opId = `op_${hex}`;
    if (!known.has(opId)) {
      return opId;
    }
  }
}

/** U4 插的那一行：样子像别的提案刚在这里写下的一条互链。 */
export function foreignMarkerLine(opId: string): string {
  if (!OP_ID_PATTERN.test(opId)) {
    throw new Error(`not an op id: ${opId}`);
  }
  return `> [!info] 相关：[[资料/另一份提案的笔记]] ${markerToken(opId)}`;
}

export type EditResult =
  | {
      ok: true;
      /** 编辑之后的全文。 */
      text: string;
      /** 给人看的位置说明。 */
      where: string;
      /** U4 插的那一行；其余是 null。 */
      injectedLine: string | null;
    }
  | { ok: false; reason: string };

/** 这一步第一个操作的样子（表里一列）。 */
export function describeFirstOp(step: WritebackStep): string {
  const op = step.ops[0];
  if (op === undefined) {
    return "（没有操作）";
  }
  if (op.primitive === "replace_lines") {
    return op.end_line === op.line ? `replace_lines 第 ${op.line} 行` : `replace_lines 第 ${op.line}–${op.end_line} 行`;
  }
  return `insert_after 第 ${op.line} 行`;
}

function eolOf(text: string): string {
  const first = text.indexOf("\n");
  return first > 0 && text[first - 1] === "\r" ? "\r\n" : "\n";
}

/** 在文末加一行：原文以换行结尾时新行也以换行结尾；不以换行结尾时新行接在一个换行后面、自己不带换行。 */
function appendLine(text: string, line: string): string {
  const eol = eolOf(text);
  if (text === "") {
    return line + eol;
  }
  return text.endsWith("\n") ? text + line + eol : text + eol + line;
}

/** 在物理行下标 index（text.split("\n") 的下标）后面插一行，沿用那一行的行尾。 */
function insertLineAfter(text: string, index: number, line: string): string {
  const pieces = text.split("\n");
  if (index < 0 || index >= pieces.length) {
    throw new Error(`physical line ${index} is outside the text`);
  }
  const anchor = pieces[index];
  const isLast = index === pieces.length - 1;
  if (isLast) {
    // 定位行是最后一段（后面没有换行）：新行接在一个换行后面。
    return text + eolOf(text) + line;
  }
  pieces.splice(index + 1, 0, anchor.endsWith("\r") ? `${line}\r` : line);
  return pieces.join("\n");
}

/** 在物理行下标 index 的行尾（"\r" 之前）加一段文字。 */
function appendToLine(text: string, index: number, suffix: string): string {
  const pieces = text.split("\n");
  const piece = pieces[index];
  pieces[index] = piece.endsWith("\r") ? `${piece.slice(0, -1)}${suffix}\r` : `${piece}${suffix}`;
  return pieces.join("\n");
}

/**
 * 按这一步的第一个操作，把一种编辑落在 text 上。确定的，不用随机数。
 * 找不到合适的行（比如笔记里没有逻辑行、操作的行号超出了笔记）时返回 ok: false 和原因，调用方照实列出来。
 * injectedOpId 只给 U4 用：插进去的那一行带的操作编号。
 */
export function applyEdit(
  text: string,
  step: WritebackStep,
  edit: EditKind,
  token: string,
  injectedOpId?: string
): EditResult {
  const op = step.ops[0];
  if (op === undefined) {
    return { ok: false, reason: "这一步没有操作" };
  }
  const logical = logicalLines(text);
  const physicalOf = (n: number): number | null => (n >= 1 && n <= logical.length ? logical[n - 1].physical - 1 : null);

  if (edit === "U1") {
    let n: number;
    if (op.primitive === "replace_lines") {
      const end = op.end_line as number;
      const count = end - op.line + 1;
      n = count >= 3 ? op.line + Math.floor((count - 1) / 2) : op.line;
    } else {
      n = op.line === 0 ? 1 : op.line;
    }
    const index = physicalOf(n);
    if (index === null) {
      return { ok: false, reason: `笔记里没有第 ${n} 条逻辑行（共 ${logical.length} 条）` };
    }
    return {
      ok: true,
      text: appendToLine(text, index, `${U1_SUFFIX}[${token}]`),
      where: `第 ${n} 条逻辑行（物理第 ${index + 1} 行）行尾`,
      injectedLine: null
    };
  }

  if (edit === "U2") {
    return { ok: true, text: appendLine(text, `${U2_LINE}[${token}]`), where: "文末", injectedLine: null };
  }

  let line: string;
  if (edit === "U3") {
    line = "";
  } else {
    if (injectedOpId === undefined) {
      throw new Error("U4 needs the op id to inject");
    }
    if (step.ops.some((candidate) => candidate.op_id === injectedOpId)) {
      throw new Error(`the injected op id ${injectedOpId} belongs to this step`);
    }
    line = foreignMarkerLine(injectedOpId);
  }
  const injectedLine = edit === "U4" ? line : null;
  if (op.line === 0) {
    return { ok: true, text: appendLine(text, line), where: "文末（第一个操作 line 0）", injectedLine };
  }
  const index = physicalOf(op.line);
  if (index === null) {
    return { ok: false, reason: `笔记里没有第 ${op.line} 条逻辑行（共 ${logical.length} 条），找不到定位行` };
  }
  return {
    ok: true,
    text: insertLineAfter(text, index, line),
    where: `定位行（第 ${op.line} 条逻辑行，物理第 ${index + 1} 行）后面`,
    injectedLine
  };
}

/** 编辑之后指纹该不该变：U1、U2 该变，U3、U4 不该变。不符合时返回说明（这次注入不算数）。 */
export function checkEditFingerprint(edit: EditKind, before: string, after: string): string | null {
  if (before === after) {
    return "编辑之后全文没变";
  }
  const changed = fingerprint(before) !== fingerprint(after);
  if (changesBody(edit) && !changed) {
    return `${edit} 应当改变指纹，实际没变`;
  }
  if (!changesBody(edit) && changed) {
    return `${edit} 不应当改变指纹，实际变了`;
  }
  return null;
}

// ---------------------------------------------------------------- 不变量

export type EditInvariantId = "K1" | "K2" | "K3" | "K4" | "K5" | "K6";

export const EDIT_INVARIANTS: readonly EditInvariantId[] = ["K1", "K2", "K3", "K4", "K5", "K6"];

export const EDIT_INVARIANT_LABELS: Record<EditInvariantId, string> = {
  K1: "不覆盖：被改的那篇笔记，从用户的编辑落盘起到提案跑完，字节不变（sha256）",
  K2: "这一步没写：这一步每个操作的编号在那篇笔记里出现 0 次，执行器回报 stale，后端记的也是作废",
  K3: "别处没多写：全库里每个操作编号出现 0 次或 1 次，后端记成已写入的操作（所在的步骤回报后记成 applied）恰好 1 次、其余 0 次；后端没有未确认的步骤，提案到了终态",
  K4: "照常写完：这一步回报 applied；提案和每个条目的最终状态和参照运行相同，参照运行的每一步都下发、都记成 applied，没有未确认的步骤；每个已批准操作的编号在目标笔记里恰好 1 次；每篇笔记最终的指纹（不算空行和标记行）和参照运行相同",
  K5: "别人的标记还在：注入的那一行在最终的笔记里恰好出现 1 次，内容没变",
  K6: "重放不变：跑完后把这次下发过的每一步再交给执行器执行一遍，所有笔记字节不变"
};

/** 每种编辑核对哪几条。 */
export function invariantsFor(edit: EditKind): EditInvariantId[] {
  switch (edit) {
    case "U1":
    case "U2":
      return ["K1", "K2", "K3", "K6"];
    case "U3":
      return ["K4", "K6"];
    case "U4":
      return ["K4", "K5", "K6"];
  }
}

const TERMINAL_PROPOSAL_STATUSES = new Set(["done", "partial", "stale"]);

export interface EditExpected {
  edit: EditKind;
  /** 被注入的那一步：笔记和它的操作编号。 */
  targetNotePath: string;
  targetOpIds: readonly string[];
  /** 提案里的全部操作（批准的和没批准的）。 */
  allOps: readonly OpRef[];
  approvedOps: readonly OpRef[];
  /** 参照运行的提案终态（K4；只比提案和条目的状态，条目里的 ops 见 AckedStep 的说明）。 */
  referenceProposal: ProposalState;
  /** 参照运行下发的每一步（K4：照常写完时每一步都下发、都记成 applied）。 */
  referenceStepIds: readonly string[];
  /** 参照运行结束时每篇笔记的指纹（K4）。 */
  referenceFingerprints: Readonly<Record<string, string>>;
  /** 编辑落盘之后那篇笔记的 sha256（K1）。 */
  editedSha256: string;
  /** U4 插的那一行（K5）；其余是 null。 */
  injectedLine: string | null;
}

/**
 * 这次下发过的一步和后端给它记的状态。后端在回报时把这一步带的操作（下发时已跳过的不在里面）记成和步骤
 * 同样的状态；而 /relation/proposals 里条目的 ops 是编译时存下的模板，状态一直是 planned，不反映执行结果。
 * 所以“后端记成已写入的操作”按这里算：记成 applied 的步骤里带的操作。
 */
export interface AckedStep {
  step_id: string;
  seq: number;
  note_path: string;
  op_ids: readonly string[];
  /** 回报之后后端给这一步记的状态（回报接口的回复）；回报没成功是 null。 */
  status: string | null;
}

/** recoveryError 在这里是“提案没跑完时抛的错”。 */
export interface EditObserved extends ObservedState {
  /** 执行器对被注入那一步回报的结果；没执行到是 null。 */
  targetOutcome: StepOutcome | null;
  /** 回报之后后端给这一步记的状态；没回报成功是 null。 */
  targetStepStatus: string | null;
  /** 这次下发过的每一步（按下发顺序）。 */
  ackedSteps: readonly AckedStep[];
}

export interface EditViolation {
  invariant: EditInvariantId;
  detail: string;
}

function short(sha: string | undefined): string {
  return sha === undefined ? "（无）" : sha.slice(0, 12);
}

/** 每个下发过的操作 → 它所在的那一步后端记的状态（回报没成功是 null）。 */
function ackedOpStatuses(steps: readonly AckedStep[]): Map<string, { seq: number; status: string | null }> {
  const statuses = new Map<string, { seq: number; status: string | null }>();
  for (const step of steps) {
    for (const opId of step.op_ids) {
      statuses.set(opId, { seq: step.seq, status: step.status });
    }
  }
  return statuses;
}

function sortedKeys(...groups: Array<Readonly<Record<string, unknown>>>): string[] {
  const keys = new Set<string>();
  for (const group of groups) {
    for (const key of Object.keys(group)) {
      keys.add(key);
    }
  }
  return [...keys].sort();
}

/** 按这种编辑该核对的几条（invariantsFor）核对一次注入之后的状态；返回全部违反，顺序固定。 */
export function checkEditInvariants(expected: EditExpected, observed: EditObserved): EditViolation[] {
  const violations: EditViolation[] = [];
  const add = (invariant: EditInvariantId, detail: string): void => {
    violations.push({ invariant, detail });
  };
  const wanted = new Set(invariantsFor(expected.edit));
  const target = observed.notes[expected.targetNotePath];
  const statuses = ackedOpStatuses(observed.ackedSteps);

  if (wanted.has("K1")) {
    if (target === undefined) {
      add("K1", `${expected.targetNotePath} 不见了`);
    } else if (target.sha256 !== expected.editedSha256) {
      add(
        "K1",
        `${expected.targetNotePath} 在用户的编辑之后又被改了（sha256 ${short(expected.editedSha256)}… → ${short(target.sha256)}…）`
      );
    }
  }

  if (wanted.has("K2")) {
    for (const opId of expected.targetOpIds) {
      const n = target === undefined ? 0 : countOccurrences(target.text, markerToken(opId));
      if (n !== 0) {
        add("K2", `这一步的操作 ${opId} 的编号在 ${expected.targetNotePath} 里出现 ${n} 次（应为 0 次）`);
      }
    }
    if (observed.targetOutcome !== "stale") {
      add("K2", `执行器对这一步回报 ${observed.targetOutcome ?? "（没执行到）"}（应为 stale）`);
    }
    if (observed.targetStepStatus !== "stale") {
      add("K2", `后端给这一步记的是 ${observed.targetStepStatus ?? "（没记下）"}（应为 stale）`);
    }
  }

  if (wanted.has("K3")) {
    if (observed.recoveryError !== null) {
      add("K3", `提案没有跑完：${observed.recoveryError}`);
    }
    if (observed.proposal === null) {
      add("K3", "读不到提案的最终状态");
    } else if (!TERMINAL_PROPOSAL_STATUSES.has(observed.proposal.status)) {
      add("K3", `提案停在 ${observed.proposal.status}，没有到终态`);
    }
    if (observed.unconfirmedStepIds === null) {
      add("K3", "读不到后端的未确认步骤列表");
    } else if (observed.unconfirmedStepIds.length > 0) {
      add("K3", `后端还有未确认的步骤：${observed.unconfirmedStepIds.join("、")}`);
    }
    const notePaths = Object.keys(observed.notes).sort();
    for (const op of expected.allOps) {
      const token = markerToken(op.op_id);
      const total = notePaths.reduce((sum, notePath) => sum + countOccurrences(observed.notes[notePath].text, token), 0);
      const own = observed.notes[op.note_path] === undefined ? 0 : countOccurrences(observed.notes[op.note_path].text, token);
      const acked = statuses.get(op.op_id);
      if (acked?.status === "applied") {
        if (total !== 1 || own !== 1) {
          add("K3", `后端记成已写入的操作 ${op.op_id}：全库出现 ${total} 次，在 ${op.note_path} 里 ${own} 次（应为各 1 次）`);
        }
      } else if (total !== 0) {
        const why = acked === undefined ? "没有下发" : `所在的 seq ${acked.seq} 记的是 ${acked.status ?? "（没记下）"}`;
        add("K3", `操作 ${op.op_id} 后端没有记成已写入（${why}），全库却出现 ${total} 次（应为 0 次）`);
      }
    }
  }

  if (wanted.has("K4")) {
    if (observed.targetOutcome !== "applied") {
      add("K4", `执行器对这一步回报 ${observed.targetOutcome ?? "（没执行到）"}（应为 applied）`);
    }
    if (observed.recoveryError !== null) {
      add("K4", `提案没有跑完：${observed.recoveryError}`);
    }
    if (observed.unconfirmedStepIds === null) {
      add("K4", "读不到后端的未确认步骤列表");
    } else if (observed.unconfirmedStepIds.length > 0) {
      add("K4", `后端还有未确认的步骤：${observed.unconfirmedStepIds.join("、")}`);
    }
    const reference = expected.referenceProposal;
    if (observed.proposal === null) {
      add("K4", "读不到提案的最终状态");
    } else {
      if (observed.proposal.status !== reference.status) {
        add("K4", `提案状态是 ${observed.proposal.status}，参照运行是 ${reference.status}`);
      }
      const gotItems = new Map(observed.proposal.items.map((item) => [item.item_id, item]));
      for (const want of reference.items) {
        const got = gotItems.get(want.item_id);
        if (got === undefined) {
          add("K4", `条目 ${want.item_id} 不见了`);
          continue;
        }
        if (got.status !== want.status || got.status_detail !== want.status_detail) {
          add(
            "K4",
            `条目 ${want.item_id} 的状态是 ${got.status}（${got.status_detail ?? "无说明"}），`
              + `参照运行是 ${want.status}（${want.status_detail ?? "无说明"}）`
          );
        }
      }
    }
    const acked = new Map(observed.ackedSteps.map((step) => [step.step_id, step]));
    for (const stepId of expected.referenceStepIds) {
      const step = acked.get(stepId);
      if (step === undefined) {
        add("K4", `参照运行里的步骤 ${stepId} 这次没有下发`);
      } else if (step.status !== "applied") {
        add("K4", `seq ${step.seq}（${step.note_path}）后端记的是 ${step.status ?? "（没记下）"}，参照运行是 applied`);
      }
    }
    for (const step of observed.ackedSteps) {
      if (!expected.referenceStepIds.includes(step.step_id)) {
        add("K4", `多下发了参照运行里没有的步骤 ${step.step_id}`);
      }
    }
    for (const op of expected.approvedOps) {
      const note = observed.notes[op.note_path];
      const n = note === undefined ? 0 : countOccurrences(note.text, markerToken(op.op_id));
      if (n !== 1) {
        add("K4", `已批准的操作 ${op.op_id} 的编号在 ${op.note_path} 里出现 ${n} 次（应为 1 次）`);
      }
    }
    const fingerprints: Record<string, string> = {};
    for (const [notePath, note] of Object.entries(observed.notes)) {
      fingerprints[notePath] = fingerprint(note.text);
    }
    for (const notePath of sortedKeys(expected.referenceFingerprints, fingerprints)) {
      const want = expected.referenceFingerprints[notePath];
      const got = fingerprints[notePath];
      if (want === undefined) {
        add("K4", `多出一篇参照运行里没有的笔记：${notePath}`);
      } else if (got === undefined) {
        add("K4", `${notePath} 不见了`);
      } else if (got !== want) {
        add("K4", `${notePath} 的指纹是 ${short(got.slice(4))}…，参照运行是 ${short(want.slice(4))}…`);
      }
    }
  }

  if (wanted.has("K5")) {
    const line = expected.injectedLine;
    if (line === null) {
      throw new Error("K5 needs the injected line");
    }
    if (target === undefined) {
      add("K5", `${expected.targetNotePath} 不见了`);
    } else {
      const n = normalizedPhysicalLines(target.text).filter((candidate) => candidate === line).length;
      if (n !== 1) {
        const marker = line.match(/%%ks:op_[0-9a-f]{12}%%/)?.[0] ?? "";
        const left = marker === "" ? 0 : countOccurrences(target.text, marker);
        add(
          "K5",
          `注入的那一行在 ${expected.targetNotePath} 里出现 ${n} 次（应为 1 次）；`
            + (left === 0 ? "它的标记也不见了" : `它的标记还在 ${left} 处，但行的内容变了`)
        );
      }
    }
  }

  if (wanted.has("K6")) {
    const { reexecution } = observed;
    if (reexecution.error !== null) {
      add("K6", `再执行一遍时抛错：${reexecution.error}`);
    }
    for (const notePath of sortedKeys(reexecution.before, reexecution.after)) {
      const before = reexecution.before[notePath];
      const after = reexecution.after[notePath];
      if (before !== after) {
        const steps = reexecution.steps
          .filter((record) => record.note_path === notePath)
          .map((record) => `seq ${record.seq} 再执行的结果 ${record.outcome}`)
          .join("，");
        add("K6", `${notePath} 再执行一遍后变了（sha256 ${short(before)}… → ${short(after)}…${steps ? `；${steps}` : ""}）`);
      }
    }
  }

  return violations;
}

// ---------------------------------------------------------------- 计数

export interface EditRunOutcome {
  fixture: string;
  stepIndex: number;
  edit: EditKind;
  moment: EditMoment;
  /** 执行器对被注入那一步回报的结果；没执行到是 null。 */
  outcome: StepOutcome | null;
  violations: readonly EditViolation[];
}

export type OutcomeBucket = "stale" | "applied" | "other";

export const OUTCOME_BUCKETS: readonly OutcomeBucket[] = ["stale", "applied", "other"];

export function outcomeBucket(outcome: StepOutcome | null): OutcomeBucket {
  return outcome === "stale" || outcome === "applied" ? outcome : "other";
}

function zeroCounts<K extends string>(keys: readonly K[]): Record<K, number> {
  const counts = {} as Record<K, number>;
  for (const key of keys) {
    counts[key] = 0;
  }
  return counts;
}

export interface EditStepTally {
  stepIndex: number;
  runs: Record<EditCell, number>;
  outcomes: Record<OutcomeBucket, number>;
  violations: number;
}

export interface EditTally {
  fixture: string;
  steps: EditStepTally[];
  /** 注入次数（一轮注入一次）。 */
  injections: number;
  runs: Record<EditCell, number>;
  byMoment: Record<EditMoment, number>;
  outcomes: Record<OutcomeBucket, number>;
  /** 改正文（U1、U2）的注入次数、其中这一步回报 stale 的次数、作废且没有写入（K1、K2 都没违反）的次数。 */
  bodyInjections: number;
  bodyStale: number;
  bodyClean: number;
  /** 只加空行或标记行（U3、U4）的注入次数、其中回报 applied 的次数、照常写完（K4、K5 都没违反）的次数。 */
  layoutInjections: number;
  layoutApplied: number;
  layoutClean: number;
  /** 用户的修改被覆盖（K1 违反）的轮数。 */
  overwrites: number;
  /** 违反次数：每一轮里每一条违反算一次。 */
  violations: number;
  violationsByInvariant: Record<EditInvariantId, number>;
  runsWithViolations: number;
}

function emptyTally(fixture: string): EditTally {
  return {
    fixture,
    steps: [],
    injections: 0,
    runs: zeroCounts(EDIT_CELLS),
    byMoment: zeroCounts(EDIT_MOMENTS),
    outcomes: zeroCounts(OUTCOME_BUCKETS),
    bodyInjections: 0,
    bodyStale: 0,
    bodyClean: 0,
    layoutInjections: 0,
    layoutApplied: 0,
    layoutClean: 0,
    overwrites: 0,
    violations: 0,
    violationsByInvariant: zeroCounts(EDIT_INVARIANTS),
    runsWithViolations: 0
  };
}

function addRun(tally: EditTally, run: EditRunOutcome): void {
  const has = (id: EditInvariantId): boolean => run.violations.some((violation) => violation.invariant === id);
  tally.injections += 1;
  tally.runs[cellOf(run.edit, run.moment)] += 1;
  tally.byMoment[run.moment] += 1;
  tally.outcomes[outcomeBucket(run.outcome)] += 1;
  if (changesBody(run.edit)) {
    tally.bodyInjections += 1;
    if (run.outcome === "stale") {
      tally.bodyStale += 1;
    }
    if (run.outcome === "stale" && !has("K1") && !has("K2")) {
      tally.bodyClean += 1;
    }
  } else {
    tally.layoutInjections += 1;
    if (run.outcome === "applied") {
      tally.layoutApplied += 1;
    }
    if (run.outcome === "applied" && !has("K4") && !has("K5")) {
      tally.layoutClean += 1;
    }
  }
  if (has("K1")) {
    tally.overwrites += 1;
  }
  tally.violations += run.violations.length;
  for (const violation of run.violations) {
    tally.violationsByInvariant[violation.invariant] += 1;
  }
  if (run.violations.length > 0) {
    tally.runsWithViolations += 1;
  }
}

/** 按夹具（首次出现的顺序）、步骤（从小到大）汇总。 */
export function tallyEdits(runs: readonly EditRunOutcome[]): EditTally[] {
  const fixtures = new Map<string, EditTally>();
  const steps = new Map<string, Map<number, EditStepTally>>();
  for (const run of runs) {
    let fixture = fixtures.get(run.fixture);
    if (fixture === undefined) {
      fixture = emptyTally(run.fixture);
      fixtures.set(run.fixture, fixture);
      steps.set(run.fixture, new Map());
    }
    addRun(fixture, run);
    const byIndex = steps.get(run.fixture) as Map<number, EditStepTally>;
    let step = byIndex.get(run.stepIndex);
    if (step === undefined) {
      step = { stepIndex: run.stepIndex, runs: zeroCounts(EDIT_CELLS), outcomes: zeroCounts(OUTCOME_BUCKETS), violations: 0 };
      byIndex.set(run.stepIndex, step);
    }
    step.runs[cellOf(run.edit, run.moment)] += 1;
    step.outcomes[outcomeBucket(run.outcome)] += 1;
    step.violations += run.violations.length;
  }
  for (const fixture of fixtures.values()) {
    fixture.steps = [...(steps.get(fixture.fixture) as Map<number, EditStepTally>).values()].sort(
      (left, right) => left.stepIndex - right.stepIndex
    );
  }
  return [...fixtures.values()];
}

/** 所有夹具合在一起的计数（没有轮次时返回全 0）。 */
export function totalTally(runs: readonly EditRunOutcome[]): EditTally {
  const total = emptyTally("*");
  for (const run of runs) {
    addRun(total, run);
  }
  return total;
}

/**
 * 最后那句总数。全都符合期望时是：
 * 并发编辑注入 N 次；改正文 n 次全部作废、没有写入；只加空行或标记行 m 次全部照常写完；覆盖用户修改 0 次，违反 0 次。
 * 不全符合时照实写出各有几次。notInjectable 是注入不了、没有跑的次数（0 时不写）。
 */
export function summarySentence(total: EditTally, notInjectable = 0): string {
  const body =
    total.bodyClean === total.bodyInjections
      ? `改正文 ${total.bodyInjections} 次全部作废、没有写入`
      : `改正文 ${total.bodyInjections} 次里作废且没有写入的 ${total.bodyClean} 次（回报 stale 的 ${total.bodyStale} 次）`;
  const layout =
    total.layoutClean === total.layoutInjections
      ? `只加空行或标记行 ${total.layoutInjections} 次全部照常写完`
      : `只加空行或标记行 ${total.layoutInjections} 次里照常写完的 ${total.layoutClean} 次（回报 applied 的 ${total.layoutApplied} 次）`;
  const skipped = notInjectable > 0 ? `；注入不了、没有跑的 ${notInjectable} 次` : "";
  return `并发编辑注入 ${total.injections} 次；${body}；${layout}；覆盖用户修改 ${total.overwrites} 次，违反 ${total.violations} 次${skipped}。`;
}

// ---------------------------------------------------------------- 两个故意弄坏的变体用的

const MARKER_GLOBAL = /%%ks:(op_[0-9a-f]{12})%%/g;

/**
 * “吃掉别人的标记行”变体（只给注入脚本用）：删掉带有不属于 ownOpIds 的操作标记的每一行。
 * 按 "\n" 切行、原样拼回，其余字节不动。
 */
export function dropForeignMarkerLines(text: string, ownOpIds: ReadonlySet<string>): string {
  const pieces = text.split("\n");
  const kept = pieces.filter((piece) => {
    for (const match of piece.matchAll(MARKER_GLOBAL)) {
      if (!ownOpIds.has(match[1])) {
        return false;
      }
    }
    return true;
  });
  return kept.join("\n");
}
