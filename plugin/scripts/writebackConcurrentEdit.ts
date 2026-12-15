// 关系提案写回：批准之后、写入之前笔记又被改动的注入（E7）。
// 用法：cd plugin && npm run inject:edits [-- --quick] [-- --fixture <名字>] [-- --json]
//
// 被测的东西和 W12 的故障注入（writebackFaultInjection.ts）一样，只有 Obsidian 的 App 是假的：后端是真实的
// uvicorn 进程（临时库、临时笔记目录、空闲端口），接口客户端是正式的 KnowledgeStewardApiClient，执行循环是正式的
// runProposalSteps，执行器是正式的 runWritebackStep，补丁由正式的编译器（eval/writeback/demo_fixture.py --variant）产生，
// 假 App 是 testing/dirBackedApp.ts。
//
// W12 注入的是“故障”，这里注入的是“用户的编辑”：对四份夹具的每一步，在这一步要写的那篇笔记上注入四种编辑
// （U1–U4，见 testing/concurrentEdit.ts）× 两个时刻（T1 这一步的 Vault.process 被调用之前；T2 Vault.process
// 读出内容、调过一次回调之后，照 Obsidian“内容变了就重来”的语义重读、再调一次回调，写回第二次的返回值）。
// 注入点全在这个脚本里：包一层假 App 的 Vault.process。正式代码一行没动。每次注入后把提案跑完，核对 K1–K6。
//
// 两个故意弄坏的变体（只存在于这个脚本里）跑同样的注入计划，必须报出它们该报的违反，否则退出码非 0。
// 每一轮用一份从夹具原样复制出来的临时目录和库。笔记全部是编造的。

import fs from "node:fs";
import os from "node:os";
import path from "node:path";

import type { App } from "obsidian";

import { RELATION_API_VERSION, runProposalSteps } from "../src/writeback/proposalRunner.ts";
import type { WritebackStep } from "../src/writeback/relationContracts.ts";
import type { StepExecutionResult } from "../src/writeback/stepExecutor.ts";
import {
  EDIT_CELLS,
  EDIT_INVARIANTS,
  EDIT_INVARIANT_LABELS,
  EDIT_KINDS,
  EDIT_LABELS,
  EDIT_MOMENTS,
  MOMENT_LABELS,
  applyEdit,
  buildEditPlan,
  cellOf,
  cellTitle,
  checkEditFingerprint,
  checkEditInvariants,
  describeFirstOp,
  dropForeignMarkerLines,
  editToken,
  foreignOpId,
  invariantsFor,
  summarySentence,
  tallyEdits,
  totalTally,
  type AckedStep,
  type EditCell,
  type EditExpected,
  type EditInvariantId,
  type EditObserved,
  type EditRunOutcome,
  type EditTally,
  type PlannedEdit
} from "../src/writeback/testing/concurrentEdit.ts";
import { createDirBackedApp } from "../src/writeback/testing/dirBackedApp.ts";
import { fingerprint } from "../src/writeback/fingerprint.ts";
import {
  BackendPool,
  HarnessFailure,
  codeVersion,
  describeCodeVersion,
  describeError,
  type Backend
} from "./lib/backendHarness.ts";
import {
  FIXTURES,
  UsageError,
  copyPristine,
  newClient,
  noteFile,
  observe,
  parseOptions,
  prepareFixtureBase,
  proposalIdOf,
  referenceRun,
  sha256hex,
  submitDecisions,
  type FixtureSpec,
  type Options,
  type PreparedFixture,
  type RunDirs
} from "./lib/writebackFixtures.ts";

// ---------------------------------------------------------------- 变体

type AppVariant = "normal" | "stale_read" | "drop_foreign_markers";

interface BrokenVariant {
  name: Exclude<AppVariant, "normal">;
  title: string;
  models: string;
  /** 这个变体必须让这条不变量报出违反。 */
  mustViolate: EditInvariantId;
}

const BROKEN_VARIANTS: BrokenVariant[] = [
  {
    name: "stale_read",
    title: "拿旧内容写",
    models:
      "丢失更新：假 App 的 Vault.process 在被调用的那一刻把笔记读进内存，之后不管文件怎么变，交给回调的一律是这份旧内容，"
      + "再把回调的返回值写回文件。U1、U2 之后用户的编辑被盖掉，K1 应当报错",
    mustViolate: "K1"
  },
  {
    name: "drop_foreign_markers",
    title: "吃掉别人的标记行",
    models:
      "假 App 在写回之前，把回调返回值里带有不属于这份提案的操作标记的每一行删掉（这里就是 U4 注入的那一行）。"
      + "U4 之后别的提案的标记行没了，K5 应当报错",
    mustViolate: "K5"
  }
];

/** 提交决定时的 reviewer。 */
const REVIEWER = "concurrent-edit";

