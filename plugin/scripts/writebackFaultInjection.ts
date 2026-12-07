// 关系提案写回：故障注入（W12）。用法：cd plugin && npm run inject:writeback [-- --quick] [-- --fixture <名字>] [-- --json]
//
// 被测的东西和演示（writebackFailureDemo.ts）一样，只有 Obsidian 的 App 是假的：后端是真实的 uvicorn 进程
// （临时库、临时笔记目录、空闲端口），“后端崩溃”是对它发 SIGKILL；接口客户端是正式的 KnowledgeStewardApiClient；
// 执行循环和对账是正式的 runProposalSteps / reconcileOnStartup；执行器是正式的 runWritebackStep；
// 补丁由正式的编译器（eval/writeback/demo_fixture.py --variant）产生；假 App 是 testing/dirBackedApp.ts。
//
// 一步的流程是：取到这一步 → 写文件 → 回报后端 → 后端记下。对每份夹具的每一步注入六种单次故障
// （F1–F6，见 testing/faultInjection.ts）和两种两次故障（F2、F3 在恢复时同一步再来一次），
// 注入点全在这个脚本里：假 App 的包装（F1）、接口客户端的包装（F4）、现成的 afterExecute / afterAck 钩子（F2、F3、F5、F6）。
// 正式代码一行没动。注入之后一律走真实的恢复路径：后端被杀的重新起（同一个库、同一个笔记目录），
// 然后用新的假 App 和新的接口客户端调 reconcileOnStartup，把提案跑完，再核对 I1–I5。
//
// 两个故意弄坏的变体（只存在于这个脚本里）跑同样的注入计划，必须报出违反，否则退出码非 0。
// 每一轮用一份从夹具原样复制出来的临时目录和库。笔记全部是编造的。

import { createHash } from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

import type { App } from "obsidian";

import { KnowledgeStewardApiClient } from "../src/api/client.ts";
import {
  RELATION_API_VERSION,
  reconcileOnStartup,
  runProposalSteps,
  type ProposalRunHooks,
  type RelationWritebackApi
} from "../src/writeback/proposalRunner.ts";
import type { Decision, ItemDecision, StepOutcome, WritebackStep } from "../src/writeback/relationContracts.ts";
import { runWritebackStep } from "../src/writeback/stepExecutor.ts";
import { createDirBackedApp } from "../src/writeback/testing/dirBackedApp.ts";
import {
  FAULT_LABELS,
  INVARIANTS,
  INVARIANT_LABELS,
  PLAN_KINDS,
  RECOVERY_PATHS,
  RECOVERY_PATH_LABELS,
  SINGLE_FAULTS,
  buildInjectionPlan,
  checkInvariants,
  classifyRecovery,
  hideOpMarkers,
  planKindTitle,
  tallyRuns,
  type ExpectedState,
  type FixtureTally,
  type ObservedState,
  type OpRef,
  type PlannedRun,
  type ProposalState,
  type RecoveryPath,
  type ReexecutionRecord,
  type RunOutcome,
  type SingleFault
} from "../src/writeback/testing/faultInjection.ts";
import {
  BackendPool,
  HarnessFailure,
  REQUEST_TIMEOUT_MS,
  codeVersion,
  describeCodeVersion,
  describeError,
  runFixture,
  type Backend,
  type BackendDirs,
  type Fixture
} from "./lib/backendHarness.ts";

// ---------------------------------------------------------------- 夹具和变体

interface FixtureSpec {
  name: string;
  title: string;
  /** 按条目顺序的决定（relation 用来核对夹具没变样）；null = 全部批准。 */
  decisions: Array<{ relation: string; decision: Decision }> | null;
}

const FIXTURES: FixtureSpec[] = [
  { name: "demo", title: "演示用的那份：合并、取代、互链各一条", decisions: null },
  { name: "links", title: "只有互链、条目多：6 条互链，其中两条落在新笔记的同一节后面", decisions: null },
  {
    name: "shared_note",
    title: "几个条目改同一篇笔记：合并、互链、取代都落在 项目/路线图.md，另有一条互链",
    decisions: null
  },
  {
    name: "unapproved",
    title: "有没被批准的条目：4 条里第 2 条（取代）拒绝、第 3 条（合并）跳过",
    decisions: [
      { relation: "link", decision: "approve" },
      { relation: "supersede", decision: "reject" },
      { relation: "merge", decision: "skip" },
      { relation: "link", decision: "approve" }
    ]
  }
];

type AppVariant = "normal" | "blind" | "lost_write";

interface BrokenVariant {
  name: Exclude<AppVariant, "normal">;
  title: string;
  models: string;
}

const BROKEN_VARIANTS: BrokenVariant[] = [
  {
    name: "blind",
    title: "看不见编号",
    models:
      "假 App 读笔记时把每个操作编号的标记换成另一个编号（每位十六进制 0↔f、1↔e…），写回时换回来；"
      + "标记行的形状不变、指纹不变，但执行器在笔记里找不到自己的编号，认不出“已经写过”"
  },
  {
    name: "lost_write",
    title: "写入丢失",
    models: "假 App 的 Vault.process 照常调回调、返回成功，但写回的是读到的原文，新内容不落盘"
  }
];

function proposalIdOf(spec: FixtureSpec): string {
  return `prop_fi_${spec.name}`;
}

// ---------------------------------------------------------------- 参数和输出

interface Options {
  quick: boolean;
  fixtures: string[];
  json: boolean;
}

class UsageError extends Error {}

