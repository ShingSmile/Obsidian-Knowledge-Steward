// 关系提案写回：三个失败场景的现场演示（W5b）。用法：cd plugin && npm run demo:writeback
//
// 真的东西：后端是真实的 uvicorn 进程（临时库、临时笔记目录、空闲端口），“崩溃”是对它发 SIGKILL；
// 接口客户端是正式的 KnowledgeStewardApiClient；执行循环和对账是正式的 proposalRunner；
// 执行器是正式的 stepExecutor；补丁由正式的编译器（eval/writeback/demo_fixture.py 调 W6a）产生。
// 只有 Obsidian 的 App 是假的（src/writeback/testing/dirBackedApp.ts），它读写真实的临时目录。
// 钩子（afterExecute / afterAck）只用来观察和在指定时刻杀进程，不改任何结果。
//
// 每个场景（含场景 2 的两个小场景）用全新的临时目录和库。全部断言通过才退出 0；
// 不论成败，起的后端进程都按 PID 杀掉并确认退出。笔记全部是编造的。

import { execFileSync, spawn, type ChildProcess } from "node:child_process";
import { createHash } from "node:crypto";
import fs from "node:fs";
import net from "node:net";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

import { KnowledgeStewardApiClient } from "../src/api/client.ts";
import type { HealthResponse } from "../src/contracts.ts";
import { fingerprint, markerToken } from "../src/writeback/fingerprint.ts";
import {
  RELATION_API_VERSION,
  reconcileOnStartup,
  runProposalSteps,
  type ReconcileSummary,
  type StepRunRecord
} from "../src/writeback/proposalRunner.ts";
import type {
  ItemStatusView,
  ProposalDecisionResponse,
  RelationProposal,
  WritebackStep
} from "../src/writeback/relationContracts.ts";
import type { StepExecutionResult } from "../src/writeback/stepExecutor.ts";
import { createDirBackedApp } from "../src/writeback/testing/dirBackedApp.ts";

const PLUGIN_DIR = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const REPO_ROOT = path.resolve(PLUGIN_DIR, "..");
const BACKEND_DIR = path.join(REPO_ROOT, "backend");
const PYTHON = path.join(BACKEND_DIR, ".venv", "bin", "python");
const FIXTURE_SCRIPT = path.join(REPO_ROOT, "eval", "writeback", "demo_fixture.py");
const REQUEST_TIMEOUT_MS = 10_000;
const STARTUP_TIMEOUT_MS = 60_000;
const STOP_TIMEOUT_MS = 5_000;
// 模拟“另一份提案写进来的系统标记行”（不是本提案的编号）。
const FOREIGN_MARKER_LINE = "> [!info] 相关：[[收件箱/另一篇]] —— 另一份提案写的 %%ks:op_0123456789ab%%";

const RELATION_LABEL: Record<string, string> = { link: "互链", supersede: "取代", merge: "合并", none: "不动" };
const STATUS_LABEL: Record<string, string> = {
  pending: "待审",
  executing: "执行中",
  done: "完成",
  partial: "部分完成",
  stale: "作废",
  approved: "已批准",
  applied: "已写入",
  failed: "失败",
  skipped: "跳过",
  rejected: "拒绝",
  dispatched: "已下发"
};

// ---------------------------------------------------------------- 输出和断言

class DemoFailure extends Error {}

let assertionCount = 0;

function say(line: string): void {
  console.log(line);
}

function step(line: string): void {
  say(`  ${line}`);
}

function check(condition: boolean, statement: string, detail = ""): void {
  if (!condition) {
    throw new DemoFailure(`断言不成立：${statement}${detail ? `（${detail}）` : ""}`);
  }
  assertionCount += 1;
  say(`  [断言成立] ${statement}`);
}

function label(status: string): string {
  return `${status}（${STATUS_LABEL[status] ?? status}）`;
}

function sha12(bytes: Buffer): string {
  return createHash("sha256").update(bytes).digest("hex").slice(0, 12);
}

function count(text: string, needle: string): number {
  return text.split(needle).length - 1;
}

function describeError(error: unknown): string {
  if (!(error instanceof Error)) {
    return String(error);
  }
  const cause = (error as { cause?: { code?: unknown } }).cause;
  const code = cause && typeof cause.code === "string" ? `，原因 ${cause.code}` : "";
  return `${error.name}: ${error.message}${code}`;
}

async function expectRejection(promise: Promise<unknown>, what: string): Promise<unknown> {
  try {
    await promise;
  } catch (error) {
    return error;
  }
  throw new DemoFailure(`预期${what}会因为后端崩溃而抛错，但它正常结束了`);
}

// ---------------------------------------------------------------- 后端进程

interface Backend {
  pid: number;
  port: number;
  child: ChildProcess;
  output: string[];
  exited: Promise<void>;
  client: KnowledgeStewardApiClient;
  health: HealthResponse;
}

