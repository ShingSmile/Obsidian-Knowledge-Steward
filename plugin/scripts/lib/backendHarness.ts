// 写回演示（writebackFailureDemo.ts）和故障注入（writebackFaultInjection.ts）共用的部分：
// 起真实的后端进程（临时库、临时笔记目录、空闲端口）、SIGKILL 它、收尾时杀干净；调夹具脚本；代码版本。
// 这里不打印任何东西，打印由调用方决定（演示的输出是已经记下来的证据，不能变）。

import { execFileSync, spawn, type ChildProcess } from "node:child_process";
import net from "node:net";
import path from "node:path";
import { fileURLToPath } from "node:url";

import { KnowledgeStewardApiClient } from "../../src/api/client.ts";
import type { HealthResponse } from "../../src/contracts.ts";

export const PLUGIN_DIR = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..", "..");
export const REPO_ROOT = path.resolve(PLUGIN_DIR, "..");
export const BACKEND_DIR = path.join(REPO_ROOT, "backend");
export const PYTHON = path.join(BACKEND_DIR, ".venv", "bin", "python");
export const FIXTURE_SCRIPT = path.join(REPO_ROOT, "eval", "writeback", "demo_fixture.py");
export const REQUEST_TIMEOUT_MS = 10_000;
const STARTUP_TIMEOUT_MS = 60_000;
const STOP_TIMEOUT_MS = 5_000;

/** 脚本自己判定的失败（不是程序异常）：调用方只打印 message。 */
export class HarnessFailure extends Error {}

export function describeError(error: unknown): string {
  if (!(error instanceof Error)) {
    return String(error);
  }
  const cause = (error as { cause?: { code?: unknown } }).cause;
  const code = cause && typeof cause.code === "string" ? `，原因 ${cause.code}` : "";
  return `${error.name}: ${error.message}${code}`;
}

export function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => globalThis.setTimeout(resolve, ms));
}

/** 只把需要的环境变量传给子进程：不带任何密钥，KS_* 只给调用方设的那几个。Python 一律按 UTF-8 读写。 */
export function childEnv(extra: Record<string, string> = {}): NodeJS.ProcessEnv {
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

export function pidAlive(pid: number): boolean {
  try {
    process.kill(pid, 0);
    return true;
  } catch (error) {
    return (error as NodeJS.ErrnoException).code === "EPERM";
  }
}

// ---------------------------------------------------------------- 后端进程

/** 一个场景的临时库和笔记目录。 */
export interface BackendDirs {
  vault: string;
  db: string;
  trace: string;
}

export interface Backend {
  pid: number;
  port: number;
  child: ChildProcess;
  output: string[];
  exited: Promise<void>;
  client: KnowledgeStewardApiClient;
  health: HealthResponse;
}

/** 起过的后端进程的账本：计数、还活着的进程、最近一个进程的输出。 */
export class BackendPool {
  readonly liveChildren = new Set<ChildProcess>();
  readonly startedPids: number[] = [];
  startCount = 0;
  crashCount = 0;
  lastOutput: string[] = [];

  async start(dirs: BackendDirs): Promise<Backend> {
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
      throw new HarnessFailure(`后端进程没能启动：${PYTHON}`);
    }
    this.liveChildren.add(child);
    this.startedPids.push(child.pid);
    this.startCount += 1;
    const output: string[] = [];
    this.lastOutput = output;
    child.stdout?.on("data", (chunk) => output.push(String(chunk)));
    child.stderr?.on("data", (chunk) => output.push(String(chunk)));
    const exited = new Promise<void>((resolve) => {
      child.once("exit", () => {
        this.liveChildren.delete(child);
        resolve();
      });
    });

    const client = new KnowledgeStewardApiClient(`http://127.0.0.1:${port}`, REQUEST_TIMEOUT_MS);
    const deadline = Date.now() + STARTUP_TIMEOUT_MS;
    for (;;) {
      if (child.exitCode !== null || child.signalCode !== null) {
        throw new HarnessFailure("后端没起来就退出了");
      }
      try {
        const health = await client.getHealth();
        return { pid: child.pid, port, child, output, exited, client, health };
      } catch {
        if (Date.now() > deadline) {
          throw new HarnessFailure(`后端 ${STARTUP_TIMEOUT_MS}ms 内没有响应 /health`);
        }
        await sleep(100);
      }
    }
  }

  /** 对后端发 SIGKILL 并等它退出（只计数，不核对退出信号，调用方自己核对）。 */
  async crash(backend: Backend): Promise<void> {
    backend.child.kill("SIGKILL");
    await backend.exited;
    this.crashCount += 1;
  }

  /** 正常收尾：SIGTERM，5 秒内没退出再 SIGKILL。 */
  async stop(backend: Backend): Promise<void> {
    backend.child.kill("SIGTERM");
    const stopped = await Promise.race([backend.exited.then(() => true), sleep(STOP_TIMEOUT_MS).then(() => false)]);
    if (!stopped) {
      backend.child.kill("SIGKILL");
      await backend.exited;
    }
  }

  async killAll(): Promise<void> {
    const waits: Promise<void>[] = [];
    for (const child of this.liveChildren) {
      waits.push(new Promise((resolve) => child.once("exit", () => resolve())));
      child.kill("SIGKILL");
    }
    await Promise.race([Promise.all(waits), sleep(STOP_TIMEOUT_MS)]);
  }

  /** 起过的进程里还活着的 PID。 */
  leftovers(): number[] {
    return this.startedPids.filter(pidAlive);
  }

  /** 脚本被 Ctrl+C 或异常打断时也不留后台进程：只杀自己起的、还活着的子进程。 */
  installExitCleanup(): void {
    process.on("exit", () => {
      for (const child of this.liveChildren) {
        child.kill("SIGKILL");
      }
    });
    for (const signal of ["SIGINT", "SIGTERM"] as const) {
      process.on(signal, () => {
        for (const child of this.liveChildren) {
          child.kill("SIGKILL");
        }
        process.exit(130);
      });
    }
  }
}