const USAGE = "用法：npm run inject:writeback -- [--quick] [--fixture <名字>]... [--json]"
  + `\n  --quick           每份夹具只注入第一步和最后一步（开发时用）`
  + `\n  --fixture <名字>  只跑这份夹具（可以给多次）：${FIXTURES.map((spec) => spec.name).join("、")}`
  + `\n  --json            人看的输出改到标准错误，标准输出只打印一份机器可读的汇总（JSON）`;

function parseOptions(argv: string[]): Options {
  const options: Options = { quick: false, fixtures: [], json: false };
  for (let index = 0; index < argv.length; index += 1) {
    const arg = argv[index];
    if (arg === "--quick") {
      options.quick = true;
    } else if (arg === "--json") {
      options.json = true;
    } else if (arg === "--fixture" || arg.startsWith("--fixture=")) {
      const name = arg === "--fixture" ? argv[++index] : arg.slice("--fixture=".length);
      if (!name || !FIXTURES.some((spec) => spec.name === name)) {
        throw new UsageError(`不认识的夹具：${name ?? "（没给）"}`);
      }
      if (!options.fixtures.includes(name)) {
        options.fixtures.push(name);
      }
    } else {
      throw new UsageError(`不认识的参数：${arg}`);
    }
  }
  return options;
}

let jsonMode = false;

function say(line = ""): void {
  if (jsonMode) {
    console.error(line);
  } else {
    console.log(line);
  }
}

function sha256hex(bytes: Buffer | string): string {
  return createHash("sha256").update(bytes).digest("hex");
}

// ---------------------------------------------------------------- 临时目录、笔记

interface RunDirs extends BackendDirs {
  dir: string;
}

let tempRoot = "";

function dirsAt(dir: string): RunDirs {
  return {
    dir,
    vault: path.join(dir, "vault"),
    db: path.join(dir, "index.sqlite3"),
    trace: path.join(dir, "traces", "ask_runtime.jsonl")
  };
}

/** 从夹具刚生成时的样子原样复制一份（笔记目录和库），每一轮都从同一个起点开始。 */
function copyPristine(pristine: RunDirs, ...parts: string[]): RunDirs {
  const target = path.join(tempRoot, "runs", ...parts);
  fs.rmSync(target, { recursive: true, force: true });
  fs.cpSync(pristine.dir, target, { recursive: true });
  return dirsAt(target);
}

/** 笔记目录里的全部文件：库内路径（"/" 分隔）→ 字节。 */
function readNotes(vault: string): Map<string, Buffer> {
  const notes = new Map<string, Buffer>();
  const walk = (dir: string, prefix: string): void => {
    const entries = fs.readdirSync(dir, { withFileTypes: true });
    entries.sort((left, right) => (left.name < right.name ? -1 : left.name > right.name ? 1 : 0));
    for (const entry of entries) {
      const relative = prefix ? `${prefix}/${entry.name}` : entry.name;
      const full = path.join(dir, entry.name);
      if (entry.isDirectory()) {
        walk(full, relative);
      } else if (entry.isFile()) {
        notes.set(relative, fs.readFileSync(full));
      }
    }
  };
  walk(vault, "");
  return notes;
}

function shaMap(notes: Map<string, Buffer>): Record<string, string> {
  const result: Record<string, string> = {};
  for (const [notePath, bytes] of notes) {
    result[notePath] = sha256hex(bytes);
  }
  return result;
}

function noteFile(vault: string, notePath: string): string {
  return path.join(vault, ...notePath.split("/"));
}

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

async function crashBackend(backend: Backend): Promise<void> {
  await pool.crash(backend);
  if (backend.child.signalCode !== "SIGKILL") {
    throw new HarnessFailure(`后端不是被 SIGKILL 杀掉的：${backend.child.signalCode}`);
  }
}

function newClient(backend: Backend): KnowledgeStewardApiClient {
  return new KnowledgeStewardApiClient(`http://127.0.0.1:${backend.port}`, REQUEST_TIMEOUT_MS);
}

// ---------------------------------------------------------------- 夹具准备和参照运行

interface Reference {
  /** 下发的顺序，就是 seq 的顺序；一步一篇笔记。 */
  steps: WritebackStep[];
  finalNotes: Map<string, Buffer>;
  expected: ExpectedState;
}

interface PreparedFixture {
  spec: FixtureSpec;
  proposalId: string;
  pristine: RunDirs;
  fixture: Fixture;
  sha256: string;
  decisions: ItemDecision[];
  approvedOps: OpRef[];
  unapprovedOps: OpRef[];
  pristineNotes: Map<string, Buffer>;
  reference: Reference;
}

function fixtureSha256(fixture: Fixture, notes: Map<string, Buffer>): string {
  const hash = createHash("sha256");
  hash.update(JSON.stringify(fixture));
  for (const notePath of [...notes.keys()].sort()) {
    hash.update(`\0${notePath}\0`);
    hash.update(notes.get(notePath) as Buffer);
  }
  return hash.digest("hex");
}

function decisionsFor(spec: FixtureSpec, fixture: Fixture): ItemDecision[] {
  if (spec.decisions === null) {
    return fixture.items.map((item) => ({ item_id: item.item_id, decision: "approve" as const }));
  }
  const planned = spec.decisions;
  if (planned.length !== fixture.items.length) {
    throw new HarnessFailure(`夹具 ${spec.name} 有 ${fixture.items.length} 个条目，决定写了 ${planned.length} 个`);
  }
  return fixture.items.map((item, index) => {
    if (item.relation !== planned[index].relation) {
      throw new HarnessFailure(`夹具 ${spec.name} 第 ${index + 1} 个条目是 ${item.relation}，决定按 ${planned[index].relation} 写的`);
    }
    return { item_id: item.item_id, decision: planned[index].decision };
  });
}