const liveChildren = new Set<ChildProcess>();
const startedPids: number[] = [];
let startCount = 0;
let crashCount = 0;
let lastBackendOutput: string[] = [];

/** 只把需要的环境变量传给子进程：不带任何密钥，KS_* 只给这里设的三个。Python 一律按 UTF-8 读写。 */
function childEnv(extra: Record<string, string> = {}): NodeJS.ProcessEnv {
  const env: NodeJS.ProcessEnv = { PYTHONUTF8: "1" };
  for (const key of ["PATH", "HOME", "LANG", "LC_ALL", "TMPDIR"]) {
    const value = process.env[key];
    if (value !== undefined) {
      env[key] = value;
    }
  }
  return { ...env, ...extra };
}

function freePort(): Promise<number> {
  return new Promise((resolve, reject) => {
    const server = net.createServer();
    server.unref();
    server.on("error", reject);
    server.listen(0, "127.0.0.1", () => {
      const address = server.address();
      const port = typeof address === "object" && address !== null ? address.port : 0;
      server.close(() => resolve(port));
    });
  });
}

function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => globalThis.setTimeout(resolve, ms));
}

async function startBackend(dirs: ScenarioDirs): Promise<Backend> {
  const port = await freePort();
  const child = spawn(
    PYTHON,
    ["-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", String(port)],
    {
      cwd: BACKEND_DIR,
      env: childEnv({
        KS_INDEX_DB_PATH: dirs.db,
        KS_VAULT_DIR: dirs.vault,
        KS_ASK_RUNTIME_TRACE_PATH: dirs.trace
      }),
      stdio: ["ignore", "pipe", "pipe"]
    }
  );
  if (child.pid === undefined) {
    throw new DemoFailure(`后端进程没能启动：${PYTHON}`);
  }
  liveChildren.add(child);
  startedPids.push(child.pid);
  startCount += 1;
  const output: string[] = [];
  lastBackendOutput = output;
  child.stdout?.on("data", (chunk) => output.push(String(chunk)));
  child.stderr?.on("data", (chunk) => output.push(String(chunk)));
  const exited = new Promise<void>((resolve) => {
    child.once("exit", () => {
      liveChildren.delete(child);
      resolve();
    });
  });

  const client = new KnowledgeStewardApiClient(`http://127.0.0.1:${port}`, REQUEST_TIMEOUT_MS);
  const deadline = Date.now() + STARTUP_TIMEOUT_MS;
  for (;;) {
    if (child.exitCode !== null || child.signalCode !== null) {
      throw new DemoFailure("后端没起来就退出了");
    }
    try {
      const health = await client.getHealth();
      return { pid: child.pid, port, child, output, exited, client, health };
    } catch {
      if (Date.now() > deadline) {
        throw new DemoFailure(`后端 ${STARTUP_TIMEOUT_MS}ms 内没有响应 /health`);
      }
      await sleep(100);
    }
  }
}

async function crashBackend(backend: Backend): Promise<void> {
  backend.child.kill("SIGKILL");
  await backend.exited;
  crashCount += 1;
  step(`SIGKILL 后端进程（PID ${backend.pid}）：进程已退出，退出信号 ${backend.child.signalCode}`);
  if (backend.child.signalCode !== "SIGKILL") {
    throw new DemoFailure(`后端不是被 SIGKILL 杀掉的：${backend.child.signalCode}`);
  }
}

async function stopBackend(backend: Backend): Promise<void> {
  backend.child.kill("SIGTERM");
  const stopped = await Promise.race([backend.exited.then(() => true), sleep(STOP_TIMEOUT_MS).then(() => false)]);
  if (!stopped) {
    backend.child.kill("SIGKILL");
    await backend.exited;
  }
  step(`停止后端（PID ${backend.pid}）`);
}

async function killAllBackends(): Promise<void> {
  const waits: Promise<void>[] = [];
  for (const child of liveChildren) {
    waits.push(new Promise((resolve) => child.once("exit", () => resolve())));
    child.kill("SIGKILL");
  }
  await Promise.race([Promise.all(waits), sleep(STOP_TIMEOUT_MS)]);
}

function pidAlive(pid: number): boolean {
  try {
    process.kill(pid, 0);
    return true;
  } catch (error) {
    return (error as NodeJS.ErrnoException).code === "EPERM";
  }
}

// 演示被 Ctrl+C 或异常打断时也不留后台进程：只杀自己起的、还活着的子进程。
process.on("exit", () => {
  for (const child of liveChildren) {
    child.kill("SIGKILL");
  }
});
for (const signal of ["SIGINT", "SIGTERM"] as const) {
  process.on(signal, () => {
    for (const child of liveChildren) {
      child.kill("SIGKILL");
    }
    process.exit(130);
  });
}

// ---------------------------------------------------------------- 场景的临时目录和夹具

interface FixtureOp {
  op_id: string;
  note_path: string;
  kind: string;
  primitive: string;
}

interface FixtureItem {
  item_id: string;
  relation: string;
  new_note_path: string;
  old_note_path: string;
  ops: FixtureOp[];
}

