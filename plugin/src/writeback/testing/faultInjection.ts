import { markerToken } from "../fingerprint.ts";
import type { StepOutcome } from "../relationContracts.ts";

// W12 写回故障注入的纯函数部分：注入计划、不变量核对、恢复路径的分类、计数汇总，
// 以及“看不见编号”变体用的标记遮挡。真实的后端进程、假 App 的包装和注入本身在
// scripts/writebackFaultInjection.ts；这里不读写文件、不连网络，只给脚本和单测用（不进插件的打包入口）。

// ---------------------------------------------------------------- 故障和注入计划

/**
 * 一步的流程是：取到这一步 → 写文件 → 回报后端 → 后端记下。六种单次故障覆盖这条线上的每个间隙：
 * F1 写文件之前插件死掉；F2 写完、回报之前插件死掉；F3 回报之前后端被杀；
 * F4 回报到了后端、回复丢了；F5 后端记下之后被杀；F6 回报成功之后插件死掉。
 */
export type SingleFault = "F1" | "F2" | "F3" | "F4" | "F5" | "F6";
/** 两次故障：第一次在原始执行里，第二次在恢复时对账执行到同一步时再来一次同样的故障。 */
export type PlanKind = SingleFault | "F2x2" | "F3x2";

export const SINGLE_FAULTS: readonly SingleFault[] = ["F1", "F2", "F3", "F4", "F5", "F6"];
export const DOUBLE_FAULTS: readonly PlanKind[] = ["F2x2", "F3x2"];
export const PLAN_KINDS: readonly PlanKind[] = [...SINGLE_FAULTS, ...DOUBLE_FAULTS];

export const FAULT_LABELS: Record<PlanKind, string> = {
  F1: "插件在写文件之前死掉",
  F2: "插件写完文件、回报之前死掉",
  F3: "后端在收到回报之前被杀",
  F4: "回报到了后端，回复丢了",
  F5: "后端在记下回报之后被杀",
  F6: "插件在回报成功之后死掉",
  F2x2: "F2，恢复时同一步再来一次 F2",
  F3x2: "F3，恢复时同一步再来一次 F3"
};

/** 表头里的写法（F2x2 写成 F2×2）。 */
export function planKindTitle(kind: PlanKind): string {
  return kind.replace("x2", "×2");
}

/** 依次注入的故障：第一个在原始执行里，其余在恢复里。 */
export function faultsOf(kind: PlanKind): SingleFault[] {
  switch (kind) {
    case "F2x2":
      return ["F2", "F2"];
    case "F3x2":
      return ["F3", "F3"];
    default:
      return [kind];
  }
}

export interface PlannedRun {
  fixture: string;
  /** 参照运行里步骤的下标（从 0 起，就是 seq）。 */
  stepIndex: number;
  kind: PlanKind;
  faults: SingleFault[];
}

/** 要注入的步骤下标：全部；quick 时只要第一步和最后一步。 */
export function plannedStepIndices(stepCount: number, quick: boolean): number[] {
  if (!Number.isInteger(stepCount) || stepCount < 1) {
    throw new Error(`a fixture needs at least one step, got ${stepCount}`);
  }
  if (!quick) {
    return Array.from({ length: stepCount }, (_, index) => index);
  }
  return stepCount === 1 ? [0] : [0, stepCount - 1];
}

/**
 * 确定的注入计划：按夹具、步骤、PLAN_KINDS 的顺序，每份夹具的每一步 × 六种单次故障 + 两种两次故障。
 * 不用随机数；同样的输入得到同样的计划。
 */
export function buildInjectionPlan(
  fixtures: ReadonlyArray<{ name: string; stepCount: number }>,
  options: { quick?: boolean } = {}
): PlannedRun[] {
  const names = new Set<string>();
  const plan: PlannedRun[] = [];
  for (const fixture of fixtures) {
    if (names.has(fixture.name)) {
      throw new Error(`fixture ${fixture.name} appears more than once`);
    }
    names.add(fixture.name);
    for (const stepIndex of plannedStepIndices(fixture.stepCount, options.quick ?? false)) {
      for (const kind of PLAN_KINDS) {
        plan.push({ fixture: fixture.name, stepIndex, kind, faults: faultsOf(kind) });
      }
    }
  }
  return plan;
}

// ---------------------------------------------------------------- 恢复路径