async function submitDecisions(client: KnowledgeStewardApiClient, prepared: Omit<PreparedFixture, "reference">): Promise<void> {
  const response = await client.submitRelationDecision(prepared.proposalId, {
    reviewer: "fault-injection",
    decisions: prepared.decisions
  });
  const want: Record<Decision, string> = { approve: "approved", reject: "rejected", skip: "skipped" };
  const wrong = prepared.decisions.filter((decision) => {
    const item = response.items.find((candidate) => candidate.item_id === decision.item_id);
    return item?.status !== want[decision.decision];
  });
  if (response.proposal_status !== "executing" || wrong.length > 0) {
    throw new HarnessFailure(
      `夹具 ${prepared.spec.name} 提交决定后提案是 ${response.proposal_status}，`
        + `状态不对的条目：${wrong.map((decision) => decision.item_id).join("、") || "无"}`
    );
  }
}

async function loadProposalState(client: KnowledgeStewardApiClient, proposalId: string): Promise<ProposalState | null> {
  const listed = await client.listRelationProposals();
  const proposal = listed.proposals.find((candidate) => candidate.proposal_id === proposalId);
  if (!proposal) {
    return null;
  }
  return {
    status: proposal.status,
    items: proposal.items.map((item) => ({
      item_id: item.item_id,
      status: item.status,
      status_detail: item.status_detail ?? null,
      ops: item.ops.map((op) => ({ op_id: op.op_id, status: op.status }))
    }))
  };
}

/** 恢复跑完后读一遍现场（I1–I4 用），再把每一步交给执行器执行一遍（I5）。 */
async function observe(
  dirs: RunDirs,
  client: KnowledgeStewardApiClient,
  proposalId: string,
  steps: WritebackStep[],
  variant: AppVariant,
  recoveryError: string | null
): Promise<ObservedState> {
  const notes: Record<string, { text: string; sha256: string }> = {};
  for (const [notePath, bytes] of readNotes(dirs.vault)) {
    notes[notePath] = { text: bytes.toString("utf8"), sha256: sha256hex(bytes) };
  }
  let proposal: ProposalState | null = null;
  try {
    proposal = await loadProposalState(client, proposalId);
  } catch {
    proposal = null;
  }
  let unconfirmedStepIds: string[] | null = null;
  try {
    unconfirmedStepIds = (await client.listUnconfirmedRelationSteps()).steps.map((step) => step.step_id);
  } catch {
    unconfirmedStepIds = null;
  }

  const before = shaMap(readNotes(dirs.vault));
  const app = baseApp(dirs.vault, variant);
  const records: ReexecutionRecord[] = [];
  let error: string | null = null;
  try {
    for (const step of steps) {
      const result = await runWritebackStep(app, step);
      records.push({
        seq: step.seq,
        note_path: step.note_path,
        outcome: result.error_code ? `${result.outcome}/${result.error_code}` : result.outcome
      });
    }
  } catch (caught) {
    error = describeError(caught);
  }
  const after = shaMap(readNotes(dirs.vault));
  return {
    notes,
    proposal,
    unconfirmedStepIds,
    recoveryError,
    reexecution: { before, after, steps: records, error }
  };
}

async function prepareFixture(spec: FixtureSpec): Promise<PreparedFixture> {
  const proposalId = proposalIdOf(spec);
  const pristine = dirsAt(path.join(tempRoot, "fixtures", spec.name));
  fs.mkdirSync(pristine.dir, { recursive: true });
  const fixture = runFixture(pristine, proposalId, spec.name);
  const pristineNotes = readNotes(pristine.vault);
  const decisions = decisionsFor(spec, fixture);
  const approved = new Set(decisions.filter((decision) => decision.decision === "approve").map((decision) => decision.item_id));
  const opsOf = (keep: boolean): OpRef[] =>
    fixture.items
      .filter((item) => approved.has(item.item_id) === keep)
      .flatMap((item) => item.ops.map((op) => ({ op_id: op.op_id, item_id: item.item_id, note_path: op.note_path })));
  const prepared = {
    spec,
    proposalId,
    pristine,
    fixture,
    sha256: fixtureSha256(fixture, pristineNotes),
    decisions,
    approvedOps: opsOf(true),
    unapprovedOps: opsOf(false),
    pristineNotes
  };
  return { ...prepared, reference: await referenceRun(prepared) };
}

/** 不出故障跑一遍，记下下发的每一步、每篇笔记最后的内容、提案和条目的最终状态。参照运行自己也要满足 I1–I5。 */
async function referenceRun(prepared: Omit<PreparedFixture, "reference">): Promise<Reference> {
  const dirs = copyPristine(prepared.pristine, "reference", prepared.spec.name);
  const backend = await startBackend(dirs);
  try {
    const client = newClient(backend);
    await submitDecisions(client, prepared);
    const steps: WritebackStep[] = [];
    const outcomes: StepOutcome[] = [];
    await runProposalSteps(createDirBackedApp(dirs.vault).app, client, prepared.proposalId, {
      afterExecute: (step, result) => {
        steps.push(structuredClone(step));
        outcomes.push(result.outcome);
      }
    });
    const where = `夹具 ${prepared.spec.name} 的参照运行`;
    if (steps.length === 0 || outcomes.some((outcome) => outcome !== "applied")) {
      throw new HarnessFailure(`${where}：每一步都应当 applied，实际 ${outcomes.join("、") || "一步都没有"}`);
    }
    if (steps.some((step, index) => step.seq !== index) || new Set(steps.map((step) => step.note_path)).size !== steps.length) {
      throw new HarnessFailure(`${where}：步骤应当按 seq 0、1、2… 下发，一步一篇笔记`);
    }
    const finalNotes = readNotes(dirs.vault);
    const proposal = await loadProposalState(client, prepared.proposalId);
    if (proposal === null) {
      throw new HarnessFailure(`${where}：读不到提案`);
    }
    const expected: ExpectedState = {
      approvedOps: prepared.approvedOps,
      unapprovedOps: prepared.unapprovedOps,
      noteSha256: shaMap(finalNotes),
      proposal
    };
    const observed = await observe(dirs, client, prepared.proposalId, steps, "normal", null);
    const violations = checkInvariants(expected, observed);
    if (proposal.status !== "done" || violations.length > 0) {
      throw new HarnessFailure(
        `${where}：提案 ${proposal.status}，不满足的不变量：${violations.map((v) => `${v.invariant} ${v.detail}`).join("；") || "无"}`
      );
    }
    return { steps, finalNotes, expected };
  } finally {
    await pool.stop(backend);
    fs.rmSync(dirs.dir, { recursive: true, force: true });
  }
}