// ---------------------------------------------------------------- 参数和输出

const USAGE = "用法：npm run inject:edits -- [--quick] [--fixture <名字>]... [--json]"
  + `\n  --quick           每份夹具只注入第一步和最后一步（开发时用）`
  + `\n  --fixture <名字>  只跑这份夹具（可以给多次）：${FIXTURES.map((spec) => spec.name).join("、")}`
  + `\n  --json            人看的输出改到标准错误，标准输出只打印一份机器可读的汇总（JSON）`;

let jsonMode = false;

function say(line = ""): void {
  if (jsonMode) {
    console.error(line);
  } else {
    console.log(line);
  }
}

let tempRoot = "";

// ---------------------------------------------------------------- 后端进程

const pool = new BackendPool();
pool.installExitCleanup();
let healthLine = "";

async function startBackend(dirs: RunDirs): Promise<Backend> {
  const backend = await pool.start(dirs);
  if (path.resolve(backend.health.vault_dir ?? "") !== path.resolve(dirs.vault)) {
    throw new HarnessFailure(`后端的笔记目录不是这一轮的临时目录：${backend.health.vault_dir}`);
  }
  if (backend.health.api_version !== RELATION_API_VERSION) {
    throw new HarnessFailure(`插件要求 api_version ${RELATION_API_VERSION}，后端是 ${backend.health.api_version}`);
  }
  if (healthLine === "") {
    healthLine = `后端 /health：api_version ${backend.health.api_version}，schema_version ${backend.health.schema_version}`;
    say(healthLine);
  }
  return backend;
}

async function prepareFixture(spec: FixtureSpec): Promise<PreparedFixture> {
  const prepared = prepareFixtureBase(tempRoot, spec, proposalIdOf(spec));
  return {
    ...prepared,
    reference: await referenceRun(prepared, {
      root: tempRoot,
      start: startBackend,
      stop: (backend) => pool.stop(backend),
      reviewer: REVIEWER
    })
  };
}

/** 提案里全部操作的编号（批准的和没批准的）。 */
function ownOpIds(prepared: PreparedFixture): Set<string> {
  return new Set([...prepared.approvedOps, ...prepared.unapprovedOps].map((op) => op.op_id));
}

// ---------------------------------------------------------------- 每一次注入改成什么

/** 一次计划好的注入：编辑落在夹具原样的笔记上得到的全文；注入不了时是原因。 */
interface PreparedEdit {
  run: PlannedEdit;
  token: string;
  notePath: string;
  pristineText: string;
  editedText: string;
  where: string;
  injectedLine: string | null;
}

interface NotInjectable {
  run: PlannedEdit;
  where: string;
  reason: string;
}

function describeWhere(prepared: PreparedFixture, run: PlannedEdit): string {
  const step = prepared.reference.steps[run.stepIndex];
  return `${prepared.spec.name} 第 ${run.stepIndex + 1} 步（seq ${step.seq}，${step.note_path}）${cellTitle(cellOf(run.edit, run.moment))}`;
}

/**
 * 在夹具原样的笔记上算出每次注入改成什么。被注入的那一步之前，别的步骤只写别的笔记（一步一篇笔记），
 * 所以这一步执行时那篇笔记还是夹具原样（注入时再核对一遍）。编辑的指纹效果和表里不符说明脚本写错了，直接报错。
 */
function prepareEdit(prepared: PreparedFixture, run: PlannedEdit): PreparedEdit | NotInjectable {
  const step = prepared.reference.steps[run.stepIndex];
  const where = describeWhere(prepared, run);
  const bytes = prepared.pristineNotes.get(step.note_path);
  if (bytes === undefined) {
    return { run, where, reason: `夹具里没有 ${step.note_path}` };
  }
  const pristineText = bytes.toString("utf8");
  if (fingerprint(pristineText) !== step.base_fingerprint) {
    throw new HarnessFailure(`${where}：夹具原样的 ${step.note_path} 和这一步的 base_fingerprint 对不上`);
  }
  const token = editToken(run);
  const injected = run.edit === "U4" ? foreignOpId(token, ownOpIds(prepared)) : undefined;
  const result = applyEdit(pristineText, step, run.edit, token, injected);
  if (!result.ok) {
    return { run, where, reason: result.reason };
  }
  const problem = checkEditFingerprint(run.edit, pristineText, result.text);
  if (problem !== null) {
    throw new HarnessFailure(`${where}：${problem}`);
  }
  return {
    run,
    token,
    notePath: step.note_path,
    pristineText,
    editedText: result.text,
    where: result.where,
    injectedLine: result.injectedLine
  };
}

// ---------------------------------------------------------------- 假 App：注入的包装和两个变体

interface VaultLike {
  getAbstractFileByPath(vaultPath: string): unknown;
  process(file: { path: string }, fn: (data: string) => string): Promise<string>;
}

