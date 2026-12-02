import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";

import type { BackendRuntimeSnapshot, BackendRuntimeStatus } from "../backend/runtime.ts";
import type { HealthResponse } from "../contracts.ts";
import { fingerprint, markerToken } from "./fingerprint.ts";
import {
  ProposalRunAbortedError,
  createReconcileTrigger,
  reconcileOnStartup,
  runProposalSteps,
  type RelationWritebackApi
} from "./proposalRunner.ts";
import type {
  NextStepResponse,
  RelationProposal,
  RelationProposalListResponse,
  RelationProposalStatus,
  StepAckRequest,
  StepAckResponse,
  StepStatus,
  UnconfirmedStepsResponse,
  WritebackOp,
  WritebackStep
} from "./relationContracts.ts";
import { createDirBackedApp } from "./testing/dirBackedApp.ts";

// 假接口 + 读写临时目录的假 App；笔记全是编造的。

const PROPOSAL_ID = "prop_runner";
const OLD_PATH = "项目/旧笔记.md";
const NEW_PATH = "收件箱/新笔记.md";
const OLD_TEXT = "# 旧笔记\n\n## 小节\n旧的正文。\n";
const NEW_TEXT = "# 新笔记\n\n## 结论\n新的正文。\n";
const OP_OLD = "op_a00000000001";
const OP_NEW = "op_b00000000002";

function linkOp(opId: string, notePath: string, line: number, lineText: string): WritebackOp {
  return {
    op_id: opId,
    item_id: `${PROPOSAL_ID}_i000`,
    note_path: notePath,
    kind: "link",
    primitive: "insert_after",
    line,
    line_text: lineText,
    end_line: null,
    end_text: null,
    text: `> [!info] 相关：[[别处#小节]] —— 测试用 ${markerToken(opId)}`,
    status: "planned"
  };
}

function makeStep(stepId: string, seq: number, notePath: string, baseText: string, ops: WritebackOp[]): WritebackStep {
  return {
    step_id: stepId,
    proposal_id: PROPOSAL_ID,
    seq,
    note_path: notePath,
    base_fingerprint: fingerprint(baseText),
    ops
  };
}

const STEP_OLD = makeStep("step_old", 0, OLD_PATH, OLD_TEXT, [linkOp(OP_OLD, OLD_PATH, 3, "旧的正文。")]);
const STEP_NEW = makeStep("step_new", 1, NEW_PATH, NEW_TEXT, [linkOp(OP_NEW, NEW_PATH, 3, "新的正文。")]);

// ---------------------------------------------------------------- 假接口

const ACK_STATUS: Record<StepAckRequest["outcome"], StepStatus> = {
  applied: "applied",
  already_applied: "applied",
  stale: "stale",
  failed: "failed"
};

interface FakeStep {
  step: WritebackStep;
  status: StepStatus;
}

/** 只模拟循环看得见的那部分：按顺序下发、已下发的再取还是它、回报后定终态。不做跳过。 */
class FakeRelationApi implements RelationWritebackApi {
  readonly calls: string[] = [];
  readonly acks: Array<{ stepId: string; result: StepAckRequest }> = [];
  status: RelationProposalStatus;
  /** 大于 0 时回报直接抛“连不上”，不记录（模拟回报前后端崩了）。 */
  failAcks = 0;
  private readonly steps: FakeStep[];
  private readonly extraProposals: Array<{ proposal_id: string; status: RelationProposalStatus }>;

  constructor(
    steps: WritebackStep[],
    status: RelationProposalStatus = "executing",
    extraProposals: Array<{ proposal_id: string; status: RelationProposalStatus }> = []
  ) {
    this.steps = steps.map((step) => ({ step, status: "planned" as StepStatus }));
    this.status = status;
    this.extraProposals = extraProposals;
  }

  stepStatus(stepId: string): StepStatus | undefined {
    return this.steps.find((entry) => entry.step.step_id === stepId)?.status;
  }

  /** 让某一步看起来已经被下发过（崩溃前的状态）。 */
  markDispatched(stepId: string): void {
    const entry = this.steps.find((candidate) => candidate.step.step_id === stepId);
    assert.ok(entry);
    entry.status = "dispatched";
  }