// ---------------------------------------------------------------- 假 App 的变体和注入的包装

interface VaultLike {
  getAbstractFileByPath(vaultPath: string): unknown;
  process(file: { path: string }, fn: (data: string) => string): Promise<string>;
}

/** 正常的假 App，或两个故意弄坏的变体。 */
function baseApp(vault: string, variant: AppVariant): App {
  const inner = createDirBackedApp(vault).app;
  if (variant === "normal") {
    return inner;
  }
  const innerVault = inner.vault as unknown as VaultLike;
  const process =
    variant === "blind"
      ? (file: { path: string }, fn: (data: string) => string): Promise<string> =>
          innerVault.process(file, (data) => {
            const hidden = hideOpMarkers(data);
            return hidden.restore(fn(hidden.text));
          })
      : (file: { path: string }, fn: (data: string) => string): Promise<string> =>
          innerVault.process(file, (data) => {
            fn(data);
            return data;
          });
  const vaultApi: VaultLike = {
    getAbstractFileByPath: (vaultPath) => innerVault.getAbstractFileByPath(vaultPath),
    process
  };
  return { vault: vaultApi } as unknown as App;
}

/** 插件进程死掉（F1、F2、F6）：从这一刻起这个实例什么都不再做。 */
class InjectedCrash extends Error {
  constructor(message: string) {
    super(message);
    this.name = "InjectedCrash";
  }
}

/** 回报的回复丢了（F4）：后端已经记下，插件这边以为失败。 */
class InjectedLostReply extends Error {
  constructor(message: string) {
    super(message);
    this.name = "InjectedLostReply";
  }
}

interface Injection {
  fault: SingleFault;
  armed: boolean;
  fired: boolean;
}

/** 一个“插件实例”：一个假 App 和一个接口客户端。死掉之后丢掉它，恢复时新建一个。 */
interface PluginInstance {
  app: App;
  api: RelationWritebackApi;
  dead: boolean;
}

function fire(injection: Injection): void {
  injection.armed = false;
  injection.fired = true;
}

function createPluginInstance(
  vault: string,
  backend: Backend,
  variant: AppVariant,
  target: WritebackStep,
  injection: Injection | null
): PluginInstance {
  const client = newClient(backend);
  const base = baseApp(vault, variant).vault as unknown as VaultLike;
  const instance: PluginInstance = { app: {} as App, api: {} as RelationWritebackApi, dead: false };
  const alive = (what: string): void => {
    if (instance.dead) {
      throw new InjectedCrash(`插件已经死了，不会再${what}`);
    }
  };
  const armed = (fault: SingleFault): boolean => injection !== null && injection.fault === fault && injection.armed;

  const vaultApi: VaultLike = {
    getAbstractFileByPath: (vaultPath) => {
      alive("读笔记");
      return base.getAbstractFileByPath(vaultPath);
    },
    process: async (file, fn) => {
      alive("写笔记");
      if (armed("F1") && file.path === target.note_path) {
        fire(injection as Injection);
        instance.dead = true;
        throw new InjectedCrash(`F1：插件在写 ${file.path} 之前死掉`);
      }
      return base.process(file, fn);
    }
  };
  instance.app = { vault: vaultApi } as unknown as App;
  instance.api = {
    nextRelationStep: async (proposalId) => {
      alive("取下一步");
      return client.nextRelationStep(proposalId);
    },
    ackRelationStep: async (stepId, result) => {
      alive("回报");
      const response = await client.ackRelationStep(stepId, result);
      if (armed("F4") && stepId === target.step_id) {
        fire(injection as Injection);
        throw new InjectedLostReply(`F4：${stepId} 的回报后端已经记下（${response.step_status}），回复在路上丢了`);
      }
      return response;
    },
    listUnconfirmedRelationSteps: async () => {
      alive("对账");
      return client.listUnconfirmedRelationSteps();
    },
    listRelationProposals: async (status) => {
      alive("对账");
      return client.listRelationProposals(status);
    }
  };
  return instance;
}

// ---------------------------------------------------------------- 一轮注入

interface Attempt {
  label: string;
  fault: SingleFault | null;
  /** 执行器对被注入那一步给出的结果（按时间顺序）。 */
  targetOutcomes: StepOutcome[];
  error: unknown;
}

interface RunContext {
  prepared: PreparedFixture;
  plan: PlannedRun;
  variant: AppVariant;
  target: WritebackStep;
  dirs: RunDirs;
  backend: Backend;
  backendDown: boolean;
  restarts: number;
}

interface RunResult extends RunOutcome {
  variant: AppVariant;
  where: string;
  attempts: Array<{ label: string; fault: SingleFault | null; targetOutcomes: StepOutcome[]; error: string | null }>;
  restarts: number;
  sceneChecks: number;
  /** 有违反时保留的临时目录。 */
  keptDir: string | null;
  /** 有违反时和参照运行不同的笔记的全文。 */
  differingNotes: Array<{ note_path: string; text: string }>;
}