interface Fixture {
  proposal_id: string;
  new_note_path: string;
  notes: Array<{ note_path: string; role: string; base_fingerprint: string }>;
  items: FixtureItem[];
}

interface ScenarioDirs {
  dir: string;
  vault: string;
  db: string;
  trace: string;
}

let tempRoot = "";

function scenarioDirs(name: string): ScenarioDirs {
  const dir = path.join(tempRoot, name);
  fs.mkdirSync(dir, { recursive: true });
  return {
    dir,
    vault: path.join(dir, "vault"),
    db: path.join(dir, "index.sqlite3"),
    trace: path.join(dir, "traces", "ask_runtime.jsonl")
  };
}

function runFixture(dirs: ScenarioDirs, proposalId: string): Fixture {
  const stdout = execFileSync(
    PYTHON,
    [FIXTURE_SCRIPT, "--vault", dirs.vault, "--db", dirs.db, "--proposal-id", proposalId],
    { cwd: REPO_ROOT, env: childEnv(), encoding: "utf8", timeout: 120_000, stdio: ["ignore", "pipe", "pipe"] }
  );
  return JSON.parse(stdout) as Fixture;
}

class Scenario {
  readonly dirs: ScenarioDirs;
  readonly fixture: Fixture;

  constructor(name: string, proposalId: string) {
    this.dirs = scenarioDirs(name);
    step(`临时目录：${this.dirs.dir}`);
    this.fixture = runFixture(this.dirs, proposalId);
    const items = this.fixture.items
      .map((item) => `${this.short(item.item_id)} ${RELATION_LABEL[item.relation]}`)
      .join("、");
    step(
      `夹具：写出 ${this.fixture.notes.length} 篇编造的笔记，用正式编译器编出待审提案 ${proposalId}`
      + `（${this.fixture.items.length} 个条目：${items}），存进临时库`
    );
  }

  get proposalId(): string {
    return this.fixture.proposal_id;
  }

  get newNote(): string {
    return this.fixture.new_note_path;
  }

  item(relation: string): FixtureItem {
    const found = this.fixture.items.find((candidate) => candidate.relation === relation);
    if (!found) {
      throw new DemoFailure(`夹具里没有${RELATION_LABEL[relation]}条目`);
    }
    return found;
  }

  op(item: FixtureItem, notePath: string): FixtureOp {
    const found = item.ops.find((candidate) => candidate.note_path === notePath);
    if (!found) {
      throw new DemoFailure(`条目 ${item.item_id} 在 ${notePath} 上没有操作`);
    }
    return found;
  }

  short(id: string): string {
    return id.startsWith(`${this.fixture.proposal_id}_`) ? id.slice(this.fixture.proposal_id.length + 1) : id;
  }

  full(notePath: string): string {
    return path.join(this.dirs.vault, ...notePath.split("/"));
  }

  bytes(notePath: string): Buffer {
    return fs.readFileSync(this.full(notePath));
  }

  text(notePath: string): string {
    return this.bytes(notePath).toString("utf8");
  }

  /** 模拟用户在 Obsidian 里改笔记：直接改磁盘上的文件。返回改完后的字节。 */
  userEdit(notePath: string, edit: (text: string) => string): Buffer {
    const before = this.text(notePath);
    const after = edit(before);
    if (after === before) {
      throw new DemoFailure(`模拟的用户修改没有改到 ${notePath}`);
    }
    fs.writeFileSync(this.full(notePath), after, "utf8");
    return this.bytes(notePath);
  }

  /** 改正文：把 from 换成 to。 */
  editBody(notePath: string, from: string, to: string): Buffer {
    const before = this.text(notePath);
    const bytes = this.userEdit(notePath, (text) => text.replace(from, to));
    step(
      `用户改了 ${notePath} 的正文：“${from}”改成“${to}”`
      + `（指纹 ${fingerprint(before).slice(4, 16)} → ${fingerprint(bytes.toString("utf8")).slice(4, 16)}）`
    );
    return bytes;
  }

  /** 只加空行：在 beforeLine 前面多加两个空行。 */
  addBlankLines(notePath: string, beforeLine: string): Buffer {
    return this.unchangedFingerprintEdit(
      notePath,
      (text) => text.replace(`\n${beforeLine}`, `\n\n\n${beforeLine}`),
      `用户只给 ${notePath} 加了两个空行`
    );
  }

  /** 只有系统标记行变化：文末多一行别的提案写的标记（不是本提案的编号）。 */
  addForeignMarkerLine(notePath: string): Buffer {
    return this.unchangedFingerprintEdit(
      notePath,
      (text) => `${text}\n${FOREIGN_MARKER_LINE}\n`,
      `${notePath} 文末多了一行别的提案写的系统标记`
    );
  }