/**
 * 被注入的那一步最后是怎么确认的：
 * record_only = 恢复时执行器看到笔记里已经有编号（already_applied），只补记录；
 * rewrite = 恢复时笔记里没有编号，重新写（applied）；
 * untouched = 后端在故障前已经记下了这一步，恢复时不再处理它；
 * other = 恢复时这一步作废或失败（正常的计划里不该出现）。
 */
export type RecoveryPath = "record_only" | "rewrite" | "untouched" | "other";

export const RECOVERY_PATHS: readonly RecoveryPath[] = ["record_only", "rewrite", "untouched", "other"];

export const RECOVERY_PATH_LABELS: Record<RecoveryPath, string> = {
  record_only: "笔记里已有编号，只补记录",
  rewrite: "笔记里没有，重新写",
  untouched: "后端已有记录，恢复不再碰这一步",
  other: "恢复时这一步作废或失败"
};

/** outcomes：恢复过程中（不含原始执行）执行器对被注入那一步给出的结果，按时间顺序；以最后一次为准。 */
export function classifyRecovery(outcomes: readonly StepOutcome[]): RecoveryPath {
  if (outcomes.length === 0) {
    return "untouched";
  }
  const last = outcomes[outcomes.length - 1];
  if (last === "already_applied") {
    return "record_only";
  }
  if (last === "applied") {
    return "rewrite";
  }
  return "other";
}

// ---------------------------------------------------------------- 不变量

export type InvariantId = "I1" | "I2" | "I3" | "I4" | "I5";

export const INVARIANTS: readonly InvariantId[] = ["I1", "I2", "I3", "I4", "I5"];

export const INVARIANT_LABELS: Record<InvariantId, string> = {
  I1: "每个已批准操作的编号在它的目标笔记里恰好出现 1 次",
  I2: "每篇笔记的最终内容和参照运行逐字节相同（sha256）",
  I3: "提案和每个条目的最终状态和参照运行相同，后端没有留下未确认的步骤",
  I4: "没被批准的条目，它的操作编号在任何笔记里出现 0 次",
  I5: "全部完成后把每一步再交给执行器执行一遍，所有笔记不变"
};

export interface OpRef {
  op_id: string;
  item_id: string;
  note_path: string;
}

export interface ProposalState {
  status: string;
  items: Array<{
    item_id: string;
    status: string;
    status_detail: string | null;
    ops: Array<{ op_id: string; status: string }>;
  }>;
}

export interface ExpectedState {
  approvedOps: readonly OpRef[];
  unapprovedOps: readonly OpRef[];
  /** 参照运行结束时每篇笔记的 sha256（笔记目录里的全部文件）。 */
  noteSha256: Readonly<Record<string, string>>;
  proposal: ProposalState;
}

export interface ReexecutionRecord {
  seq: number;
  note_path: string;
  outcome: string;
}

export interface ObservedState {
  /** 恢复跑完后笔记目录里的全部文件：文本（UTF-8）和字节的 sha256。 */
  notes: Readonly<Record<string, { text: string; sha256: string }>>;
  /** null = 没读到提案。 */
  proposal: ProposalState | null;
  /** null = 没读到未确认列表。 */
  unconfirmedStepIds: string[] | null;
  /** 最后一次恢复抛出的错误（没抛是 null）。 */
  recoveryError: string | null;
  /** I5：每一步再执行一遍之前、之后每篇笔记的 sha256，以及每一步的结果；error 是再执行时抛的错。 */
  reexecution: {
    before: Readonly<Record<string, string>>;
    after: Readonly<Record<string, string>>;
    steps: readonly ReexecutionRecord[];
    error: string | null;
  };
}

export interface Violation {
  invariant: InvariantId;
  detail: string;
}

export function countOccurrences(text: string, needle: string): number {
  if (needle === "") {
    throw new Error("needle must not be empty");
  }
  let count = 0;
  for (let at = text.indexOf(needle); at >= 0; at = text.indexOf(needle, at + needle.length)) {
    count += 1;
  }
  return count;
}

function short(sha: string | undefined): string {
  return sha === undefined ? "（无）" : sha.slice(0, 12);
}

function sortedUnion(...keys: Array<Iterable<string>>): string[] {
  const all = new Set<string>();
  for (const group of keys) {
    for (const key of group) {
      all.add(key);
    }
  }
  return [...all].sort();
}

