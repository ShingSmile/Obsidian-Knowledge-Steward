// 预览用的假接口客户端（W10 A）。继承真实的 KnowledgeStewardApiClient，把每个公开方法都换成内存里的假后端，
// 一个真实请求也不发（main.ts 另外把 fetch 换成了报错的桩，兜底）。
//
// 假后端只做面板需要的那部分：列提案、查分析任务（夹具的 job；没有就回 404）、收决定（记下请求给自检用）、
// 给出写入后的最终状态。写入那一步是简化的：
// 第一次 next-step 就直接按夹具（writeOutcomes）把批准的条目定成终态、返回“没有下一步”，
// 所以真实的 runProposalSteps 会跑，但不会调用执行器（不读写任何笔记文件）。面板据此显示的“最终结果”
// 和真实后端写完之后返回的是同一种数据。
// 面板不该调用的方法（发起分析、旧工作流、启动对账）被调用了就登记错误，截图脚本据此失败。

import { KnowledgeStewardApiClient, KnowledgeStewardApiError } from "../src/api/client.ts";
import type {
  HealthResponse,
  WorkflowInvokeResponse,
  WorkflowPendingApprovalsResponse,
  WorkflowResumeResponse,
  WorkflowRollbackResponse
} from "../src/contracts.ts";
import { RELATION_API_VERSION } from "../src/writeback/proposalRunner.ts";
import type {
  AnalysisJob,
  ItemStatusView,
  NextStepResponse,
  ProposalDecisionRequest,
  ProposalDecisionResponse,
  RelationProposal,
  RelationProposalListResponse,
  RelationProposalStatus,
  StepAckResponse,
  UnconfirmedStepsResponse
} from "../src/writeback/relationContracts.ts";
import type { PreviewScenario } from "./fixtures.ts";
import { previewFail } from "./previewErrors.ts";

/** 假的网络延迟：让面板真的经历“等待中”的重画。预览页跑在 Chromium 的虚拟时间里，不耗真实时间。 */
const LATENCY_MS = 20;
const DECIDED_AT = "2026-12-02T04:18:33.512907+00:00";
const FINISHED_AT = "2026-12-02T04:18:35.106244+00:00";

const HEALTH: HealthResponse = {
  service_name: "knowledge-steward-backend",
  version: "0.2.0",
  status: "ok",
  model_strategy: "preview",
  supported_actions: ["relation_steward"],
  providers: [],
  sample_vault: {
    path: "/tmp/ks-preview-vault",
    note_count: 0,
    frontmatter_note_count: 0,
    wikilink_count: 0,
    task_checkbox_count: 0,
    template_family_counts: {}
  },
  generated_at: "2026-12-02T03:40:00+00:00",
  api_version: RELATION_API_VERSION,
  schema_version: 9,
  vault_dir: "/tmp/ks-preview-vault"
};

function delay(ms: number): Promise<void> {
  return new Promise((resolve) => {
    setTimeout(resolve, ms);
  });
}

export class PreviewApiClient extends KnowledgeStewardApiClient {
  private readonly scenario: PreviewScenario;
  private readonly proposals: RelationProposal[];
  private inFlight = 0;
  /** 收到的每一次提交决定的请求（自检用）。 */
  readonly decisionRequests: ProposalDecisionRequest[] = [];

  constructor(scenario: PreviewScenario) {
    // 地址用不上：每个公开方法都被覆盖了。
    super("http://preview.invalid", 1000);
    this.scenario = scenario;
    this.proposals = [structuredClone(scenario.proposal)];
  }

  /** 还有没回来的请求。 */
  get busy(): boolean {
    return this.inFlight > 0;
  }

  /** 预览检查用：这份提案在假后端里现在的样子。 */
  snapshot(proposalId: string): RelationProposal {
    return structuredClone(this.find(proposalId));
  }

  private async respond<T>(compute: () => T): Promise<T> {
    this.inFlight += 1;
    try {
      await delay(LATENCY_MS);
      return structuredClone(compute());
    } finally {
      this.inFlight -= 1;
    }
  }

  private async fail(status: number, detail: string): Promise<never> {
    this.inFlight += 1;
    try {
      await delay(LATENCY_MS);
      throw new KnowledgeStewardApiError(status, detail);
    } finally {
      this.inFlight -= 1;
    }
  }

  private find(proposalId: string): RelationProposal {
    const proposal = this.proposals.find((candidate) => candidate.proposal_id === proposalId);
    if (!proposal) {
      return previewFail(`假后端里没有提案 ${proposalId}`);
    }
    return proposal;
  }

  private unexpected(method: string): never {
    return previewFail(`面板调用了 ${method}；预览的假后端没有接这个接口（面板在预览里不该走到这里）`);
  }

  // ---------------------------------------------------------------- 面板和后端状态用到的