// ---------------------------------------------------------------- 夹具

export interface FixtureOp {
  op_id: string;
  note_path: string;
  kind: string;
  primitive: string;
}

export interface FixtureItem {
  item_id: string;
  relation: string;
  new_note_path: string;
  old_note_path: string;
  ops: FixtureOp[];
}

export interface Fixture {
  proposal_id: string;
  new_note_path: string;
  notes: Array<{ note_path: string; role: string; base_fingerprint: string }>;
  items: FixtureItem[];
}

/** 调 eval/writeback/demo_fixture.py：在 dirs.vault 写出编造的笔记、在 dirs.db 存一份待审提案。不给 variant 时和 W5b 时的调用完全一样。 */
export function runFixture(dirs: BackendDirs, proposalId: string, variant?: string): Fixture {
  const args = [FIXTURE_SCRIPT, "--vault", dirs.vault, "--db", dirs.db, "--proposal-id", proposalId];
  if (variant !== undefined) {
    args.push("--variant", variant);
  }
  const stdout = execFileSync(PYTHON, args, {
    cwd: REPO_ROOT,
    env: childEnv(),
    encoding: "utf8",
    timeout: 120_000,
    stdio: ["ignore", "pipe", "pipe"]
  });
  return JSON.parse(stdout) as Fixture;
}

// ---------------------------------------------------------------- 代码版本

export interface CodeVersion {
  sha: string;
  dirty: boolean;
}

export function codeVersion(): CodeVersion {
  const sha = execFileSync("git", ["rev-parse", "--short", "HEAD"], { cwd: REPO_ROOT, encoding: "utf8" }).trim();
  const dirty = execFileSync("git", ["status", "--porcelain"], { cwd: REPO_ROOT, encoding: "utf8" }).trim() !== "";
  return { sha, dirty };
}

export function describeCodeVersion(version: CodeVersion): string {
  return `${version.sha}（工作区${version.dirty ? "有未提交的改动" : "干净"}）`;
}