  /** 让某一步看起来已经回报过。 */
  markAcked(stepId: string, status: StepStatus): void {
    const entry = this.steps.find((candidate) => candidate.step.step_id === stepId);
    assert.ok(entry);
    entry.status = status;
  }

  async nextRelationStep(proposalId: string): Promise<NextStepResponse> {
    this.calls.push(`next:${proposalId}`);
    assert.equal(proposalId, PROPOSAL_ID);
    if (this.status !== "executing") {
      return { proposal_id: proposalId, proposal_status: this.status, step: null };
    }
    const entry = this.steps.find((candidate) => candidate.status === "dispatched")
      ?? this.steps.find((candidate) => candidate.status === "planned");
    if (!entry) {
      this.finish();
      return { proposal_id: proposalId, proposal_status: this.status, step: null };
    }
    entry.status = "dispatched";
    return { proposal_id: proposalId, proposal_status: "executing", step: entry.step };
  }

  async ackRelationStep(stepId: string, result: StepAckRequest): Promise<StepAckResponse> {
    this.calls.push(`ack:${stepId}`);
    if (this.failAcks > 0) {
      this.failAcks -= 1;
      throw new TypeError("fetch failed");
    }
    const entry = this.steps.find((candidate) => candidate.step.step_id === stepId);
    assert.ok(entry, `unknown step ${stepId}`);
    assert.equal(entry.status, "dispatched", `step ${stepId} acked while ${entry.status}`);
    entry.status = ACK_STATUS[result.outcome];
    this.acks.push({ stepId, result });
    if (!this.steps.some((candidate) => candidate.status === "planned" || candidate.status === "dispatched")) {
      this.finish();
    }
    return { step_id: stepId, step_status: entry.status, proposal_status: this.status, items: [] };
  }

  async listUnconfirmedRelationSteps(): Promise<UnconfirmedStepsResponse> {
    this.calls.push("unconfirmed");
    return { steps: this.steps.filter((entry) => entry.status === "dispatched").map((entry) => entry.step) };
  }

  async listRelationProposals(status?: RelationProposalStatus): Promise<RelationProposalListResponse> {
    this.calls.push(`list:${status ?? "all"}`);
    const all = [{ proposal_id: PROPOSAL_ID, status: this.status }, ...this.extraProposals];
    return {
      proposals: all
        .filter((proposal) => status === undefined || proposal.status === status)
        .map((proposal) => ({ ...proposal, new_note_path: NEW_PATH, summary: "", notes: [], items: [], created_at: "" }) as RelationProposal)
    };
  }

  private finish(): void {
    const statuses = this.steps.map((entry) => entry.status);
    if (statuses.every((status) => status === "applied")) {
      this.status = "done";
    } else if (statuses.includes("applied")) {
      this.status = "partial";
    } else {
      this.status = "stale";
    }
  }
}

// ---------------------------------------------------------------- 临时目录

function makeVault(files: Record<string, string>): string {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "ks-runner-test-"));
  for (const [vaultPath, text] of Object.entries(files)) {
    const full = path.join(root, ...vaultPath.split("/"));
    fs.mkdirSync(path.dirname(full), { recursive: true });
    fs.writeFileSync(full, text, "utf8");
  }
  return root;
}

function readNote(root: string, vaultPath: string): string {
  return fs.readFileSync(path.join(root, ...vaultPath.split("/")), "utf8");
}

function countOccurrences(text: string, needle: string): number {
  return text.split(needle).length - 1;
}

async function withVault(files: Record<string, string>, body: (root: string) => Promise<void>): Promise<void> {
  const root = makeVault(files);
  try {
    await body(root);
  } finally {
    fs.rmSync(root, { recursive: true, force: true });
  }
}

// ---------------------------------------------------------------- runProposalSteps

