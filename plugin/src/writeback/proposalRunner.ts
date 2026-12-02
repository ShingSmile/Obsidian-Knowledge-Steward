import type { App } from "obsidian";

import type { BackendRuntimeSnapshot } from "../backend/runtime.ts";
import type { HealthResponse } from "../contracts.ts";
import type {
  NextStepResponse,
  RelationProposalListResponse,
  RelationProposalStatus,
  StepAckRequest,
  StepAckResponse,
  StepErrorCode,
  StepOutcome,
  StepStatus,
  UnconfirmedStepsResponse,
  WritebackStep
} from "./relationContracts.ts";
import { runWritebackStep, type StepExecutionResult } from "./stepExecutor.ts";

// 关系提案的执行循环和启动对账（W5b）。循环只负责“取下一步 → 交给执行器 → 照实回报”，
// 不带任何“该不该写”的判断：写不写、写过没有、笔记变没变，全由执行器（stepExecutor.ts）在
// Vault.process 的回调里判断；步骤顺序、跳过、终态全由后端（W5a）决定。
// 正常执行和崩溃恢复走同一个 runWritebackStep：它先找操作编号再比指纹，所以重复执行是安全的。

/** 插件认得的关系写回接口版本（后端 /health 的 api_version）。 */
export const RELATION_API_VERSION = 2;

/** 一份提案一次最多执行的步骤数。一步就是一篇笔记，正常的提案远到不了这个数。 */
export const DEFAULT_MAX_STEPS = 500;

/** 执行循环和对账用到的接口；正式实现是 KnowledgeStewardApiClient，测试里用假实现。 */
export interface RelationWritebackApi {
  nextRelationStep(proposalId: string): Promise<NextStepResponse>;
  ackRelationStep(stepId: string, result: StepAckRequest): Promise<StepAckResponse>;
  listUnconfirmedRelationSteps(): Promise<UnconfirmedStepsResponse>;
  listRelationProposals(status?: RelationProposalStatus): Promise<RelationProposalListResponse>;
}

/** 只给演示和测试用；正式调用不传。钩子抛的错照常抛出去。 */
export interface ProposalRunHooks {
  /** 执行器返回之后、回报之前（文件已经写完）。 */
  afterExecute?: (step: WritebackStep, result: StepExecutionResult) => void | Promise<void>;
  /** 回报成功之后、取下一步之前。 */
  afterAck?: (step: WritebackStep, result: StepExecutionResult, ack: StepAckResponse) => void | Promise<void>;
  /** 覆盖 DEFAULT_MAX_STEPS。 */
  maxSteps?: number;
}

/** 一步的执行和回报结果。 */
export interface StepRunRecord {
  step_id: string;
  proposal_id: string;
  seq: number;
  note_path: string;
  op_ids: string[];
  outcome: StepOutcome;
  error_code: StepErrorCode | null;
  /** 回报后后端记下的步骤状态。 */
  step_status: StepStatus;
  /** 回报后提案的状态。 */
  proposal_status: RelationProposalStatus;
}

export interface ProposalRunSummary {
  proposal_id: string;
  /** 取不到下一步时后端给的提案状态（终态）。 */
  proposal_status: RelationProposalStatus;
  steps: StepRunRecord[];
}

export interface ReconcileSummary {
  /** 第一段：启动时“已下发、未确认”的步骤，逐个交给执行器再回报。 */
  unconfirmed: StepRunRecord[];
  /** 第二段：还在 executing 的提案，逐个做完。 */
  proposals: ProposalRunSummary[];
}

/** 循环超过上限，或后端把刚回报过的步骤又发了一次：停下，剩下的留给下次对账。 */
export class ProposalRunAbortedError extends Error {
  readonly proposalId: string;

  constructor(proposalId: string, message: string) {
    super(message);
    this.name = "ProposalRunAbortedError";
    this.proposalId = proposalId;
  }
}

/**
 * 循环“取下一步 → runWritebackStep → 回报”，直到后端说没有步骤了，返回提案的终态。
 * 取步骤或回报失败（比如后端连不上）就停下、把错误原样抛出去：这一步留在“已下发”，等下次对账。
 */