function describeWhere(prepared: PreparedFixture, plan: PlannedRun): string {
  const step = prepared.reference.steps[plan.stepIndex];
  return `${prepared.spec.name} 第 ${plan.stepIndex + 1} 步（seq ${step.seq}，${step.note_path}）${planKindTitle(plan.kind)}`;
}

function attemptHooks(ctx: RunContext, attempt: Attempt, instance: PluginInstance, injection: Injection | null): ProposalRunHooks {
  const targetId = ctx.target.step_id;
  const armed = (fault: SingleFault): boolean => injection !== null && injection.fault === fault && injection.armed;
  return {
    afterExecute: async (step, result) => {
      if (step.step_id !== targetId) {
        return;
      }
      attempt.targetOutcomes.push(result.outcome);
      if (armed("F2")) {
        fire(injection as Injection);
        instance.dead = true;
        throw new InjectedCrash(`F2：插件写完 ${step.note_path}、回报之前死掉`);
      }
      if (armed("F3")) {
        await crashBackend(ctx.backend);
        ctx.backendDown = true;
        fire(injection as Injection);
      }
    },
    afterAck: async (step) => {
      if (step.step_id !== targetId) {
        return;
      }
      if (armed("F5")) {
        await crashBackend(ctx.backend);
        ctx.backendDown = true;
        fire(injection as Injection);
      }
      if (armed("F6")) {
        fire(injection as Injection);
        instance.dead = true;
        throw new InjectedCrash(`F6：插件在 ${step.note_path} 回报成功之后死掉`);
      }
    }
  };
}

/** 注入之后的现场必须是表里说的那个状态，否则这次注入不算数（脚本出错，不是不变量违反）。 */
async function checkScene(ctx: RunContext, fault: SingleFault, where: string): Promise<void> {
  const notePath = ctx.target.note_path;
  const bytes = fs.readFileSync(noteFile(ctx.dirs.vault, notePath));
  const written = fault !== "F1";
  const want = written ? ctx.prepared.reference.finalNotes.get(notePath) : ctx.prepared.pristineNotes.get(notePath);
  if (want === undefined || !bytes.equals(want)) {
    throw new HarnessFailure(`${where}：注入 ${fault} 之后 ${notePath} 应当${written ? "已经写好" : "没有变"}，实际不是`);
  }
  const unconfirmed = await newClient(ctx.backend).listUnconfirmedRelationSteps();
  const inFlight = unconfirmed.steps.some((step) => step.step_id === ctx.target.step_id);
  const wantInFlight = fault === "F1" || fault === "F2" || fault === "F3";
  if (inFlight !== wantInFlight) {
    throw new HarnessFailure(
      `${where}：注入 ${fault} 之后这一步应当${wantInFlight ? "还在“已下发、未确认”里" : "已经被后端记下"}，实际不是`
    );
  }
}

function checkStopReason(fault: SingleFault, error: unknown, where: string): void {
  const crash = error instanceof InjectedCrash;
  const lostReply = error instanceof InjectedLostReply;
  const ok =
    fault === "F1" || fault === "F2" || fault === "F6"
      ? crash
      : fault === "F4"
        ? lostReply
        : !crash && !lostReply;
  if (!ok) {
    throw new HarnessFailure(`${where}：注入 ${fault} 之后执行停下的原因不对：${describeError(error)}`);
  }
}

async function runOne(prepared: PreparedFixture, plan: PlannedRun, variant: AppVariant): Promise<RunResult> {
  const target = prepared.reference.steps[plan.stepIndex];
  const where = describeWhere(prepared, plan);
  const dirs = copyPristine(prepared.pristine, variant, prepared.spec.name, `${plan.stepIndex}-${plan.kind}`);
  const ctx: RunContext = {
    prepared,
    plan,
    variant,
    target,
    dirs,
    backend: await startBackend(dirs),
    backendDown: false,
    restarts: 0
  };
  // 出错时保留这一轮的临时目录方便排查；正常跑完时只在正常链路上有违反才保留。
  let keep = true;
  try {
    await submitDecisions(newClient(ctx.backend), prepared);
    const attempts: Attempt[] = [];
    let faultsFired = 0;
    let sceneChecks = 0;

    for (let index = 0; index < plan.faults.length; index += 1) {
      const fault = plan.faults[index];
      const injection: Injection = { fault, armed: true, fired: false };
      const attempt: Attempt = { label: index === 0 ? "原始执行" : `第 ${index} 次恢复`, fault, targetOutcomes: [], error: null };
      attempts.push(attempt);
      const instance = createPluginInstance(dirs.vault, ctx.backend, variant, target, injection);
      const hooks = attemptHooks(ctx, attempt, instance, injection);
      let stopped = false;
      try {
        if (index === 0) {
          await runProposalSteps(instance.app, instance.api, prepared.proposalId, hooks);
        } else {
          await reconcileOnStartup(instance.app, instance.api, hooks);
        }
      } catch (error) {
        stopped = true;
        attempt.error = error;
      }
      if (!injection.fired) {
        throw new HarnessFailure(`${where}：${attempt.label}里 ${fault} 没有触发`);
      }
      faultsFired += 1;
      if (!stopped) {
        throw new HarnessFailure(`${where}：${attempt.label}里注入 ${fault} 之后执行没有停下`);
      }
      checkStopReason(fault, attempt.error, where);
      if (ctx.backendDown) {
        ctx.backend = await startBackend(dirs);
        ctx.backendDown = false;
        ctx.restarts += 1;
      }
      if (variant === "normal") {
        await checkScene(ctx, fault, `${where}（${attempt.label}）`);
        sceneChecks += 1;
      }
    }

    const last: Attempt = { label: "最后一次恢复", fault: null, targetOutcomes: [], error: null };
    attempts.push(last);
    const instance = createPluginInstance(dirs.vault, ctx.backend, variant, target, null);
    try {
      await reconcileOnStartup(instance.app, instance.api, attemptHooks(ctx, last, instance, null));
    } catch (error) {
      last.error = error;
    }
    const recoveryError = last.error === null ? null : describeError(last.error);
    const observed = await observe(dirs, newClient(ctx.backend), prepared.proposalId, prepared.reference.steps, variant, recoveryError);
    const violations = checkInvariants(prepared.reference.expected, observed);
    const recoveryPath: RecoveryPath = classifyRecovery(attempts.slice(1).flatMap((attempt) => attempt.targetOutcomes));

    const differingNotes: RunResult["differingNotes"] = [];
    keep = violations.length > 0 && variant === "normal";
    if (keep) {
      for (const [notePath, note] of Object.entries(observed.notes)) {
        if (note.sha256 !== prepared.reference.expected.noteSha256[notePath]) {
          differingNotes.push({ note_path: notePath, text: note.text });
        }
      }
    }
    return {
      fixture: prepared.spec.name,
      stepIndex: plan.stepIndex,
      kind: plan.kind,
      faultsFired,
      path: recoveryPath,
      violations,
      variant,
      where,
      attempts: attempts.map((attempt) => ({
        label: attempt.label,
        fault: attempt.fault,
        targetOutcomes: attempt.targetOutcomes,
        error: attempt.error === null ? null : describeError(attempt.error)
      })),
      restarts: ctx.restarts,
      sceneChecks,
      keptDir: keep ? dirs.dir : null,
      differingNotes
    };
  } finally {
    if (!ctx.backendDown) {
      await pool.stop(ctx.backend);
    }
    if (!keep) {
      fs.rmSync(dirs.dir, { recursive: true, force: true });
    }
  }
}