test("runProposalSteps executes every step, acks the executor results and returns the final status", async () => {
  await withVault({ [OLD_PATH]: OLD_TEXT, [NEW_PATH]: NEW_TEXT }, async (root) => {
    const api = new FakeRelationApi([STEP_OLD, STEP_NEW]);
    const vault = createDirBackedApp(root);
    const events: string[] = [];
    const summary = await runProposalSteps(vault.app, api, PROPOSAL_ID, {
      afterExecute: (step, result) => {
        events.push(`execute:${step.step_id}:${result.outcome}:acks=${api.acks.length}`);
      },
      afterAck: (step, _result, ack) => {
        events.push(`ack:${step.step_id}:${ack.step_status}`);
      }
    });

    assert.equal(summary.proposal_status, "done");
    assert.deepEqual(
      summary.steps.map((record) => [record.step_id, record.seq, record.note_path, record.outcome, record.step_status]),
      [
        ["step_old", 0, OLD_PATH, "applied", "applied"],
        ["step_new", 1, NEW_PATH, "applied", "applied"]
      ]
    );
    assert.deepEqual(summary.steps[0].op_ids, [OP_OLD]);
    assert.deepEqual(api.calls, [`next:${PROPOSAL_ID}`, "ack:step_old", `next:${PROPOSAL_ID}`, "ack:step_new", `next:${PROPOSAL_ID}`]);
    // 钩子：执行器返回在回报之前，回报成功在取下一步之前。
    assert.deepEqual(events, [
      "execute:step_old:applied:acks=0",
      "ack:step_old:applied",
      "execute:step_new:applied:acks=1",
      "ack:step_new:applied"
    ]);
    // 回报的就是执行器的结果：只加标记的步骤，写前写后指纹都等于基础指纹。
    assert.deepEqual(api.acks[0].result, {
      outcome: "applied",
      observed_fingerprint: fingerprint(OLD_TEXT),
      after_fingerprint: fingerprint(OLD_TEXT)
    });
    assert.equal(countOccurrences(readNote(root, OLD_PATH), markerToken(OP_OLD)), 1);
    assert.equal(countOccurrences(readNote(root, NEW_PATH), markerToken(OP_NEW)), 1);
    assert.equal(vault.processCalls(OLD_PATH), 1);
  });
});

test("runProposalSteps stops and rethrows when the ack fails, leaving the step dispatched", async () => {
  await withVault({ [OLD_PATH]: OLD_TEXT, [NEW_PATH]: NEW_TEXT }, async (root) => {
    const api = new FakeRelationApi([STEP_OLD, STEP_NEW]);
    api.failAcks = 1;
    const vault = createDirBackedApp(root);

    await assert.rejects(runProposalSteps(vault.app, api, PROPOSAL_ID), (error: unknown) => {
      assert.ok(error instanceof TypeError);
      assert.equal(error.message, "fetch failed");
      return true;
    });
    // 文件已经写了，记录没有：步骤停在“已下发”，循环没有再取下一步。
    assert.equal(countOccurrences(readNote(root, OLD_PATH), markerToken(OP_OLD)), 1);
    assert.equal(api.stepStatus("step_old"), "dispatched");
    assert.deepEqual(api.calls, [`next:${PROPOSAL_ID}`, "ack:step_old"]);
    assert.deepEqual(api.acks, []);
    assert.equal(readNote(root, NEW_PATH), NEW_TEXT);
    assert.deepEqual((await api.listUnconfirmedRelationSteps()).steps.map((step) => step.step_id), ["step_old"]);
  });
});

test("runProposalSteps reports stale and failed results exactly as the executor returns them", async () => {
  const edited = OLD_TEXT.replace("旧的正文。", "旧的正文，用户刚改过。");
  await withVault({ [OLD_PATH]: edited }, async (root) => {
    // 新笔记不存在 → 执行器返回 failed / note_not_found。
    const api = new FakeRelationApi([STEP_OLD, STEP_NEW]);
    const vault = createDirBackedApp(root);
    const summary = await runProposalSteps(vault.app, api, PROPOSAL_ID);

    assert.deepEqual(api.acks[0], {
      stepId: "step_old",
      result: { outcome: "stale", observed_fingerprint: fingerprint(edited) }
    });
    assert.equal(api.acks[1].stepId, "step_new");
    assert.equal(api.acks[1].result.outcome, "failed");
    assert.equal(api.acks[1].result.error_code, "note_not_found");
    assert.equal(api.acks[1].result.after_fingerprint, undefined);
    assert.deepEqual(summary.steps.map((record) => [record.outcome, record.error_code]), [
      ["stale", null],
      ["failed", "note_not_found"]
    ]);
    assert.equal(summary.proposal_status, "stale");
    // 作废时一个字节都不动。
    assert.equal(readNote(root, OLD_PATH), edited);
  });
});