  private unchangedFingerprintEdit(notePath: string, edit: (text: string) => string, what: string): Buffer {
    const before = this.text(notePath);
    const bytes = this.userEdit(notePath, edit);
    const after = bytes.toString("utf8");
    step(`${what}（字节变了，指纹 ${fingerprint(before).slice(4, 16)} → ${fingerprint(after).slice(4, 16)}）`);
    if (fingerprint(before) !== fingerprint(after)) {
      throw new DemoFailure(`这次修改只动空行或系统标记行，不该改变指纹：${notePath}`);
    }
    return bytes;
  }

  async start(previous?: Backend): Promise<Backend> {
    const backend = await startBackend(this.dirs);
    const verb = previous ? "重启后端" : "启动后端";
    step(
      `${verb}：PID ${backend.pid}，端口 ${backend.port}；/health 的 api_version ${backend.health.api_version}，`
      + `schema_version ${backend.health.schema_version}`
    );
    if (path.resolve(backend.health.vault_dir ?? "") !== path.resolve(this.dirs.vault)) {
      throw new DemoFailure(`后端的笔记目录不是本场景的临时目录：${backend.health.vault_dir}`);
    }
    return backend;
  }

  /** 用正式客户端列出待审提案并全部批准；返回决定的结果。 */
  async approveAll(backend: Backend): Promise<ProposalDecisionResponse> {
    const listed = await backend.client.listRelationProposals("pending");
    const proposal = listed.proposals.find((candidate) => candidate.proposal_id === this.proposalId);
    if (!proposal) {
      throw new DemoFailure(`待审列表里没有 ${this.proposalId}`);
    }
    step(`列出待审提案：${proposal.proposal_id}，${proposal.items.length} 个条目，新笔记 ${proposal.new_note_path}`);
    const decision = await backend.client.submitRelationDecision(this.proposalId, {
      reviewer: "demo",
      decisions: proposal.items
        .filter((item) => item.status === "pending")
        .map((item) => ({ item_id: item.item_id, decision: "approve" as const }))
    });
    step(`提交决定（全部批准）：提案 ${label(decision.proposal_status)}；${this.itemSummary(decision.items)}`);
    return decision;
  }

  itemSummary(items: ItemStatusView[]): string {
    return items
      .map((item) => `${this.short(item.item_id)} ${item.status}${item.status_detail ? `（${item.status_detail}）` : ""}`)
      .join("，");
  }

  async loadProposal(backend: Backend): Promise<RelationProposal> {
    const listed = await backend.client.listRelationProposals();
    const proposal = listed.proposals.find((candidate) => candidate.proposal_id === this.proposalId);
    if (!proposal) {
      throw new DemoFailure(`提案列表里没有 ${this.proposalId}`);
    }
    return proposal;
  }

  describeStep(stepToShow: WritebackStep, result: StepExecutionResult): string {
    const ops = stepToShow.ops.map((op) => `${this.short(op.item_id)} ${op.kind}`).join("、");
    const error = result.error_code ? `/${result.error_code}` : "";
    return `seq ${stepToShow.seq} ${stepToShow.note_path}（${ops}）→ 执行器 ${result.outcome}${error}`;
  }

  describeRecord(record: StepRunRecord): string {
    return `seq ${record.seq} ${record.note_path} → 执行器 ${record.outcome}${record.error_code ? `/${record.error_code}` : ""}，`
      + `回报后步骤 ${record.step_status}`;
  }

  printReconcile(summary: ReconcileSummary): void {
    for (const record of summary.unconfirmed) {
      step(`对账·未确认的步骤：${this.describeRecord(record)}`);
    }
    for (const run of summary.proposals) {
      for (const record of run.steps) {
        step(`对账·继续 executing 的提案 ${run.proposal_id}：${this.describeRecord(record)}`);
      }
      step(`对账·提案 ${run.proposal_id} 没有下一步了，后端给的状态 ${label(run.proposal_status)}`);
    }
  }

  /** 每个批准并写成的操作，编号在自己的笔记里恰好出现 1 次。 */
  markerCounts(ops: FixtureOp[]): Array<[string, number]> {
    return ops.map((op) => [op.op_id, count(this.text(op.note_path), markerToken(op.op_id))]);
  }
}

// ---------------------------------------------------------------- 场景 1