// ---------------------------------------------------------------- 表格

function countLine(counts: Record<string, number>, keys: readonly string[], labels: Record<string, string>): string {
  return keys.map((key) => `${labels[key] ?? key} ${counts[key]}`).join("、");
}

function printFixtureTable(prepared: PreparedFixture, tally: FixtureTally): void {
  const steps = prepared.reference.steps;
  say("");
  say(`夹具 ${prepared.spec.name}（${prepared.spec.title}）：${steps.length} 步，sha256 ${prepared.sha256}`);
  const kinds = PLAN_KINDS.map(planKindTitle);
  say(`| 步 | 笔记 | ${kinds.join(" | ")} | 只补记录 | 重新写 | 不再处理 | 其他 | 违反 |`);
  say(`|---|---|${kinds.map(() => "---").join("|")}|---|---|---|---|---|`);
  for (const step of tally.steps) {
    const note = steps[step.stepIndex].note_path;
    say(
      `| ${step.stepIndex + 1} | ${note} | ${PLAN_KINDS.map((kind) => step.runs[kind]).join(" | ")} | `
        + `${step.paths.record_only} | ${step.paths.rewrite} | ${step.paths.untouched} | ${step.paths.other} | ${step.violations} |`
    );
  }
  say(
    `| 合计 | | ${PLAN_KINDS.map((kind) => tally.runs[kind]).join(" | ")} | `
      + `${tally.paths.record_only} | ${tally.paths.rewrite} | ${tally.paths.untouched} | ${tally.paths.other} | ${tally.violations} |`
  );
  const singles = SINGLE_FAULTS.reduce((sum, kind) => sum + tally.runs[kind], 0);
  const doubles = tally.runCount - singles;
  say(
    `本夹具：${tally.runCount} 轮，注入 ${tally.faultsFired} 次（单次故障 ${singles} 轮各 1 次，两次故障 ${doubles} 轮各 2 次）；`
      + `恢复路径：${countLine(tally.paths, RECOVERY_PATHS, RECOVERY_PATH_LABELS)}；违反 ${tally.violations} 次`
  );
}

// ---------------------------------------------------------------- 主流程

interface VariantSummary {
  name: string;
  title: string;
  models: string;
  fixture: string;
  runs: number;
  faultsFired: number;
  violations: number;
  runsWithViolations: number;
  violationsByInvariant: Record<string, number>;
  examples: Array<{ fixture: string; step: number; seq: number; note_path: string; fault: string; invariant: string; detail: string }>;
}

async function runPlan(
  prepared: PreparedFixture[],
  plan: PlannedRun[],
  variant: AppVariant,
  label: string
): Promise<RunResult[]> {
  const byName = new Map(prepared.map((fixture) => [fixture.spec.name, fixture]));
  const results: RunResult[] = [];
  for (const [index, run] of plan.entries()) {
    const fixture = byName.get(run.fixture) as PreparedFixture;
    const result = await runOne(fixture, run, variant);
    results.push(result);
    const violations = result.violations.length === 0
      ? "违反 0"
      : `违反 ${result.violations.length}（${INVARIANTS.filter((id) => result.violations.some((v) => v.invariant === id))
          .map((id) => `${id}×${result.violations.filter((v) => v.invariant === id).length}`)
          .join(" ")}）`;
    say(`  ${label}[${index + 1}/${plan.length}] ${result.where}：注入 ${result.faultsFired} 次，恢复走“${RECOVERY_PATH_LABELS[result.path]}”；${violations}`);
  }
  return results;
}