  override getHealth(): Promise<HealthResponse> {
    return this.respond(() => HEALTH);
  }

  override listRelationProposals(status?: RelationProposalStatus): Promise<RelationProposalListResponse> {
    return this.respond(() => ({
      proposals: this.proposals.filter((proposal) => status === undefined || proposal.status === status)
    }));
  }

  override submitRelationDecision(
    proposalId: string,
    request: ProposalDecisionRequest
  ): Promise<ProposalDecisionResponse> {
    this.decisionRequests.push(structuredClone(request));
    return this.respond(() => {
      const proposal = this.find(proposalId);
      if (proposal.status !== "pending") {
        previewFail(`提案 ${proposalId} 是 ${proposal.status}，不能再提交决定`);
      }
      const pending = proposal.items.filter((item) => item.status === "pending");
      const byId = new Map(request.decisions.map((decision) => [decision.item_id, decision]));
      const missing = pending.filter((item) => !byId.has(item.item_id)).map((item) => item.item_id);
      if (missing.length > 0 || byId.size !== pending.length || request.decisions.length !== pending.length) {
        previewFail(`提交的决定和待审条目对不上（缺 ${missing.join("、") || "无"}；共 ${request.decisions.length} 条）`);
      }
      for (const item of pending) {
        const decision = byId.get(item.item_id);
        if (!decision) {
          continue;
        }
        item.decision_ms = decision.decision_ms ?? null;
        if (decision.decision === "approve") {
          item.draft_edited = decision.draft_edited ?? null;
          const stale = this.scenario.staleOnDecision[item.ordinal];
          item.status = stale === undefined ? "approved" : "stale";
          item.status_detail = stale ?? null;
        } else {
          item.status = decision.decision === "reject" ? "rejected" : "skipped";
        }
      }
      proposal.decided_at = DECIDED_AT;
      const anyApproved = proposal.items.some((item) => item.status === "approved");
      proposal.status = anyApproved ? "executing" : "done";
      if (!anyApproved) {
        proposal.finished_at = DECIDED_AT;
      }
      return {
        proposal_id: proposal.proposal_id,
        proposal_status: proposal.status,
        items: proposal.items.map((item): ItemStatusView => ({
          item_id: item.item_id,
          status: item.status,
          status_detail: item.status_detail ?? null
        }))
      };
    });
  }

  override nextRelationStep(proposalId: string): Promise<NextStepResponse> {
    return this.respond(() => {
      const proposal = this.find(proposalId);
      if (proposal.status === "executing") {
        let allWritten = true;
        for (const item of proposal.items) {
          if (item.status !== "approved") {
            continue;
          }
          const outcome = this.scenario.writeOutcomes[item.ordinal];
          if (outcome === undefined) {
            item.status = "applied";
            item.ops = item.ops.map((op) => ({ ...op, status: "applied" }));
          } else {
            allWritten = false;
            item.status = outcome.status;
            item.status_detail = outcome.status_detail;
            item.ops = item.ops.map((op) => ({ ...op, status: outcome.status === "stale" ? "stale" : "failed" }));
          }
        }
        const anyStale = proposal.items.some((item) => item.status === "stale");
        proposal.status = allWritten && !anyStale ? "done" : "partial";
        proposal.finished_at = FINISHED_AT;
      }
      return { proposal_id: proposal.proposal_id, proposal_status: proposal.status, step: null };
    });
  }

  /** 审阅时面板用 analysis_run_id 再读一次任务的计数。夹具没有任务时回 404（像旧数据那样取不到）。 */
  override getAnalysisJob(jobId: string): Promise<AnalysisJob> {
    const job = this.scenario.job;
    if (job === null || job.job_id !== jobId) {
      return this.fail(404, `analysis job ${jobId} not found`);
    }
    return this.respond(() => job);
  }

  // ---------------------------------------------------------------- 面板在预览里不该调用的

  override async ackRelationStep(): Promise<StepAckResponse> {
    return this.unexpected("ackRelationStep（假后端不下发步骤）");
  }

  override async listUnconfirmedRelationSteps(): Promise<UnconfirmedStepsResponse> {
    return this.unexpected("listUnconfirmedRelationSteps（启动对账）");
  }

  override async analyzeNote(): Promise<AnalysisJob> {
    return this.unexpected("analyzeNote");
  }


  override async invokeWorkflow(): Promise<WorkflowInvokeResponse> {
    return this.unexpected("invokeWorkflow");
  }

  override async resumeWorkflow(): Promise<WorkflowResumeResponse> {
    return this.unexpected("resumeWorkflow");
  }

  override async rollbackWorkflow(): Promise<WorkflowRollbackResponse> {
    return this.unexpected("rollbackWorkflow");
  }

  override async listPendingApprovals(): Promise<WorkflowPendingApprovalsResponse> {
    return this.unexpected("listPendingApprovals");
  }
}