// 上限失效时循环只走微任务、不让出事件循环，测试超时救不了；所以假接口自己数到 50 就抛错，让用例失败而不是卡住。
const RUNAWAY_GUARD = 50;

test("runProposalSteps stops at the step limit and when a step comes back after its ack", async () => {
  await withVault({ [OLD_PATH]: OLD_TEXT }, async (root) => {
    const vault = createDirBackedApp(root);
    let issued = 0;
    const acked: string[] = [];
    // 后端出错：永远有下一步（每次一个新编号）。
    const endless: RelationWritebackApi = {
      nextRelationStep: async () => {
        issued += 1;
        if (issued > RUNAWAY_GUARD) {
          throw new Error("the runner did not stop at its step limit");
        }
        const opId = `op_c${String(issued).padStart(11, "0")}`;
        return {
          proposal_id: PROPOSAL_ID,
          proposal_status: "executing",
          step: makeStep(`step_${issued}`, issued, OLD_PATH, OLD_TEXT, [linkOp(opId, OLD_PATH, 3, "旧的正文。")])
        };
      },
      ackRelationStep: async (stepId) => {
        acked.push(stepId);
        return { step_id: stepId, step_status: "applied", proposal_status: "executing", items: [] };
      },
      listUnconfirmedRelationSteps: async () => ({ steps: [] }),
      listRelationProposals: async () => ({ proposals: [] })
    };
    await assert.rejects(runProposalSteps(vault.app, endless, PROPOSAL_ID, { maxSteps: 3 }), ProposalRunAbortedError);
    assert.deepEqual(acked, ["step_1", "step_2", "step_3"]);
    assert.equal(issued, 4);

    // 后端出错：回报成功后又把同一步发回来。
    const acks: string[] = [];
    const repeating: RelationWritebackApi = {
      ...endless,
      nextRelationStep: async () => {
        if (acks.length > RUNAWAY_GUARD) {
          throw new Error("the runner kept re-running an acked step");
        }
        return { proposal_id: PROPOSAL_ID, proposal_status: "executing", step: STEP_OLD };
      },
      ackRelationStep: async (stepId) => {
        acks.push(stepId);
        return { step_id: stepId, step_status: "applied", proposal_status: "executing", items: [] };
      }
    };
    await assert.rejects(runProposalSteps(vault.app, repeating, PROPOSAL_ID), ProposalRunAbortedError);
    assert.deepEqual(acks, ["step_old"]);
    assert.equal(countOccurrences(readNote(root, OLD_PATH), markerToken(OP_OLD)), 1);
  });
});

// ---------------------------------------------------------------- reconcileOnStartup

test("reconcileOnStartup only records an already written step, then finishes the executing proposal", async () => {
  await withVault({ [OLD_PATH]: OLD_TEXT, [NEW_PATH]: NEW_TEXT }, async (root) => {
    const api = new FakeRelationApi([STEP_OLD, STEP_NEW]);
    api.failAcks = 1;
    await assert.rejects(runProposalSteps(createDirBackedApp(root).app, api, PROPOSAL_ID));
    const firstWrite = fs.readFileSync(path.join(root, ...OLD_PATH.split("/")));

    // 新的 App 实例（插件重新加载 / 后端重启后）。
    const vault = createDirBackedApp(root);
    api.calls.length = 0;
    const summary = await reconcileOnStartup(vault.app, api);

    assert.deepEqual(
      summary.unconfirmed.map((record) => [record.step_id, record.outcome, record.step_status]),
      [["step_old", "already_applied", "applied"]]
    );
    // “已经写过”只补记录：回报 already_applied，笔记字节和第一次写完时完全相同，编号只有一个。
    assert.deepEqual(api.acks[0], {
      stepId: "step_old",
      result: { outcome: "already_applied", observed_fingerprint: fingerprint(OLD_TEXT) }
    });
    assert.ok(fs.readFileSync(path.join(root, ...OLD_PATH.split("/"))).equals(firstWrite));
    assert.equal(countOccurrences(readNote(root, OLD_PATH), markerToken(OP_OLD)), 1);
    // 然后继续做完 executing 的提案。
    assert.deepEqual(summary.proposals.map((run) => [run.proposal_id, run.proposal_status]), [[PROPOSAL_ID, "done"]]);
    assert.deepEqual(summary.proposals[0].steps.map((record) => [record.step_id, record.outcome]), [["step_new", "applied"]]);
    assert.deepEqual(api.calls, [
      "unconfirmed",
      "ack:step_old",
      "list:executing",
      `next:${PROPOSAL_ID}`,
      "ack:step_new",
      `next:${PROPOSAL_ID}`
    ]);
    assert.equal(countOccurrences(readNote(root, NEW_PATH), markerToken(OP_NEW)), 1);
  });
});