async function scenario1(): Promise<void> {
  say("");
  say("场景 1：写成功、记录丢失（第一步的文件写完、回报之前，后端崩溃）");
  const scenario = new Scenario("s1", "prop_demo_s1");
  let backend = await scenario.start();
  await scenario.approveAll(backend);

  const merge = scenario.item("merge");
  const mergeNote = merge.old_note_path;
  const mergeOp = scenario.op(merge, mergeNote);
  let firstStep: WritebackStep | null = null;
  let firstWrite: Buffer | null = null;
  const crashed = backend;
  const loop = runProposalSteps(createDirBackedApp(scenario.dirs.vault).app, crashed.client, scenario.proposalId, {
    afterExecute: async (executed, result) => {
      if (firstStep !== null) {
        return;
      }
      firstStep = executed;
      step(`执行循环取到第 1 步并交给执行器：${scenario.describeStep(executed, result)}`);
      firstWrite = scenario.bytes(executed.note_path);
      const text = firstWrite.toString("utf8");
      const markerLine = text.split("\n").find((line) => line.includes(markerToken(mergeOp.op_id))) ?? "";
      step(`文件已经写完，写进去的标记行：${markerLine}`);
      step(`记下“第一次写完”时 ${executed.note_path} 的字节：sha256 ${sha12(firstWrite)}`);
      await crashBackend(crashed);
    }
  });
  const error = await expectRejection(loop, "执行循环");
  step(`回报失败（后端连不上）：${describeError(error)}；执行循环停下并把错误抛出`);
  const first = firstStep as WritebackStep | null;
  const written = firstWrite as Buffer | null;
  if (first === null || written === null) {
    throw new DemoFailure("执行循环没有执行到第一步");
  }
  check(
    first.note_path === mergeNote && first.ops.some((op) => op.op_id === mergeOp.op_id),
    `第 1 步是合并条目 ${scenario.short(merge.item_id)} 在 ${mergeNote} 上的操作 ${mergeOp.op_id}（${mergeOp.kind}）`
  );
  check(
    count(written.toString("utf8"), markerToken(mergeOp.op_id)) === 1,
    `崩溃前文件已经写成：${mergeNote} 里操作编号 ${mergeOp.op_id} 出现 1 次`
  );

  backend = await scenario.start(crashed);
  const unconfirmed = await backend.client.listUnconfirmedRelationSteps();
  step(
    `重启后“未确认”的步骤：${unconfirmed.steps.map((item) => `${item.step_id}（seq ${item.seq} ${item.note_path}）`).join("、") || "无"}`
  );
  check(
    unconfirmed.steps.length === 1 && unconfirmed.steps[0].step_id === first.step_id,
    `重启后这一步（${first.step_id}）在“未确认”列表里`
  );

  step("新建执行器实例（新的 App、新的接口客户端），调 reconcileOnStartup");
  const app = createDirBackedApp(scenario.dirs.vault);
  const summary = await reconcileOnStartup(app.app, backend.client);
  scenario.printReconcile(summary);
  check(
    summary.unconfirmed.length === 1
      && summary.unconfirmed[0].step_id === first.step_id
      && summary.unconfirmed[0].outcome === "already_applied"
      && summary.unconfirmed[0].step_status === "applied",
    "对账时执行器对这一步返回 already_applied，只补记录（后端记成 applied）"
  );
  const afterReconcile = scenario.bytes(mergeNote);
  step(`对账之后 ${mergeNote} 的字节：sha256 ${sha12(afterReconcile)}`);
  check(afterReconcile.equals(written), `${mergeNote} 的字节在“第一次写完”和“对账之后”完全相同`);
  check(
    count(afterReconcile.toString("utf8"), markerToken(mergeOp.op_id)) === 1,
    `${mergeNote} 里操作编号 ${mergeOp.op_id} 恰好出现 1 次`
  );

  const run = summary.proposals.find((candidate) => candidate.proposal_id === scenario.proposalId);
  check(
    run !== undefined && run.steps.length > 0 && run.steps.every((record) => record.outcome === "applied"),
    "剩下的步骤照常做完：每一步执行器都返回 applied"
  );
  const proposal = await scenario.loadProposal(backend);
  step(`提案最终：${label(proposal.status)}；${scenario.itemSummary(proposal.items)}`);
  check(proposal.status === "done" && run?.proposal_status === "done", "提案最终状态是 done（完成）");
  const allOps = scenario.fixture.items.flatMap((item) => item.ops);
  const counts = scenario.markerCounts(allOps);
  check(
    counts.every(([, n]) => n === 1),
    `全部 ${allOps.length} 个操作编号各在自己的笔记里恰好出现 1 次`,
    JSON.stringify(counts)
  );
  const leftover = await backend.client.listUnconfirmedRelationSteps();
  check(leftover.steps.length === 0, "“未确认”列表已经清空");
  await stopBackend(backend);
  say("场景 1：通过");
}

// ---------------------------------------------------------------- 场景 2

async function scenario2(): Promise<void> {
  say("");
  say("场景 2：审批期间用户改了笔记");
  await scenario2a();
  await scenario2b();
  say("场景 2：通过");
}