/** 按 I1–I5 核对一次恢复之后的状态；返回全部违反（没有违反返回空数组），顺序固定。 */
export function checkInvariants(expected: ExpectedState, observed: ObservedState): Violation[] {
  const violations: Violation[] = [];
  const add = (invariant: InvariantId, detail: string): void => {
    violations.push({ invariant, detail });
  };

  // I1
  for (const op of expected.approvedOps) {
    const note = observed.notes[op.note_path];
    if (note === undefined) {
      add("I1", `${op.note_path} 不见了，操作 ${op.op_id} 无从核对`);
      continue;
    }
    const n = countOccurrences(note.text, markerToken(op.op_id));
    if (n !== 1) {
      add("I1", `操作 ${op.op_id} 的编号在 ${op.note_path} 里出现 ${n} 次（应为 1 次）`);
    }
  }

  // I2
  for (const notePath of sortedUnion(Object.keys(expected.noteSha256), Object.keys(observed.notes))) {
    const want = expected.noteSha256[notePath];
    const got = observed.notes[notePath]?.sha256;
    if (want === undefined) {
      add("I2", `多出一篇参照运行里没有的笔记：${notePath}`);
    } else if (got === undefined) {
      add("I2", `${notePath} 不见了`);
    } else if (got !== want) {
      add("I2", `${notePath} 的 sha256 是 ${short(got)}…，参照运行是 ${short(want)}…`);
    }
  }

  // I3
  if (observed.recoveryError !== null) {
    add("I3", `最后一次恢复没有跑完：${observed.recoveryError}`);
  }
  if (observed.proposal === null) {
    add("I3", "读不到提案的最终状态");
  } else {
    if (observed.proposal.status !== expected.proposal.status) {
      add("I3", `提案状态是 ${observed.proposal.status}，参照运行是 ${expected.proposal.status}`);
    }
    const gotItems = new Map(observed.proposal.items.map((item) => [item.item_id, item]));
    for (const want of expected.proposal.items) {
      const got = gotItems.get(want.item_id);
      if (got === undefined) {
        add("I3", `条目 ${want.item_id} 不见了`);
        continue;
      }
      if (got.status !== want.status || got.status_detail !== want.status_detail) {
        add(
          "I3",
          `条目 ${want.item_id} 的状态是 ${got.status}（${got.status_detail ?? "无说明"}），`
            + `参照运行是 ${want.status}（${want.status_detail ?? "无说明"}）`
        );
      }
      const gotOps = new Map(got.ops.map((op) => [op.op_id, op.status]));
      for (const op of want.ops) {
        const status = gotOps.get(op.op_id);
        if (status !== op.status) {
          add("I3", `操作 ${op.op_id} 的状态是 ${status ?? "（没有）"}，参照运行是 ${op.status}`);
        }
      }
    }
    for (const item of observed.proposal.items) {
      if (!expected.proposal.items.some((want) => want.item_id === item.item_id)) {
        add("I3", `多出一个参照运行里没有的条目：${item.item_id}`);
      }
    }
  }
  if (observed.unconfirmedStepIds === null) {
    add("I3", "读不到后端的未确认步骤列表");
  } else if (observed.unconfirmedStepIds.length > 0) {
    add("I3", `后端还有未确认的步骤：${observed.unconfirmedStepIds.join("、")}`);
  }

  // I4
  for (const op of expected.unapprovedOps) {
    for (const notePath of Object.keys(observed.notes).sort()) {
      const n = countOccurrences(observed.notes[notePath].text, markerToken(op.op_id));
      if (n > 0) {
        add("I4", `没被批准的条目 ${op.item_id} 的操作 ${op.op_id} 在 ${notePath} 里出现 ${n} 次`);
      }
    }
  }

  // I5
  const { reexecution } = observed;
  if (reexecution.error !== null) {
    add("I5", `再执行一遍时抛错：${reexecution.error}`);
  }
  for (const notePath of sortedUnion(Object.keys(reexecution.before), Object.keys(reexecution.after))) {
    const before = reexecution.before[notePath];
    const after = reexecution.after[notePath];
    if (before !== after) {
      const steps = reexecution.steps
        .filter((record) => record.note_path === notePath)
        .map((record) => `seq ${record.seq} 再执行的结果 ${record.outcome}`)
        .join("，");
      add("I5", `${notePath} 再执行一遍后变了（sha256 ${short(before)}… → ${short(after)}…${steps ? `；${steps}` : ""}）`);
    }
  }

  return violations;
}

// ---------------------------------------------------------------- 计数

export interface RunOutcome {
  fixture: string;
  stepIndex: number;
  kind: PlanKind;
  /** 实际触发的故障次数（脚本在注入点数出来的）。 */
  faultsFired: number;
  path: RecoveryPath;
  violations: readonly Violation[];
}