test("reconcileOnStartup continues an executing proposal that crashed between two steps", async () => {
  await withVault({ [OLD_PATH]: OLD_TEXT, [NEW_PATH]: NEW_TEXT }, async (root) => {
    const api = new FakeRelationApi([STEP_OLD, STEP_NEW]);
    // 第一步写完并回报成功后崩溃：没有未确认的步骤，提案还是 executing。
    await runProposalSteps(createDirBackedApp(root).app, api, PROPOSAL_ID, {
      afterAck: () => {
        throw new Error("crash after the first ack");
      }
    }).catch(() => undefined);
    assert.equal(api.stepStatus("step_old"), "applied");
    const firstNote = fs.readFileSync(path.join(root, ...OLD_PATH.split("/")));

    const vault = createDirBackedApp(root);
    const summary = await reconcileOnStartup(vault.app, api);
    assert.deepEqual(summary.unconfirmed, []);
    assert.deepEqual(summary.proposals[0].steps.map((record) => [record.seq, record.note_path, record.outcome]), [
      [1, NEW_PATH, "applied"]
    ]);
    assert.equal(summary.proposals[0].proposal_status, "done");
    assert.equal(vault.processCalls(OLD_PATH), 0);
    assert.ok(fs.readFileSync(path.join(root, ...OLD_PATH.split("/"))).equals(firstNote));
  });
});

test("reconcileOnStartup writes nothing when nothing is unconfirmed or executing", async () => {
  await withVault({ [OLD_PATH]: OLD_TEXT, [NEW_PATH]: NEW_TEXT }, async (root) => {
    const api = new FakeRelationApi([STEP_OLD, STEP_NEW], "pending", [{ proposal_id: "prop_done", status: "done" }]);
    const vault = createDirBackedApp(root);
    const summary = await reconcileOnStartup(vault.app, api);

    assert.deepEqual(summary, { unconfirmed: [], proposals: [] });
    assert.deepEqual(api.calls, ["unconfirmed", "list:executing"]);
    assert.deepEqual(api.acks, []);
    assert.equal(vault.processCalls(OLD_PATH) + vault.processCalls(NEW_PATH), 0);
    assert.equal(readNote(root, OLD_PATH), OLD_TEXT);
    assert.equal(readNote(root, NEW_PATH), NEW_TEXT);
  });
});

test("reconcileOnStartup acks an unconfirmed step that the user edited as stale and leaves the note alone", async () => {
  const edited = OLD_TEXT.replace("旧的正文。", "旧的正文，下发后用户改了。");
  await withVault({ [OLD_PATH]: edited, [NEW_PATH]: NEW_TEXT }, async (root) => {
    const api = new FakeRelationApi([STEP_OLD, STEP_NEW]);
    api.markDispatched("step_old");
    api.markAcked("step_new", "applied");
    const summary = await reconcileOnStartup(createDirBackedApp(root).app, api);
    assert.deepEqual(summary.unconfirmed.map((record) => record.outcome), ["stale"]);
    assert.equal(readNote(root, OLD_PATH), edited);
    assert.equal(api.status, "partial");
  });
});

// ---------------------------------------------------------------- createReconcileTrigger

function snapshot(status: BackendRuntimeStatus, apiVersion: number | null = 2): BackendRuntimeSnapshot {
  const health = status === "ready"
    ? ({ status: "ok", api_version: apiVersion, schema_version: 11 } as unknown as HealthResponse)
    : null;
  return {
    status,
    status_message: "",
    health,
    startup_command_configured: false,
    auto_start_enabled: false,
    tracked_pid: null,
    last_checked_at: null,
    last_started_at: null,
    last_ready_at: null,
    last_error: null,
    last_exit_code: null,
    recent_output: []
  };
}