async function scenario2a(): Promise<void> {
  say(" (a) 提交决定之前改了一篇旧笔记的正文");
  const scenario = new Scenario("s2a", "prop_demo_s2a");
  const backend = await scenario.start();
  const supersede = scenario.item("supersede");
  const link = scenario.item("link");
  const merge = scenario.item("merge");
  const editedNote = supersede.old_note_path;
  const userBytes = scenario.editBody(editedNote, "每周一截图", "每周二截图");
  scenario.addBlankLines(link.old_note_path, "数据来自埋点日志。");
  scenario.addForeignMarkerLine(merge.old_note_path);

  const decision = await scenario.approveAll(backend);
  const statusOf = (itemId: string): ItemStatusView | undefined =>
    decision.items.find((candidate) => candidate.item_id === itemId);
  check(
    statusOf(supersede.item_id)?.status === "stale" && statusOf(supersede.item_id)?.status_detail === "old_note_changed",
    `涉及改过的 ${editedNote} 的条目 ${scenario.short(supersede.item_id)}（${RELATION_LABEL.supersede}）在决定的返回里直接是 stale（old_note_changed）`
  );
  check(
    statusOf(link.item_id)?.status === "approved",
    `只加了空行的 ${link.old_note_path} 不算改过：条目 ${scenario.short(link.item_id)} 照常批准`
  );
  check(
    statusOf(merge.item_id)?.status === "approved",
    `只多了一行系统标记的 ${merge.old_note_path} 不算改过：条目 ${scenario.short(merge.item_id)} 照常批准`
  );

  const executed: Array<{ step: WritebackStep; result: StepExecutionResult }> = [];
  const run = await runProposalSteps(createDirBackedApp(scenario.dirs.vault).app, backend.client, scenario.proposalId, {
    afterExecute: (stepDone, result) => {
      executed.push({ step: stepDone, result });
      step(`执行：${scenario.describeStep(stepDone, result)}`);
    }
  });
  check(
    executed.every((entry) => entry.step.note_path !== editedNote),
    `没有下发 ${editedNote} 的步骤（${executed.length} 步：${executed.map((entry) => entry.step.note_path).join("、")}）`
  );
  check(scenario.bytes(editedNote).equals(userBytes), `${editedNote} 的字节和用户改完时完全相同（没有被写）`);
  for (const [item, what] of [[link, "只加了空行"], [merge, "只多了一行系统标记"]] as const) {
    const written = executed.find((entry) => entry.step.note_path === item.old_note_path);
    const op = scenario.op(item, item.old_note_path);
    check(
      written?.result.outcome === "applied" && count(scenario.text(item.old_note_path), markerToken(op.op_id)) === 1,
      `${what}的 ${item.old_note_path} 照常写入：执行器 applied，操作编号 ${op.op_id} 出现 1 次`
    );
  }
  check(
    executed.every((entry) => entry.result.outcome === "applied"),
    "别的条目照常执行：下发的每一步执行器都返回 applied"
  );
  const proposal = await scenario.loadProposal(backend);
  step(`提案最终：${label(proposal.status)}；${scenario.itemSummary(proposal.items)}`);
  const others = proposal.items.filter((item) => item.item_id !== supersede.item_id);
  check(
    others.every((item) => item.status === "applied"),
    `别的条目 ${others.map((item) => scenario.short(item.item_id)).join("、")} 都是 applied`
  );
  check(
    proposal.status === "partial" && run.proposal_status === "partial",
    "提案最终是 partial（部分完成）：批准的条目有写成的、也有作废的（W5a 终态规则）"
  );
  await stopBackend(backend);
}

