// 写回故障注入（writebackFaultInjection.ts，W12）和并发编辑注入（writebackConcurrentEdit.ts，E7）共用的部分：
// 四份夹具和参数、每一轮的临时目录、读笔记、提交决定、读提案状态、读现场并把每一步再执行一遍、
// 夹具准备和不出故障的参照运行。这些原先是 writebackFaultInjection.ts 里的私有函数，原样挪过来，行为不变。
// 这里不打印任何东西，打印由调用方决定。

import { createHash } from "node:crypto";
import fs from "node:fs";
import path from "node:path";

import type { App } from "obsidian";

import { KnowledgeStewardApiClient } from "../../src/api/client.ts";
import { runProposalSteps } from "../../src/writeback/proposalRunner.ts";
import type { Decision, ItemDecision, StepOutcome, WritebackStep } from "../../src/writeback/relationContracts.ts";
import { runWritebackStep } from "../../src/writeback/stepExecutor.ts";
import { createDirBackedApp } from "../../src/writeback/testing/dirBackedApp.ts";
import {
  checkInvariants,
  type ExpectedState,
  type ObservedState,
  type OpRef,
  type ProposalState,
  type ReexecutionRecord
} from "../../src/writeback/testing/faultInjection.ts";
import {
  HarnessFailure,
  REQUEST_TIMEOUT_MS,
  describeError,
  runFixture,
  type Backend,
  type BackendDirs,
  type Fixture
} from "./backendHarness.ts";

// ---------------------------------------------------------------- 夹具

export interface FixtureSpec {
  name: string;
  title: string;
  /** 按条目顺序的决定（relation 用来核对夹具没变样）；null = 全部批准。 */
  decisions: Array<{ relation: string; decision: Decision }> | null;
}