function flush(): Promise<void> {
  return new Promise((resolve) => setImmediate(resolve));
}

test("createReconcileTrigger runs only when the backend turns ready", async () => {
  let runs = 0;
  const listener = createReconcileTrigger({ run: async () => { runs += 1; } });
  listener(snapshot("checking"));
  assert.equal(runs, 0);
  listener(snapshot("ready"));
  await flush();
  assert.equal(runs, 1);
  // 一直是 ready（别的字段变了）不再触发。
  listener(snapshot("ready"));
  listener(snapshot("ready"));
  await flush();
  assert.equal(runs, 1);
  // 后端崩了又起来：再触发一次。
  listener(snapshot("checking"));
  listener(snapshot("unavailable"));
  listener(snapshot("starting"));
  await flush();
  assert.equal(runs, 1);
  listener(snapshot("ready"));
  await flush();
  assert.equal(runs, 2);
  // 第一次看到的快照就是 ready（插件加载时后端已经在跑）也算变成 ready。
  let freshRuns = 0;
  const fresh = createReconcileTrigger({ run: async () => { freshRuns += 1; } });
  fresh(snapshot("ready"));
  await flush();
  assert.equal(freshRuns, 1);
});

test("createReconcileTrigger does not re-enter while a run is still going", async () => {
  let runs = 0;
  let release: () => void = () => {};
  const listener = createReconcileTrigger({
    run: () => {
      runs += 1;
      return new Promise<void>((resolve) => {
        release = resolve;
      });
    }
  });
  listener(snapshot("ready"));
  listener(snapshot("checking"));
  listener(snapshot("ready"));
  await flush();
  assert.equal(runs, 1);
  release();
  await flush();
  listener(snapshot("checking"));
  listener(snapshot("ready"));
  await flush();
  assert.equal(runs, 2);
});

test("createReconcileTrigger skips run on a version mismatch and reports it only once", async () => {
  let runs = 0;
  const reported: Array<number | null | undefined> = [];
  const listener = createReconcileTrigger({
    run: async () => { runs += 1; },
    onVersionMismatch: (health) => {
      reported.push(health?.api_version);
    }
  });
  listener(snapshot("ready", 1));
  listener(snapshot("checking"));
  listener(snapshot("ready", null));
  listener(snapshot("checking"));
  listener({ ...snapshot("ready"), health: null });
  await flush();
  assert.equal(runs, 0);
  assert.deepEqual(reported, [1]);
  // 后端升级后变成 ready：照常对账，不再提示。
  listener(snapshot("checking"));
  listener(snapshot("ready", 2));
  await flush();
  assert.equal(runs, 1);
  assert.deepEqual(reported, [1]);
});

test("createReconcileTrigger never lets run errors escape the listener", async () => {
  const unhandled: unknown[] = [];
  const onUnhandled = (reason: unknown): void => {
    unhandled.push(reason);
  };
  process.on("unhandledRejection", onUnhandled);
  try {
    let syncRuns = 0;
    const throwing = createReconcileTrigger({
      run: () => {
        syncRuns += 1;
        throw new Error("sync boom");
      }
    });
    assert.doesNotThrow(() => throwing(snapshot("ready")));
    await flush();
    throwing(snapshot("checking"));
    assert.doesNotThrow(() => throwing(snapshot("ready")));
    await flush();
    assert.equal(syncRuns, 2);

    let asyncRuns = 0;
    const rejecting = createReconcileTrigger({
      run: async () => {
        asyncRuns += 1;
        throw new Error("async boom");
      },
      onVersionMismatch: () => {
        throw new Error("notice boom");
      }
    });
    assert.doesNotThrow(() => rejecting(snapshot("ready")));
    await flush();
    rejecting(snapshot("checking"));
    assert.doesNotThrow(() => rejecting(snapshot("ready")));
    await flush();
    assert.equal(asyncRuns, 2);
    rejecting(snapshot("checking"));
    assert.doesNotThrow(() => rejecting(snapshot("ready", 3)));
    await flush();
    assert.deepEqual(unhandled, []);
  } finally {
    process.off("unhandledRejection", onUnhandled);
  }
});