interface Injection {
  edit: PreparedEdit;
  armed: boolean;
  fired: boolean;
  /** 编辑落盘之后那篇笔记的 sha256（K1 从这一刻起比）。 */
  editedSha256: string | null;
  /** 这一步的回调被调用的次数（T1 应为 1，T2 应为 2）。 */
  callbacks: number;
  /** 注入时发现的问题。不在 Vault.process 里抛：抛出去会被执行器当成 exception 吞掉。 */
  problem: string | null;
}

/**
 * 读写真实目录的假 App，外面包一层注入：这一步要写的那篇笔记第一次被 Vault.process 时，
 * T1 先把编辑落盘再照常处理；T2 读出内容、调一次回调（结果丢掉）、编辑落盘、重读、再调一次回调，写回第二次的返回值。
 * 编辑只注入一次，其余调用原样转给 dirBackedApp。
 */
function injectedVault(vault: string, injection: Injection | null): VaultLike {
  const base = createDirBackedApp(vault).app.vault as unknown as VaultLike;
  if (injection === null) {
    return base;
  }
  const { edit } = injection;
  const file = noteFile(vault, edit.notePath);
  const land = (current: string): void => {
    if (current !== edit.pristineText) {
      injection.problem = `注入之前 ${edit.notePath} 已经不是夹具原样（编辑是按夹具原样算的）`;
    }
    fs.writeFileSync(file, edit.editedText, "utf8");
    injection.editedSha256 = sha256hex(fs.readFileSync(file));
    injection.armed = false;
    injection.fired = true;
  };
  return {
    getAbstractFileByPath: (vaultPath) => base.getAbstractFileByPath(vaultPath),
    process: async (target, fn) => {
      if (!injection.armed || target.path !== edit.notePath) {
        return base.process(target, fn);
      }
      if (edit.run.moment === "T1") {
        land(fs.readFileSync(file, "utf8"));
        return base.process(target, (data) => {
          injection.callbacks += 1;
          return fn(data);
        });
      }
      return base.process(target, (data) => {
        injection.callbacks += 1;
        fn(data);
        land(data);
        const again = fs.readFileSync(file, "utf8");
        injection.callbacks += 1;
        return fn(again);
      });
    }
  };
}

/** 正常的假 App（原样），或两个故意弄坏的变体（包在注入的外面：它们模拟的是 App 自己的毛病）。 */
function variantVault(vault: string, inner: VaultLike, variant: AppVariant, own: ReadonlySet<string>): VaultLike {
  if (variant === "normal") {
    return inner;
  }
  const process =
    variant === "stale_read"
      ? (file: { path: string }, fn: (data: string) => string): Promise<string> => {
          const before = fs.readFileSync(noteFile(vault, file.path), "utf8");
          return inner.process(file, () => fn(before));
        }
      : (file: { path: string }, fn: (data: string) => string): Promise<string> =>
          inner.process(file, (data) => dropForeignMarkerLines(fn(data), own));
  return { getAbstractFileByPath: (vaultPath) => inner.getAbstractFileByPath(vaultPath), process };
}

function appOf(vault: VaultLike): App {
  return { vault } as unknown as App;
}

// ---------------------------------------------------------------- 一轮注入

interface RunResult extends EditRunOutcome {
  variant: AppVariant;
  where: string;
  editWhere: string;
  /** 回报之后后端给这一步记的状态。 */
  stepStatus: string | null;
  proposalStatus: string | null;
  dispatchedSteps: number;
  runError: string | null;
  /** 有违反时保留的临时目录（只在正常的链路上保留）。 */
  keptDir: string | null;
  /** 有违反时被注入的那篇笔记的全文。 */
  targetText: string | null;
}