export const FIXTURES: FixtureSpec[] = [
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

export function proposalIdOf(spec: FixtureSpec): string {
  return `prop_fi_${spec.name}`;
}

// ---------------------------------------------------------------- 参数

export interface Options {
  quick: boolean;
  fixtures: string[];
  json: boolean;
}

export class UsageError extends Error {}

/** --quick、--fixture <名字>（可以给多次）、--json。 */
export function parseOptions(argv: string[]): Options {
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

export function sha256hex(bytes: Buffer | string): string {
  return createHash("sha256").update(bytes).digest("hex");
}

// ---------------------------------------------------------------- 临时目录、笔记

export interface RunDirs extends BackendDirs {
  dir: string;
}

export function dirsAt(dir: string): RunDirs {
  return {
    dir,
    vault: path.join(dir, "vault"),
    db: path.join(dir, "index.sqlite3"),
    trace: path.join(dir, "traces", "ask_runtime.jsonl")
  };
}

/** 从夹具刚生成时的样子原样复制一份（笔记目录和库）到 root/runs/...parts，每一轮都从同一个起点开始。 */
export function copyPristine(root: string, pristine: RunDirs, ...parts: string[]): RunDirs {
  const target = path.join(root, "runs", ...parts);
  fs.rmSync(target, { recursive: true, force: true });
  fs.cpSync(pristine.dir, target, { recursive: true });
  return dirsAt(target);
}

/** 笔记目录里的全部文件：库内路径（"/" 分隔）→ 字节。 */
export function readNotes(vault: string): Map<string, Buffer> {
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

export function shaMap(notes: Map<string, Buffer>): Record<string, string> {
  const result: Record<string, string> = {};
  for (const [notePath, bytes] of notes) {
    result[notePath] = sha256hex(bytes);
  }
  return result;
}

export function noteFile(vault: string, notePath: string): string {
  return path.join(vault, ...notePath.split("/"));
}

export function newClient(backend: Backend): KnowledgeStewardApiClient {
  return new KnowledgeStewardApiClient(`http://127.0.0.1:${backend.port}`, REQUEST_TIMEOUT_MS);
}

// ---------------------------------------------------------------- 夹具准备和参照运行

export interface Reference {
  /** 下发的顺序，就是 seq 的顺序；一步一篇笔记。 */
  steps: WritebackStep[];
  finalNotes: Map<string, Buffer>;
  expected: ExpectedState;
}

export interface PreparedFixture {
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

export type PreparedFixtureBase = Omit<PreparedFixture, "reference">;

export function fixtureSha256(fixture: Fixture, notes: Map<string, Buffer>): string {
  const hash = createHash("sha256");
  hash.update(JSON.stringify(fixture));
  for (const notePath of [...notes.keys()].sort()) {
    hash.update(`\0${notePath}\0`);
    hash.update(notes.get(notePath) as Buffer);
  }
  return hash.digest("hex");
}

export function decisionsFor(spec: FixtureSpec, fixture: Fixture): ItemDecision[] {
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

export async function submitDecisions(
  client: KnowledgeStewardApiClient,
  prepared: PreparedFixtureBase,
  reviewer: string
): Promise<void> {
  const response = await client.submitRelationDecision(prepared.proposalId, {
    reviewer,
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

export async function loadProposalState(client: KnowledgeStewardApiClient, proposalId: string): Promise<ProposalState | null> {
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

/** 跑完后读一遍现场（笔记、提案、未确认的步骤），再用 app 把 steps 逐个交给执行器执行一遍，记下前后每篇笔记的 sha256。 */
export async function observe(
  dirs: RunDirs,
  client: KnowledgeStewardApiClient,
  proposalId: string,
  steps: WritebackStep[],
  app: App,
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

/** 调夹具脚本生成笔记和待审提案（root/fixtures/<名字>），读回笔记，算出决定和批准、没批准的操作。 */
export function prepareFixtureBase(root: string, spec: FixtureSpec, proposalId: string): PreparedFixtureBase {
  const pristine = dirsAt(path.join(root, "fixtures", spec.name));
  fs.mkdirSync(pristine.dir, { recursive: true });
  const fixture = runFixture(pristine, proposalId, spec.name);
  const pristineNotes = readNotes(pristine.vault);
  const decisions = decisionsFor(spec, fixture);
  const approved = new Set(decisions.filter((decision) => decision.decision === "approve").map((decision) => decision.item_id));
  const opsOf = (keep: boolean): OpRef[] =>
    fixture.items
      .filter((item) => approved.has(item.item_id) === keep)
      .flatMap((item) => item.ops.map((op) => ({ op_id: op.op_id, item_id: item.item_id, note_path: op.note_path })));
  return {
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
}

export interface ReferenceHarness {
  /** 临时目录的根。 */
  root: string;
  /** 起后端（调用方负责核对它用的是这一轮的笔记目录）。 */
  start: (dirs: RunDirs) => Promise<Backend>;
  stop: (backend: Backend) => Promise<void>;
  /** 提交决定时的 reviewer。 */
  reviewer: string;
}

/** 不出故障跑一遍，记下下发的每一步、每篇笔记最后的内容、提案和条目的最终状态。参照运行自己也要满足 I1–I5。 */
export async function referenceRun(prepared: PreparedFixtureBase, harness: ReferenceHarness): Promise<Reference> {
  const dirs = copyPristine(harness.root, prepared.pristine, "reference", prepared.spec.name);
  const backend = await harness.start(dirs);
  try {
    const client = newClient(backend);
    await submitDecisions(client, prepared, harness.reviewer);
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
    const observed = await observe(dirs, client, prepared.proposalId, steps, createDirBackedApp(dirs.vault).app, null);
    const violations = checkInvariants(expected, observed);
    if (proposal.status !== "done" || violations.length > 0) {
      throw new HarnessFailure(
        `${where}：提案 ${proposal.status}，不满足的不变量：${violations.map((v) => `${v.invariant} ${v.detail}`).join("；") || "无"}`
      );
    }
    return { steps, finalNotes, expected };
  } finally {
    await harness.stop(backend);
    fs.rmSync(dirs.dir, { recursive: true, force: true });
  }
}