export async function runProposalSteps(
  app: App,
  api: RelationWritebackApi,
  proposalId: string,
  hooks: ProposalRunHooks = {}
): Promise<ProposalRunSummary> {
  const maxSteps = hooks.maxSteps ?? DEFAULT_MAX_STEPS;
  const steps: StepRunRecord[] = [];
  const handled = new Set<string>();
  for (;;) {
    const next = await api.nextRelationStep(proposalId);
    const step = next.step ?? null;
    if (step === null) {
      return { proposal_id: proposalId, proposal_status: next.proposal_status, steps };
    }
    if (handled.has(step.step_id)) {
      // 回报成功的步骤已是终态，后端不该再发；再发说明两边对不上，不能原地打转。
      throw new ProposalRunAbortedError(
        proposalId,
        `backend dispatched step ${step.step_id} again after it was acked; stopping`
      );
    }
    if (steps.length >= maxSteps) {
      // 这一步已经标成“已下发”但没执行，和“下发后崩溃”一样，下次对账会接着做。
      throw new ProposalRunAbortedError(
        proposalId,
        `proposal ${proposalId} still has steps after ${maxSteps} steps; stopping`
      );
    }
    steps.push(await executeAndAck(app, api, step, hooks));
    handled.add(step.step_id);
  }
}

/**
 * 启动对账：先把“已下发、未确认”的步骤逐个交给同一个 runWritebackStep 再回报；
 * 再把还在 executing 的提案逐个 runProposalSteps 做完。任何一次接口调用失败就停下、抛出去，
 * 剩下的留给下次触发（重复触发是安全的）。没有未确认的步骤、也没有 executing 的提案时什么都不写。
 */
export async function reconcileOnStartup(
  app: App,
  api: RelationWritebackApi,
  hooks: ProposalRunHooks = {}
): Promise<ReconcileSummary> {
  const summary: ReconcileSummary = { unconfirmed: [], proposals: [] };
  const { steps } = await api.listUnconfirmedRelationSteps();
  for (const step of steps) {
    summary.unconfirmed.push(await executeAndAck(app, api, step, hooks));
  }
  const { proposals } = await api.listRelationProposals("executing");
  for (const proposal of proposals) {
    summary.proposals.push(await runProposalSteps(app, api, proposal.proposal_id, hooks));
  }
  return summary;
}

async function executeAndAck(
  app: App,
  api: RelationWritebackApi,
  step: WritebackStep,
  hooks: ProposalRunHooks
): Promise<StepRunRecord> {
  const result = await runWritebackStep(app, step);
  if (hooks.afterExecute) {
    await hooks.afterExecute(step, result);
  }
  // 执行器的结果就是 StepAckRequest，原样回报（作废、失败也照实报）。
  const ack = await api.ackRelationStep(step.step_id, result);
  if (hooks.afterAck) {
    await hooks.afterAck(step, result, ack);
  }
  return {
    step_id: step.step_id,
    proposal_id: step.proposal_id,
    seq: step.seq,
    note_path: step.note_path,
    op_ids: step.ops.map((op) => op.op_id),
    outcome: result.outcome,
    error_code: result.error_code ?? null,
    step_status: ack.step_status,
    proposal_status: ack.proposal_status
  };
}

// ---------------------------------------------------------------- 对账的触发点

export interface ReconcileTriggerOptions {
  /** 对账本体；自己负责报错。它抛的错（同步或异步）在这里吞掉，不会从监听函数里抛出去。 */
  run: () => unknown;
  /** 后端变成可用、但 api_version 不对时调；整个生命周期只调一次。 */
  onVersionMismatch?: (health: HealthResponse | null) => void;
}

/**
 * 返回一个 BackendRuntimeSnapshot 监听函数（给 runtime.subscribe 用）。
 * 后端状态从“不是 ready”变成 ready、且 health.api_version 是 RELATION_API_VERSION 时调一次 run()；
 * 上一次 run() 还没结束时这次触发直接丢掉（不排队）；版本不对时不调 run()。监听函数本身从不抛错。
 */
export function createReconcileTrigger(
  options: ReconcileTriggerOptions
): (snapshot: BackendRuntimeSnapshot) => void {
  let wasReady = false;
  let running = false;
  let mismatchReported = false;

  return (snapshot: BackendRuntimeSnapshot): void => {
    const ready = snapshot.status === "ready";
    const becameReady = ready && !wasReady;
    wasReady = ready;
    if (!becameReady) {
      return;
    }

    const health = snapshot.health ?? null;
    if (health?.api_version !== RELATION_API_VERSION) {
      if (!mismatchReported) {
        mismatchReported = true;
        try {
          options.onVersionMismatch?.(health);
        } catch {
          // 提示失败不能影响 runtime 的其他监听函数。
        }
      }
      return;
    }

    if (running) {
      return;
    }
    running = true;
    let pending: Promise<unknown>;
    try {
      pending = Promise.resolve(options.run());
    } catch (error) {
      pending = Promise.reject(error);
    }
    pending
      .catch(() => {
        // run 自己负责报错（main.ts 里是 console.error + Notice）；这里只保证不外泄。
      })
      .finally(() => {
        running = false;
      });
  };
}