async function runOne(prepared: PreparedFixture, edit: PreparedEdit, variant: AppVariant): Promise<RunResult> {
  const { run } = edit;
  const target = prepared.reference.steps[run.stepIndex];
  const where = describeWhere(prepared, run);
  const dirs = copyPristine(tempRoot, prepared.pristine, variant, prepared.spec.name, `${run.stepIndex}-${run.edit}${run.moment}`);
  const backend = await startBackend(dirs);
  const own = ownOpIds(prepared);
  // 出错时保留这一轮的临时目录方便排查；正常跑完时只在正常链路上有违反才保留。
  let keep = true;
  try {
    const client = newClient(backend);
    await submitDecisions(client, prepared, REVIEWER);
    const injection: Injection = { edit, armed: true, fired: false, editedSha256: null, callbacks: 0, problem: null };
    const app = appOf(variantVault(dirs.vault, injectedVault(dirs.vault, injection), variant, own));
    const dispatched: WritebackStep[] = [];
    /** 回报接口的回复里后端给每一步记的状态（/relation/proposals 不带操作的执行状态，见 AckedStep 的说明）。 */
    const ackStatuses = new Map<string, string>();
    const seen: { result: StepExecutionResult | null; firedEarly: string | null } = { result: null, firedEarly: null };
    let runError: string | null = null;
    try {
      await runProposalSteps(app, client, prepared.proposalId, {
        afterExecute: (step, result) => {
          dispatched.push(structuredClone(step));
          if (step.step_id === target.step_id) {
            seen.result = result;
          } else if (seen.result === null && injection.fired && seen.firedEarly === null) {
            seen.firedEarly = `编辑在第 seq ${step.seq} 步（${step.note_path}）执行时就落盘了，不是被注入的那一步`;
          }
        },
        afterAck: (step, _result, ack) => {
          ackStatuses.set(step.step_id, ack.step_status);
        }
      });
    } catch (error) {
      runError = describeError(error);
    }

    // 注入之后的现场必须是表里说的那样，否则这次注入不算数（脚本出错，不是不变量违反）。
    if (!injection.fired || injection.editedSha256 === null) {
      throw new HarnessFailure(`${where}：编辑没有落盘${runError ? `（提案执行停在：${runError}）` : ""}`);
    }
    if (injection.problem !== null) {
      throw new HarnessFailure(`${where}：${injection.problem}`);
    }
    if (seen.firedEarly !== null) {
      throw new HarnessFailure(`${where}：${seen.firedEarly}`);
    }
    const wantCallbacks = run.moment === "T1" ? 1 : 2;
    if (injection.callbacks !== wantCallbacks) {
      throw new HarnessFailure(`${where}：这一步的回调应当被调用 ${wantCallbacks} 次，实际 ${injection.callbacks} 次`);
    }
    const dispatchedTarget = dispatched.find((step) => step.step_id === target.step_id);
    const opIds = (step: WritebackStep | undefined): string => (step?.ops ?? []).map((op) => op.op_id).join(",");
    if (dispatchedTarget === undefined || opIds(dispatchedTarget) !== opIds(target)) {
      throw new HarnessFailure(`${where}：下发的这一步和参照运行里的不一样（操作 ${opIds(dispatchedTarget) || "无"}，参照 ${opIds(target)}）`);
    }

    // 跑完后读现场，再把这次下发过的每一步交给（同一种）假 App 再执行一遍（K6）。
    const replayApp = appOf(variantVault(dirs.vault, injectedVault(dirs.vault, null), variant, own));
    const base = await observe(dirs, newClient(backend), prepared.proposalId, dispatched, replayApp, runError);
    const ackedSteps: AckedStep[] = dispatched.map((step) => ({
      step_id: step.step_id,
      seq: step.seq,
      note_path: step.note_path,
      op_ids: step.ops.map((op) => op.op_id),
      status: ackStatuses.get(step.step_id) ?? null
    }));
    const observed: EditObserved = {
      ...base,
      targetOutcome: seen.result?.outcome ?? null,
      targetStepStatus: ackStatuses.get(target.step_id) ?? null,
      ackedSteps
    };
    const expected: EditExpected = {
      edit: run.edit,
      targetNotePath: target.note_path,
      targetOpIds: target.ops.map((op) => op.op_id),
      allOps: [...prepared.approvedOps, ...prepared.unapprovedOps],
      approvedOps: prepared.approvedOps,
      referenceProposal: prepared.reference.expected.proposal,
      referenceStepIds: prepared.reference.steps.map((step) => step.step_id),
      referenceFingerprints: Object.fromEntries(
        [...prepared.reference.finalNotes].map(([notePath, bytes]) => [notePath, fingerprint(bytes.toString("utf8"))])
      ),
      editedSha256: injection.editedSha256,
      injectedLine: edit.injectedLine
    };
    const violations = checkEditInvariants(expected, observed);
    keep = violations.length > 0 && variant === "normal";
    return {
      fixture: prepared.spec.name,
      stepIndex: run.stepIndex,
      edit: run.edit,
      moment: run.moment,
      outcome: observed.targetOutcome,
      violations,
      variant,
      where,
      editWhere: edit.where,
      stepStatus: observed.targetStepStatus,
      proposalStatus: observed.proposal?.status ?? null,
      dispatchedSteps: dispatched.length,
      runError,
      keptDir: keep ? dirs.dir : null,
      targetText: violations.length > 0 ? (observed.notes[target.note_path]?.text ?? null) : null
    };
  } finally {
    await pool.stop(backend);
    if (!keep) {
      fs.rmSync(dirs.dir, { recursive: true, force: true });
    }
  }
}

function violationSummary(result: RunResult): string {
  if (result.violations.length === 0) {
    return "违反 0";
  }
  return `违反 ${result.violations.length}（${EDIT_INVARIANTS.filter((id) => result.violations.some((v) => v.invariant === id))
    .map((id) => `${id}×${result.violations.filter((v) => v.invariant === id).length}`)
    .join(" ")}）`;
}