function zeroCounts<K extends string>(keys: readonly K[]): Record<K, number> {
  const counts = {} as Record<K, number>;
  for (const key of keys) {
    counts[key] = 0;
  }
  return counts;
}

export interface StepTally {
  stepIndex: number;
  runs: Record<PlanKind, number>;
  faultsFired: number;
  paths: Record<RecoveryPath, number>;
  violations: number;
}

export interface FixtureTally {
  fixture: string;
  steps: StepTally[];
  runCount: number;
  runs: Record<PlanKind, number>;
  faultsFired: number;
  paths: Record<RecoveryPath, number>;
  /** 违反次数：每一轮里每一条违反算一次。 */
  violations: number;
  violationsByInvariant: Record<InvariantId, number>;
  /** 有违反的轮数。 */
  runsWithViolations: number;
}

/** 按夹具（首次出现的顺序）、步骤（从小到大）汇总。 */
export function tallyRuns(runs: readonly RunOutcome[]): FixtureTally[] {
  const fixtures = new Map<string, FixtureTally>();
  const steps = new Map<string, Map<number, StepTally>>();
  for (const run of runs) {
    let fixture = fixtures.get(run.fixture);
    if (fixture === undefined) {
      fixture = {
        fixture: run.fixture,
        steps: [],
        runCount: 0,
        runs: zeroCounts(PLAN_KINDS),
        faultsFired: 0,
        paths: zeroCounts(RECOVERY_PATHS),
        violations: 0,
        violationsByInvariant: zeroCounts(INVARIANTS),
        runsWithViolations: 0
      };
      fixtures.set(run.fixture, fixture);
      steps.set(run.fixture, new Map());
    }
    const byIndex = steps.get(run.fixture) as Map<number, StepTally>;
    let step = byIndex.get(run.stepIndex);
    if (step === undefined) {
      step = {
        stepIndex: run.stepIndex,
        runs: zeroCounts(PLAN_KINDS),
        faultsFired: 0,
        paths: zeroCounts(RECOVERY_PATHS),
        violations: 0
      };
      byIndex.set(run.stepIndex, step);
    }
    for (const target of [fixture, step]) {
      target.runs[run.kind] += 1;
      target.faultsFired += run.faultsFired;
      target.paths[run.path] += 1;
      target.violations += run.violations.length;
    }
    fixture.runCount += 1;
    if (run.violations.length > 0) {
      fixture.runsWithViolations += 1;
    }
    for (const violation of run.violations) {
      fixture.violationsByInvariant[violation.invariant] += 1;
    }
  }
  for (const fixture of fixtures.values()) {
    fixture.steps = [...(steps.get(fixture.fixture) as Map<number, StepTally>).values()].sort(
      (left, right) => left.stepIndex - right.stepIndex
    );
  }
  return [...fixtures.values()];
}

// ---------------------------------------------------------------- “看不见编号”变体

const MARKER_GLOBAL = /%%ks:op_([0-9a-f]{12})%%/g;

/** 把编号的每一位十六进制换成 15 减它（0↔f、1↔e…），得到另一个格式合法的编号。 */
export function disguisedOpHex(hex: string): string {
  return [...hex].map((digit) => (15 - Number.parseInt(digit, 16)).toString(16)).join("");
}

/**
 * “看不见编号”变体（只给故障注入脚本用，模拟一个认不出自己写过的执行器）：
 * 把文本里每个操作编号的标记换成另一个编号的标记。标记行还是标记行，所以指纹不变；
 * 但执行器在文本里找不到自己的编号，会当成还没写过。restore 把这些换过的标记换回原样，
 * 执行器新写进去的标记不动。
 */
export function hideOpMarkers(text: string): { text: string; restore: (output: string) => string } {
  const originals = new Map<string, string>();
  const hidden = text.replace(MARKER_GLOBAL, (token: string, hex: string) => {
    const disguised = `%%ks:op_${disguisedOpHex(hex)}%%`;
    originals.set(disguised, token);
    return disguised;
  });
  for (const disguised of originals.keys()) {
    if (text.includes(disguised)) {
      throw new Error(`cannot hide markers: ${disguised} is already in the text`);
    }
  }
  const restore = (output: string): string => {
    let restored = output;
    for (const [disguised, token] of originals) {
      restored = restored.split(disguised).join(token);
    }
    return restored;
  };
  return { text: hidden, restore };
}