async function scenario2b(): Promise<void> {
  say(" (b) 提交决定之后、执行之前改了一篇旧笔记的正文");
  const scenario = new Scenario("s2b", "prop_demo_s2b");
  const backend = await scenario.start();
  const link = scenario.item("link");
  const supersede = scenario.item("supersede");
  const merge = scenario.item("merge");
  const decision = await scenario.approveAll(backend);
  check(
    decision.proposal_status === "executing" && decision.items.every((item) => item.status === "approved"),
    "决定时笔记都没变：全部条目 approved，提案 executing"
  );

  const editedNote = link.old_note_path;
  const userBytes = scenario.editBody(editedNote, "每周一更新。", "每周三更新。");
  scenario.addBlankLines(supersede.old_note_path, "整理下周的发布计划。");
  scenario.addForeignMarkerLine(merge.old_note_path);

  const executed: Array<{ step: WritebackStep; result: StepExecutionResult }> = [];
  const run = await runProposalSteps(createDirBackedApp(scenario.dirs.vault).app, backend.client, scenario.proposalId, {
    afterExecute: (stepDone, result) => {
      executed.push({ step: stepDone, result });
      step(`执行：${scenario.describeStep(stepDone, result)}`);
    }
  });
  const staleStep = executed.find((entry) => entry.step.note_path === editedNote);
  check(
    staleStep?.result.outcome === "stale"
      && staleStep.result.observed_fingerprint === fingerprint(userBytes.toString("utf8"))
      && staleStep.result.observed_fingerprint !== staleStep.step.base_fingerprint,
    `执行器对 ${editedNote} 这一步返回 stale（看到的指纹是用户改后的，不等于基础指纹）`
  );
  check(scenario.bytes(editedNote).equals(userBytes), `${editedNote} 的字节和用户改完时完全相同`);

  const skippedOp = scenario.op(link, scenario.newNote);
  const mergedMarkerOp = scenario.op(merge, scenario.newNote);
  const newStep = executed.find((entry) => entry.step.note_path === scenario.newNote);
  check(
    newStep !== undefined
      && !newStep.step.ops.some((op) => op.op_id === skippedOp.op_id)
      && newStep.step.ops.some((op) => op.op_id === mergedMarkerOp.op_id)
      && !scenario.text(scenario.newNote).includes(markerToken(skippedOp.op_id)),
    `条目 ${scenario.short(link.item_id)} 在新笔记上的操作 ${skippedOp.op_id} 被跳过：下发的新笔记那一步里没有它，新笔记里也没有这个编号`
  );
  check(
    newStep?.result.outcome === "applied" && count(scenario.text(scenario.newNote), markerToken(mergedMarkerOp.op_id)) === 1,
    `新笔记那一步照常写入别的条目的操作（${mergedMarkerOp.op_id}）`
  );
  for (const [item, what] of [[supersede, "只加了空行"], [merge, "只多了一行系统标记"]] as const) {
    const written = executed.find((entry) => entry.step.note_path === item.old_note_path);
    const op = scenario.op(item, item.old_note_path);
    check(
      written?.result.outcome === "applied"
        && written.result.observed_fingerprint === written.step.base_fingerprint
        && count(scenario.text(item.old_note_path), markerToken(op.op_id)) === 1,
      `${what}的 ${item.old_note_path} 在执行器的核对里不算改过：看到的指纹等于基础指纹，applied，操作编号 ${op.op_id} 出现 1 次`
    );
  }
  const proposal = await scenario.loadProposal(backend);
  step(`提案最终：${label(proposal.status)}；${scenario.itemSummary(proposal.items)}`);
  const linkItem = proposal.items.find((item) => item.item_id === link.item_id);
  check(
    linkItem?.status === "stale" && linkItem.status_detail === "step_stale",
    `条目 ${scenario.short(link.item_id)} 是 stale（step_stale）`
  );
  check(
    proposal.status === "partial" && run.proposal_status === "partial",
    "提案最终是 partial（部分完成）：批准的条目有写成的、也有作废的（W5a 终态规则）"
  );
  await stopBackend(backend);
}

// ---------------------------------------------------------------- 场景 3

async function scenario3(): Promise<void> {
  say("");
  say("场景 3：两篇笔记改到一半崩溃（第一步写完并回报成功后，后端崩溃）");
  const scenario = new Scenario("s3", "prop_demo_s3");
  let backend = await scenario.start();
  await scenario.approveAll(backend);

  const merge = scenario.item("merge");
  const firstNote = merge.old_note_path;
  const firstOp = scenario.op(merge, firstNote);
  const secondOp = scenario.op(merge, scenario.newNote);
  step(
    `合并条目 ${scenario.short(merge.item_id)} 要改两篇笔记：${firstNote}（${firstOp.op_id}，${firstOp.kind}）`
    + `和 ${scenario.newNote}（${secondOp.op_id}，${secondOp.kind}）`
  );

  let firstStep: WritebackStep | null = null;
  let beforeCrash: Buffer | null = null;
  const crashed = backend;
  const loop = runProposalSteps(createDirBackedApp(scenario.dirs.vault).app, crashed.client, scenario.proposalId, {
    afterAck: async (acked, result, ack) => {
      if (firstStep !== null) {
        return;
      }
      firstStep = acked;
      step(`第 1 步：${scenario.describeStep(acked, result)}，回报成功，后端记成 ${ack.step_status}`);
      beforeCrash = scenario.bytes(acked.note_path);
      step(`记下崩溃前 ${acked.note_path} 的字节：sha256 ${sha12(beforeCrash)}`);
      await crashBackend(crashed);
    }
  });
  const error = await expectRejection(loop, "执行循环");
  step(`取下一步失败（后端连不上）：${describeError(error)}；执行循环停下，丢掉这个执行器（App 和接口客户端）`);
  const first = firstStep as WritebackStep | null;
  const saved = beforeCrash as Buffer | null;
  if (first === null || saved === null) {
    throw new DemoFailure("执行循环没有做完第一步");
  }
  check(
    first.seq === 0 && first.note_path === firstNote && first.ops.some((op) => op.op_id === firstOp.op_id),
    `崩溃前做完的是第 1 步（seq 0，${firstNote}）`
  );
  check(
    !scenario.text(scenario.newNote).includes(markerToken(secondOp.op_id)),
    `崩溃时 ${scenario.newNote} 还没写：这个条目只做了一半`
  );

  backend = await scenario.start(crashed);
  const unconfirmed = await backend.client.listUnconfirmedRelationSteps();
  const executing = await backend.client.listRelationProposals("executing");
  step(
    `重启后：未确认的步骤 ${unconfirmed.steps.length} 个；executing 的提案 `
    + `${executing.proposals.map((proposal) => proposal.proposal_id).join("、") || "无"}`
  );
  check(
    unconfirmed.steps.length === 0 && executing.proposals.some((proposal) => proposal.proposal_id === scenario.proposalId),
    "第 1 步已经回报，没有未确认的步骤；提案还是 executing"
  );

  step("新建执行器实例（新的 App、新的接口客户端），调 reconcileOnStartup");
  const app = createDirBackedApp(scenario.dirs.vault);
  const summary = await reconcileOnStartup(app.app, backend.client);
  scenario.printReconcile(summary);
  const run = summary.proposals.find((candidate) => candidate.proposal_id === scenario.proposalId);
  check(
    run !== undefined && run.steps.length > 0 && run.steps[0].seq === 1 && run.steps.every((record) => record.outcome === "applied"),
    "对账从第 2 步（seq 1）继续，之后每一步执行器都返回 applied"
  );
  check(app.processCalls(firstNote) === 0, `对账没有再处理 ${firstNote}（这篇笔记上 Vault.process 调用 0 次）`);
  const counts = [firstOp, secondOp].map((op) => [op.note_path, count(scenario.text(op.note_path), markerToken(op.op_id))]);
  step(`操作编号出现次数：${counts.map(([note, n]) => `${note} ${n} 次`).join("，")}`);
  check(counts.every(([, n]) => n === 1), "两篇笔记里各自的操作编号都恰好出现 1 次");
  const afterCrash = scenario.bytes(firstNote);
  step(`对账之后 ${firstNote} 的字节：sha256 ${sha12(afterCrash)}`);
  check(afterCrash.equals(saved), `第一篇（${firstNote}）的字节在崩溃前后相同`);
  const proposal = await scenario.loadProposal(backend);
  step(`提案最终：${label(proposal.status)}；${scenario.itemSummary(proposal.items)}`);
  check(proposal.status === "done" && run?.proposal_status === "done", "提案最终是 done（完成）");
  await stopBackend(backend);
  say("场景 3：通过");
}