/**
 * 每条不变量举第一个例子（按注入计划的顺序）。I1 的两种错（写了不止一次、没写上）各举一个，
 * 这正是两个变体分别模拟的错。
 */
function examplesOf(results: RunResult[], prepared: PreparedFixture): VariantSummary["examples"] {
  const examples: VariantSummary["examples"] = [];
  const kinds: Array<{ invariant: string; matches: (detail: string) => boolean }> = [];
  for (const invariant of INVARIANTS) {
    if (invariant === "I1") {
      kinds.push({ invariant, matches: (detail) => /出现 ([2-9]|\d{2,}) 次/.test(detail) });
      kinds.push({ invariant, matches: (detail) => !/出现 ([2-9]|\d{2,}) 次/.test(detail) });
    } else {
      kinds.push({ invariant, matches: () => true });
    }
  }
  for (const { invariant, matches } of kinds) {
    for (const result of results) {
      const violation = result.violations.find((candidate) => candidate.invariant === invariant && matches(candidate.detail));
      if (violation) {
        const step = prepared.reference.steps[result.stepIndex];
        examples.push({
          fixture: result.fixture,
          step: result.stepIndex + 1,
          seq: step.seq,
          note_path: step.note_path,
          fault: planKindTitle(result.kind),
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
    say(`  ${result.where}：`);
    for (const attempt of result.attempts) {
      say(
        `    ${attempt.label}${attempt.fault ? `（注入 ${attempt.fault}）` : ""}：这一步的执行结果 `
          + `${attempt.targetOutcomes.join("、") || "（没执行）"}${attempt.error ? `；停下的原因 ${attempt.error}` : ""}`
      );
    }
    for (const violation of result.violations) {
      say(`    ${violation.invariant} ${violation.detail}`);
    }
    for (const note of result.differingNotes) {
      say(`    ${note.note_path} 的全文：`);
      for (const line of note.text.split("\n")) {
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

  say("关系提案写回：故障注入（W12）");
  const version = codeVersion();
  say(`代码版本：${describeCodeVersion(version)}`);
  tempRoot = fs.mkdtempSync(path.join(os.tmpdir(), "ks-writeback-inject-"));
  say(`临时目录：${tempRoot}`);
  say(
    `计划：${options.quick ? "--quick，每份夹具只注入第一步和最后一步" : "每份夹具的每一步"} × 六种单次故障（F1–F6）+ 两种两次故障（F2×2、F3×2）；`
      + `夹具 ${selected.map((spec) => spec.name).join("、")}`
  );
  for (const kind of PLAN_KINDS) {
    say(`  ${planKindTitle(kind)}：${FAULT_LABELS[kind]}`);
  }
  say(`不变量：${INVARIANTS.map((id) => `${id} ${INVARIANT_LABELS[id]}`).join("；")}`);

  let failure: unknown = null;
  let mainResults: RunResult[] = [];
  let tallies: FixtureTally[] = [];
  const prepared: PreparedFixture[] = [];
  const variantSummaries: VariantSummary[] = [];
  let plan: PlannedRun[] = [];
  const coverageProblems: string[] = [];
  try {
    say("");
    say("夹具（正式编译器生成，笔记全部编造；每份先不出故障跑一遍作参照）：");
    for (const spec of selected) {
      const fixture = await prepareFixture(spec);
      prepared.push(fixture);
      say(`  ${spec.name}：sha256 ${fixture.sha256}；${fixture.fixture.items.length} 个条目，${fixture.reference.steps.length} 步：`
        + fixture.reference.steps.map((step) => `seq ${step.seq} ${step.note_path}（${step.ops.length} 个操作）`).join("、"));
    }

    plan = buildInjectionPlan(
      prepared.map((fixture) => ({ name: fixture.spec.name, stepCount: fixture.reference.steps.length })),
      { quick: options.quick }
    );
    say("");
    say(`注入：${plan.length} 轮`);
    mainResults = await runPlan(prepared, plan, "normal", "");
    tallies = tallyRuns(mainResults);
    for (const fixture of prepared) {
      const tally = tallies.find((candidate) => candidate.fixture === fixture.spec.name) as FixtureTally;
      printFixtureTable(fixture, tally);
      // 表是从实际跑完的轮次数出来的；再核对一遍每个计划里的步骤都被八种注入各盖住一次、每次都真的触发了。
      const plannedSteps = new Set(plan.filter((run) => run.fixture === fixture.spec.name).map((run) => run.stepIndex));
      for (const stepIndex of plannedSteps) {
        const step = tally.steps.find((candidate) => candidate.stepIndex === stepIndex);
        const missing = PLAN_KINDS.filter((kind) => step?.runs[kind] !== 1);
        if (missing.length > 0 || step?.faultsFired !== SINGLE_FAULTS.length + 4) {
          coverageProblems.push(`${fixture.spec.name} 第 ${stepIndex + 1} 步：没盖住 ${missing.join("、") || "（次数不对）"}`);
        }
      }
    }

    const variantFixture = prepared[0];
    const variantPlan = plan.filter((run) => run.fixture === variantFixture.spec.name);
    for (const broken of BROKEN_VARIANTS) {
      say("");
      say(`变体“${broken.title}”（只存在于本脚本里）：${broken.models}。在夹具 ${variantFixture.spec.name} 上跑同样的 ${variantPlan.length} 轮注入`);
      const results = await runPlan(prepared, variantPlan, broken.name, `${broken.name} `);
      const [tally] = tallyRuns(results);
      const summary: VariantSummary = {
        name: broken.name,
        title: broken.title,
        models: broken.models,
        fixture: variantFixture.spec.name,
        runs: tally.runCount,
        faultsFired: tally.faultsFired,
        violations: tally.violations,
        runsWithViolations: tally.runsWithViolations,
        violationsByInvariant: tally.violationsByInvariant,
        examples: examplesOf(results, variantFixture)
      };
      variantSummaries.push(summary);
      say(
        `变体“${broken.title}”：${summary.runs} 轮，注入 ${summary.faultsFired} 次，违反 ${summary.violations} 次`
          + `（${INVARIANTS.map((id) => `${id} ${summary.violationsByInvariant[id]}`).join("、")}），有违反的轮数 ${summary.runsWithViolations}`
      );
      for (const example of summary.examples) {
        say(`  例子：夹具 ${example.fixture} 第 ${example.step} 步（seq ${example.seq}，${example.note_path}）${example.fault} → ${example.invariant} ${example.detail}`);
      }
    }
  } catch (error) {
    failure = error;
  }

  await pool.killAll();
  const leftovers = pool.leftovers();
  const seconds = (Date.now() - startedAt) / 1000;
  const totals = tallyRuns(mainResults.map((result) => ({ ...result, fixture: "*" })))[0];
  const totalRuns = mainResults.length;
  const totalFired = totals?.faultsFired ?? 0;
  const totalViolations = totals?.violations ?? 0;
  const sceneChecks = mainResults.reduce((sum, result) => sum + result.sceneChecks, 0);
  const singleRuns = mainResults.filter((result) => (SINGLE_FAULTS as readonly string[]).includes(result.kind)).length;
  const doubleRuns = totalRuns - singleRuns;

  const problems: string[] = [];
  if (failure !== null) {
    problems.push(`脚本出错：${failure instanceof HarnessFailure ? failure.message : describeError(failure)}`);
  }
  if (failure === null) {
    problems.push(...coverageProblems);
    if (totalViolations > 0) {
      problems.push(`正常的写回链路上有 ${totalViolations} 次违反（见上面的明细）`);
    }
    if (totals && (totals.paths.record_only === 0 || totals.paths.rewrite === 0)) {
      problems.push(`两条恢复路径没有都走到：只补记录 ${totals.paths.record_only} 次、重新写 ${totals.paths.rewrite} 次`);
    }
    for (const summary of variantSummaries) {
      if (summary.violations === 0) {
        problems.push(`变体“${summary.title}”没有报出违反：这套检查抓不到它模拟的错`);
      }
    }
  }
  if (leftovers.length > 0 || pool.liveChildren.size > 0) {
    problems.push(`还有没退出的后端进程：${leftovers.join(", ")}`);
  }

  say("");
  if (totalViolations > 0) {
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
  say(
    `起后端 ${pool.startCount} 次、SIGKILL ${pool.crashCount} 次，${pool.startedPids.length} 个后端进程`
      + `${leftovers.length === 0 ? "都已退出" : `里还有 ${leftovers.length} 个活着`}；`
      + `${keepTemp ? "临时目录保留" : "临时目录已删除"}；用时 ${seconds.toFixed(1)} 秒`
  );
  if (totals) {
    say(
      `每次注入之后核对现场（笔记写没写、后端记没记，和故障表一致才算数）：${sceneChecks} 次；`
        + `恢复路径合计：${countLine(totals.paths, RECOVERY_PATHS, RECOVERY_PATH_LABELS)}`
    );
  }
  say(
    `总数：注入 ${totalFired} 次，违反 ${totalViolations} 次`
      + `（${totalRuns} 轮：单次故障 ${singleRuns} 轮、两次故障 ${doubleRuns} 轮；`
      + `${prepared.length} 份夹具共 ${prepared.reduce((sum, fixture) => sum + fixture.reference.steps.length, 0)} 步`
      + `${options.quick ? "，--quick 只注入第一步和最后一步" : ""}）`
  );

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
          steps: fixture.reference.steps.map((step) => ({ seq: step.seq, note_path: step.note_path, ops: step.ops.length })),
          runs: tally?.runCount ?? 0,
          runs_by_kind: tally?.runs ?? null,
          faults_fired: tally?.faultsFired ?? 0,
          recovery_paths: tally?.paths ?? null,
          violations: tally?.violations ?? 0,
          violations_by_invariant: tally?.violationsByInvariant ?? null,
          per_step: (tally?.steps ?? []).map((step) => ({
            step: step.stepIndex + 1,
            seq: fixture.reference.steps[step.stepIndex].seq,
            note_path: fixture.reference.steps[step.stepIndex].note_path,
            runs_by_kind: step.runs,
            faults_fired: step.faultsFired,
            recovery_paths: step.paths,
            violations: step.violations
          }))
        };
      }),
      totals: {
        runs: totalRuns,
        single_fault_runs: singleRuns,
        double_fault_runs: doubleRuns,
        faults_fired: totalFired,
        scene_checks: sceneChecks,
        violations: totalViolations,
        recovery_paths: totals?.paths ?? null
      },
      variants: variantSummaries.map((variant) => ({
        name: variant.name,
        title: variant.title,
        models: variant.models,
        fixture: variant.fixture,
        runs: variant.runs,
        faults_fired: variant.faultsFired,
        violations: variant.violations,
        runs_with_violations: variant.runsWithViolations,
        violations_by_invariant: variant.violationsByInvariant,
        examples: variant.examples
      })),
      violations: mainResults
        .filter((result) => result.violations.length > 0)
        .map((result) => ({ where: result.where, attempts: result.attempts, violations: result.violations })),
      backend_starts: pool.startCount,
      sigkills: pool.crashCount,
      seconds: Number(seconds.toFixed(1)),
      problems
    };
    console.log(JSON.stringify(summary, null, 2));
  }
  process.exitCode = problems.length === 0 ? 0 : 1;
}

await main();