async function runPlan(
  byName: Map<string, PreparedFixture>,
  edits: PreparedEdit[],
  variant: AppVariant,
  label: string
): Promise<RunResult[]> {
  const results: RunResult[] = [];
  for (const [index, edit] of edits.entries()) {
    const prepared = byName.get(edit.run.fixture) as PreparedFixture;
    const result = await runOne(prepared, edit, variant);
    results.push(result);
    say(
      `  ${label}[${index + 1}/${edits.length}] ${result.where}：这一步回报 ${result.outcome ?? "（没执行到）"}、`
        + `后端记 ${result.stepStatus ?? "（没记下）"}；提案 ${result.proposalStatus ?? "（读不到）"}，下发 ${result.dispatchedSteps} 步；`
        + violationSummary(result)
    );
  }
  return results;
}

// ---------------------------------------------------------------- 表格

function printFixtureTable(prepared: PreparedFixture, tally: EditTally | undefined, skipped: NotInjectable[]): void {
  const steps = prepared.reference.steps;
  const skippedCells = new Set(skipped.map((item) => `${item.run.stepIndex}:${cellOf(item.run.edit, item.run.moment)}`));
  say("");
  say(`夹具 ${prepared.spec.name}（${prepared.spec.title}）：${steps.length} 步，sha256 ${prepared.sha256}`);
  const titles = EDIT_CELLS.map(cellTitle);
  say(`| 步 | 笔记 | 第一个操作 | ${titles.join(" | ")} | 回报 stale | 回报 applied | 其他 | 违反 |`);
  say(`|---|---|---|${titles.map(() => "---").join("|")}|---|---|---|---|`);
  const stepIndices = [
    ...new Set([...(tally?.steps ?? []).map((step) => step.stepIndex), ...skipped.map((item) => item.run.stepIndex)])
  ].sort((left, right) => left - right);
  for (const stepIndex of stepIndices) {
    const step = tally?.steps.find((candidate) => candidate.stepIndex === stepIndex);
    const cells = EDIT_CELLS.map((cell: EditCell) =>
      skippedCells.has(`${stepIndex}:${cell}`) ? "—" : String(step?.runs[cell] ?? 0)
    );
    say(
      `| ${stepIndex + 1} | ${steps[stepIndex].note_path} | ${describeFirstOp(steps[stepIndex])} | ${cells.join(" | ")} | `
        + `${step?.outcomes.stale ?? 0} | ${step?.outcomes.applied ?? 0} | ${step?.outcomes.other ?? 0} | ${step?.violations ?? 0} |`
    );
  }
  if (tally) {
    say(
      `| 合计 | | | ${EDIT_CELLS.map((cell) => tally.runs[cell]).join(" | ")} | `
        + `${tally.outcomes.stale} | ${tally.outcomes.applied} | ${tally.outcomes.other} | ${tally.violations} |`
    );
  }
  const t = tally;
  say(
    `本夹具：注入 ${t?.injections ?? 0} 次（T1 ${t?.byMoment.T1 ?? 0}、T2 ${t?.byMoment.T2 ?? 0}）；`
      + `改正文 ${t?.bodyInjections ?? 0} 次，这一步回报 stale ${t?.bodyStale ?? 0} 次；`
      + `只加空行或标记行 ${t?.layoutInjections ?? 0} 次，回报 applied ${t?.layoutApplied ?? 0} 次；`
      + `覆盖用户修改 ${t?.overwrites ?? 0} 次；违反 ${t?.violations ?? 0} 次`
      + (skipped.length > 0 ? `；注入不了 ${skipped.length} 次（“—”的格子）` : "")
  );
}

// ---------------------------------------------------------------- 主流程

interface VariantSummary {
  name: string;
  title: string;
  models: string;
  mustViolate: EditInvariantId;
  fixture: string;
  injections: number;
  violations: number;
  runsWithViolations: number;
  violationsByInvariant: Record<EditInvariantId, number>;
  examples: Array<{ fixture: string; step: number; seq: number; note_path: string; edit: string; moment: string; invariant: string; detail: string }>;
}

/** 每条报出来的不变量举第一个例子（按注入计划的顺序），变体必须报的那条排在最前。 */
function examplesOf(results: RunResult[], prepared: PreparedFixture, first: EditInvariantId): VariantSummary["examples"] {
  const examples: VariantSummary["examples"] = [];
  for (const invariant of [first, ...EDIT_INVARIANTS.filter((id) => id !== first)]) {
    for (const result of results) {
      const violation = result.violations.find((candidate) => candidate.invariant === invariant);
      if (violation) {
        const step = prepared.reference.steps[result.stepIndex];
        examples.push({
          fixture: result.fixture,
          step: result.stepIndex + 1,
          seq: step.seq,
          note_path: step.note_path,
          edit: result.edit,
          moment: result.moment,
          invariant,
          detail: violation.detail
        });
        break;
      }
    }
  }
  return examples;
}