// ---------------------------------------------------------------- 开头和收尾

function codeVersion(): string {
  const sha = execFileSync("git", ["rev-parse", "--short", "HEAD"], { cwd: REPO_ROOT, encoding: "utf8" }).trim();
  const dirty = execFileSync("git", ["status", "--porcelain"], { cwd: REPO_ROOT, encoding: "utf8" }).trim() !== "";
  return `${sha}（工作区${dirty ? "有未提交的改动" : "干净"}）`;
}

async function preflight(): Promise<void> {
  const dirs = scenarioDirs("preflight");
  fs.mkdirSync(dirs.vault, { recursive: true });
  const backend = await startBackend(dirs);
  const { api_version: apiVersion, schema_version: schemaVersion } = backend.health;
  say(`后端 /health：api_version ${apiVersion}，schema_version ${schemaVersion}（空库预检，PID ${backend.pid}）`);
  await stopBackend(backend);
  if (apiVersion !== RELATION_API_VERSION) {
    throw new DemoFailure(`插件要求 api_version ${RELATION_API_VERSION}，后端是 ${apiVersion}`);
  }
}

async function main(): Promise<void> {
  const startedAt = Date.now();
  say("关系提案写回：三个失败场景的现场演示（W5b）");
  say(`代码版本：${codeVersion()}`);
  tempRoot = fs.mkdtempSync(path.join(os.tmpdir(), "ks-writeback-demo-"));
  say(`临时目录：${tempRoot}`);

  let failure: unknown = null;
  try {
    await preflight();
    await scenario1();
    await scenario2();
    await scenario3();
  } catch (error) {
    failure = error;
  }

  await killAllBackends();
  const leftovers = startedPids.filter(pidAlive);
  say("");
  if (failure !== null) {
    say(`演示失败：${failure instanceof DemoFailure ? failure.message : describeError(failure)}`);
    if (!(failure instanceof DemoFailure) && failure instanceof Error && failure.stack) {
      say(failure.stack);
    }
    const tail = lastBackendOutput.join("").trim().split("\n").slice(-15);
    if (tail.length > 0 && tail[0] !== "") {
      say("最近一个后端进程的输出（末尾）：");
      for (const line of tail) {
        say(`  | ${line}`);
      }
    }
    say(`临时目录保留在 ${tempRoot}，方便排查`);
    say(leftovers.length === 0 ? "起的后端进程都已退出" : `还活着的后端进程：${leftovers.join(", ")}`);
    process.exitCode = 1;
    return;
  }
  if (leftovers.length > 0 || liveChildren.size > 0) {
    say(`演示失败：还有没退出的后端进程 ${leftovers.join(", ")}`);
    process.exitCode = 1;
    return;
  }
  fs.rmSync(tempRoot, { recursive: true, force: true });
  const seconds = ((Date.now() - startedAt) / 1000).toFixed(1);
  say(
    `汇总：3 个场景全部通过（场景 2 含 a、b 两个小场景），断言 ${assertionCount} 条全部成立；`
    + `起后端 ${startCount} 次、SIGKILL ${crashCount} 次，${startedPids.length} 个后端进程都已退出，临时目录已删除；用时 ${seconds} 秒`
  );
}

await main();