function printViolations(results: RunResult[]): void {
  for (const result of results.filter((candidate) => candidate.violations.length > 0)) {
    say(`  ${result.where}（编辑落在${result.editWhere}）：这一步回报 ${result.outcome ?? "（没执行到）"}，后端记 ${result.stepStatus ?? "（没记下）"}`
      + `${result.runError ? `；执行停下的原因 ${result.runError}` : ""}`);
    for (const violation of result.violations) {
      say(`    ${violation.invariant} ${violation.detail}`);
    }
    if (result.targetText !== null) {
      say("    被注入的那篇笔记跑完后的全文：");
      for (const line of result.targetText.split("\n")) {
        say(`      | ${line}`);
      }
    }
    if (result.keptDir) {
      say(`    临时目录保留在 ${result.keptDir}`);
    }
  }
}

async function main(): Promise<void> {
  const startedAt = Date.now();
  let options: Options;
  try {
    options = parseOptions(process.argv.slice(2));
  } catch (error) {
    console.error(error instanceof UsageError ? `${error.message}\n${USAGE}` : describeError(error));
    process.exitCode = 2;
    return;
  }
  jsonMode = options.json;
  const selected = options.fixtures.length === 0 ? FIXTURES : FIXTURES.filter((spec) => options.fixtures.includes(spec.name));

  say("关系提案写回：批准之后笔记又被改动的注入（E7）");
  const version = codeVersion();
  say(`代码版本：${describeCodeVersion(version)}`);
  tempRoot = fs.mkdtempSync(path.join(os.tmpdir(), "ks-writeback-edits-"));
  say(`临时目录：${tempRoot}`);
  say(
    `计划：${options.quick ? "--quick，每份夹具只注入第一步和最后一步" : "每份夹具的每一步"} × 四种编辑（U1–U4）× 两个时刻（T1、T2）；`
      + `夹具 ${selected.map((spec) => spec.name).join("、")}`
  );
  for (const edit of EDIT_KINDS) {
    say(`  ${edit}：${EDIT_LABELS[edit]}（核对 ${invariantsFor(edit).join("、")}）`);
  }
  for (const moment of EDIT_MOMENTS) {
    say(`  ${moment}：${MOMENT_LABELS[moment]}`);
  }
  say(`不变量：${EDIT_INVARIANTS.map((id) => `${id} ${EDIT_INVARIANT_LABELS[id]}`).join("；")}`);

  let failure: unknown = null;
  let mainResults: RunResult[] = [];
  let tallies: EditTally[] = [];
  const prepared: PreparedFixture[] = [];
  const variantSummaries: VariantSummary[] = [];
  let plan: PlannedEdit[] = [];
  const skipped: NotInjectable[] = [];
  const coverageProblems: string[] = [];
  try {
    say("");
    say("夹具（正式编译器生成，笔记全部编造；每份先不注入跑一遍作参照）：");
    for (const spec of selected) {
      const fixture = await prepareFixture(spec);
      prepared.push(fixture);
      say(`  ${spec.name}：sha256 ${fixture.sha256}；${fixture.fixture.items.length} 个条目，${fixture.reference.steps.length} 步：`
        + fixture.reference.steps.map((step) => `seq ${step.seq} ${step.note_path}（${step.ops.length} 个操作）`).join("、"));
    }
    const byName = new Map(prepared.map((fixture) => [fixture.spec.name, fixture]));

    plan = buildEditPlan(
      prepared.map((fixture) => ({ name: fixture.spec.name, stepCount: fixture.reference.steps.length })),
      { quick: options.quick }
    );
    const edits: PreparedEdit[] = [];
    for (const run of plan) {
      const edit = prepareEdit(byName.get(run.fixture) as PreparedFixture, run);
      if ("reason" in edit) {
        skipped.push(edit);
      } else {
        edits.push(edit);
      }
    }
    say("");
    say("每一步的编辑落在哪（按这一步的第一个操作算，在夹具原样的笔记上）：");
    for (const fixture of prepared) {
      const stepIndices = [...new Set(edits.filter((edit) => edit.run.fixture === fixture.spec.name).map((edit) => edit.run.stepIndex))];
      for (const stepIndex of stepIndices) {
        const step = fixture.reference.steps[stepIndex];
        const at = (kind: string): string =>
          edits.find((edit) => edit.run.fixture === fixture.spec.name && edit.run.stepIndex === stepIndex && edit.run.edit === kind)?.where
          ?? "注入不了";
        say(
          `  ${fixture.spec.name} 第 ${stepIndex + 1} 步（${step.note_path}，${describeFirstOp(step)}）：`
            + `U1 ${at("U1")}；U2 ${at("U2")}；U3 ${at("U3")}；U4 ${at("U4")}`
        );
      }
    }
    say(`注入不了的：${skipped.length === 0 ? "无（计划里每一步的四种编辑 × 两个时刻都能注入）" : ""}`);
    for (const item of skipped) {
      say(`  ${item.where}：${item.reason}`);
    }

    say("");
    say(`注入：${edits.length} 次（计划 ${plan.length} 次，注入不了 ${skipped.length} 次）`);
    mainResults = await runPlan(byName, edits, "normal", "");
    tallies = tallyEdits(mainResults);
    for (const fixture of prepared) {
      const tally = tallies.find((candidate) => candidate.fixture === fixture.spec.name);
      const fixtureSkipped = skipped.filter((item) => item.run.fixture === fixture.spec.name);
      printFixtureTable(fixture, tally, fixtureSkipped);
      // 表是从实际跑完的轮次数出来的；再核对一遍计划里每一步的每一格都恰好注入了一次（注入不了的除外）。
      for (const run of plan.filter((candidate) => candidate.fixture === fixture.spec.name)) {
        const cell = cellOf(run.edit, run.moment);
        const want = fixtureSkipped.some((item) => item.run.stepIndex === run.stepIndex && cellOf(item.run.edit, item.run.moment) === cell) ? 0 : 1;
        const got = tally?.steps.find((step) => step.stepIndex === run.stepIndex)?.runs[cell] ?? 0;
        if (got !== want) {
          coverageProblems.push(`${fixture.spec.name} 第 ${run.stepIndex + 1} 步 ${cellTitle(cell)}：注入了 ${got} 次，应为 ${want} 次`);
        }
      }
    }

    const variantFixture = prepared[0];
    const variantEdits = edits.filter((edit) => edit.run.fixture === variantFixture.spec.name);
    for (const broken of BROKEN_VARIANTS) {
      say("");
      say(`变体“${broken.title}”（只存在于本脚本里）：${broken.models}。在夹具 ${variantFixture.spec.name} 上跑同样的 ${variantEdits.length} 次注入`);
      const results = await runPlan(byName, variantEdits, broken.name, `${broken.name} `);
      const tally = totalTally(results);
      const summary: VariantSummary = {
        name: broken.name,
        title: broken.title,
        models: broken.models,
        mustViolate: broken.mustViolate,
        fixture: variantFixture.spec.name,
        injections: tally.injections,
        violations: tally.violations,
        runsWithViolations: tally.runsWithViolations,
        violationsByInvariant: tally.violationsByInvariant,
        examples: examplesOf(results, variantFixture, broken.mustViolate)
      };
      variantSummaries.push(summary);
      say(
        `变体“${broken.title}”：注入 ${summary.injections} 次，违反 ${summary.violations} 次`
          + `（${EDIT_INVARIANTS.map((id) => `${id} ${summary.violationsByInvariant[id]}`).join("、")}），有违反的轮数 ${summary.runsWithViolations}`
      );
      for (const example of summary.examples) {
        say(
          `  例子：夹具 ${example.fixture} 第 ${example.step} 步（seq ${example.seq}，${example.note_path}）`
            + `${example.edit}·${example.moment} → ${example.invariant} ${example.detail}`
        );
      }
    }
  } catch (error) {
    failure = error;
  }

  await pool.killAll();
  const leftovers = pool.leftovers();
  const seconds = (Date.now() - startedAt) / 1000;
  const total = totalTally(mainResults);

  const problems: string[] = [];
  if (failure !== null) {
    problems.push(`脚本出错：${failure instanceof HarnessFailure ? failure.message : describeError(failure)}`);
  }
  if (failure === null) {
    problems.push(...coverageProblems);
    if (total.violations > 0) {
      problems.push(`正常的写回链路上有 ${total.violations} 次违反（见上面的明细）`);
    }
    for (const summary of variantSummaries) {
      if (summary.violationsByInvariant[summary.mustViolate] === 0) {
        problems.push(`变体“${summary.title}”没有报出 ${summary.mustViolate} 违反：这套检查抓不到它模拟的错`);
      }
    }
  }
  if (leftovers.length > 0 || pool.liveChildren.size > 0) {
    problems.push(`还有没退出的后端进程：${leftovers.join(", ")}`);
  }

  say("");
  if (total.violations > 0) {
    say("违反明细：");
    printViolations(mainResults);
  }
  if (failure !== null) {
    if (!(failure instanceof HarnessFailure) && failure instanceof Error && failure.stack) {
      say(failure.stack);
    }
    const tail = pool.lastOutput.join("").trim().split("\n").slice(-15);
    if (tail.length > 0 && tail[0] !== "") {
      say("最近一个后端进程的输出（末尾）：");
      for (const line of tail) {
        say(`  | ${line}`);
      }
    }
  }
  const keepTemp = problems.length > 0;
  if (keepTemp) {
    say(`临时目录保留在 ${tempRoot}，方便排查`);
  } else {
    fs.rmSync(tempRoot, { recursive: true, force: true });
  }
  for (const problem of problems) {
    say(`没通过：${problem}`);
  }
  const stepCount = prepared.reduce((sum, fixture) => sum + fixture.reference.steps.length, 0);
  say(
    `起后端 ${pool.startCount} 次，${pool.startedPids.length} 个后端进程`
      + `${leftovers.length === 0 ? "都已退出" : `里还有 ${leftovers.length} 个活着`}；`
      + `${keepTemp ? "临时目录保留" : "临时目录已删除"}；用时 ${seconds.toFixed(1)} 秒`
  );
  say(
    `${prepared.length} 份夹具共 ${stepCount} 步${options.quick ? "（--quick 只注入第一步和最后一步）" : ""}；`
      + `计划 ${plan.length} 次，注入不了 ${skipped.length} 次；T1 ${total.byMoment.T1} 次、T2 ${total.byMoment.T2} 次；`
      + `改正文的注入里这一步回报 stale ${total.bodyStale} 次（共 ${total.bodyInjections} 次），`
      + `只加空行或标记行的注入里回报 applied ${total.layoutApplied} 次（共 ${total.layoutInjections} 次）；`
      + `违反按不变量：${EDIT_INVARIANTS.map((id) => `${id} ${total.violationsByInvariant[id]}`).join("、")}`
  );
  say(summarySentence(total, skipped.length));

  if (options.json) {
    const summary = {
      code_version: version,
      quick: options.quick,
      fixtures: prepared.map((fixture) => {
        const tally = tallies.find((candidate) => candidate.fixture === fixture.spec.name);
        return {
          name: fixture.spec.name,
          title: fixture.spec.title,
          sha256: fixture.sha256,
          steps: fixture.reference.steps.map((step) => ({
            seq: step.seq,
            note_path: step.note_path,
            ops: step.ops.length,
            first_op: describeFirstOp(step)
          })),
          injections: tally?.injections ?? 0,
          injections_by_cell: tally?.runs ?? null,
          by_moment: tally?.byMoment ?? null,
          outcomes: tally?.outcomes ?? null,
          body_injections: tally?.bodyInjections ?? 0,
          body_stale: tally?.bodyStale ?? 0,
          layout_injections: tally?.layoutInjections ?? 0,
          layout_applied: tally?.layoutApplied ?? 0,
          overwrites: tally?.overwrites ?? 0,
          violations: tally?.violations ?? 0,
          violations_by_invariant: tally?.violationsByInvariant ?? null,
          per_step: (tally?.steps ?? []).map((step) => ({
            step: step.stepIndex + 1,
            seq: fixture.reference.steps[step.stepIndex].seq,
            note_path: fixture.reference.steps[step.stepIndex].note_path,
            injections_by_cell: step.runs,
            outcomes: step.outcomes,
            violations: step.violations
          }))
        };
      }),
      not_injectable: skipped.map((item) => ({
        fixture: item.run.fixture,
        step: item.run.stepIndex + 1,
        edit: item.run.edit,
        moment: item.run.moment,
        reason: item.reason
      })),
      totals: {
        planned: plan.length,
        injections: total.injections,
        by_moment: total.byMoment,
        outcomes: total.outcomes,
        body_injections: total.bodyInjections,
        body_stale: total.bodyStale,
        body_clean: total.bodyClean,
        layout_injections: total.layoutInjections,
        layout_applied: total.layoutApplied,
        layout_clean: total.layoutClean,
        overwrites: total.overwrites,
        violations: total.violations,
        violations_by_invariant: total.violationsByInvariant
      },
      variants: variantSummaries.map((variant) => ({
        name: variant.name,
        title: variant.title,
        models: variant.models,
        must_violate: variant.mustViolate,
        fixture: variant.fixture,
        injections: variant.injections,
        violations: variant.violations,
        runs_with_violations: variant.runsWithViolations,
        violations_by_invariant: variant.violationsByInvariant,
        examples: variant.examples
      })),
      violations: mainResults
        .filter((result) => result.violations.length > 0)
        .map((result) => ({ where: result.where, outcome: result.outcome, step_status: result.stepStatus, violations: result.violations })),
      backend_starts: pool.startCount,
      seconds: Number(seconds.toFixed(1)),
      problems,
      summary: summarySentence(total, skipped.length)
    };
    console.log(JSON.stringify(summary, null, 2));
  }
  process.exitCode = problems.length === 0 ? 0 : 1;
}

await main();
