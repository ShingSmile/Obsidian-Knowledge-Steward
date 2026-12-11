import type {
  HealthResponse,
  WorkflowPendingApprovalsResponse,
  WorkflowInvokeRequest,
  WorkflowInvokeResponse,
  WorkflowRollbackRequest,
  WorkflowRollbackResponse,
  WorkflowResumeRequest,
  WorkflowResumeResponse
} from "../contracts.ts";
import type {
  AnalysisJob,
  AnalyzeRequest,
  NextStepResponse,
  ProposalDecisionRequest,
  ProposalDecisionResponse,
  RelationProposalListResponse,
  RelationProposalStatus,
  StepAckRequest,
  StepAckResponse,
  UnconfirmedStepsResponse
} from "../writeback/relationContracts.ts";

export class KnowledgeStewardApiError extends Error {
  readonly status: number;
  readonly detail?: string;

  constructor(status: number, detail?: string) {
    super(detail ? `Request failed with status ${status}: ${detail}` : `Request failed with status ${status}`);
    this.name = "KnowledgeStewardApiError";
    this.status = status;
    this.detail = detail;
  }
}

export class KnowledgeStewardApiClient {
  private readonly baseUrl: string;
  private readonly timeoutMs: number;

  constructor(
    baseUrl: string,
    timeoutMs: number
  ) {
    this.baseUrl = baseUrl;
    this.timeoutMs = timeoutMs;
  }

  private async request<T>(path: string, init?: RequestInit): Promise<T> {
    const controller = new AbortController();
    // globalThis 的定时器在 Obsidian 里就是 window 的那一个；这样写，同一个客户端也能在 Node 里跑（W5b 的演示）。
    const timeout = globalThis.setTimeout(() => controller.abort(), this.timeoutMs);

    try {
      const response = await fetch(`${this.baseUrl}${path}`, {
        ...init,
        signal: controller.signal,
        headers: {
          "Content-Type": "application/json",
          ...(init?.headers ?? {})
        }
      });

      if (!response.ok) {
        throw new KnowledgeStewardApiError(
          response.status,
          await extractErrorDetail(response)
        );
      }

      return (await response.json()) as T;
    } catch (error) {
      if (error instanceof DOMException && error.name === "AbortError") {
        throw new Error(`Request timed out after ${this.timeoutMs}ms`);
      }
      throw error;
    } finally {
      globalThis.clearTimeout(timeout);
    }
  }

  getHealth(): Promise<HealthResponse> {
    return this.request<HealthResponse>("/health");
  }

  invokeWorkflow(payload: WorkflowInvokeRequest): Promise<WorkflowInvokeResponse> {
    return this.request<WorkflowInvokeResponse>("/workflows/invoke", {
      method: "POST",
      body: JSON.stringify(payload)
    });
  }

  resumeWorkflow(payload: WorkflowResumeRequest): Promise<WorkflowResumeResponse> {
    return this.request<WorkflowResumeResponse>("/workflows/resume", {
      method: "POST",
      body: JSON.stringify(payload)
    });
  }

  rollbackWorkflow(payload: WorkflowRollbackRequest): Promise<WorkflowRollbackResponse> {
    return this.request<WorkflowRollbackResponse>("/workflows/rollback", {
      method: "POST",
      body: JSON.stringify(payload)
    });
  }

  listPendingApprovals(): Promise<WorkflowPendingApprovalsResponse> {
    return this.request<WorkflowPendingApprovalsResponse>("/workflows/pending-approvals");
  }

  // ---- 关系提案写回（W5a 的 5 个接口；方法名固定，W7 的界面也用）

  listRelationProposals(status?: RelationProposalStatus): Promise<RelationProposalListResponse> {
    const query = status === undefined ? "" : `?status=${encodeURIComponent(status)}`;
    return this.request<RelationProposalListResponse>(`/relation/proposals${query}`);
  }

  submitRelationDecision(
    proposalId: string,
    request: ProposalDecisionRequest
  ): Promise<ProposalDecisionResponse> {
    return this.request<ProposalDecisionResponse>(
      `/relation/proposals/${encodeURIComponent(proposalId)}/decision`,
      {
        method: "POST",
        body: JSON.stringify(request)
      }
    );
  }

  nextRelationStep(proposalId: string): Promise<NextStepResponse> {
    return this.request<NextStepResponse>(
      `/relation/proposals/${encodeURIComponent(proposalId)}/next-step`,
      { method: "POST" }
    );
  }

  ackRelationStep(stepId: string, result: StepAckRequest): Promise<StepAckResponse> {
    return this.request<StepAckResponse>(`/relation/steps/${encodeURIComponent(stepId)}/ack`, {
      method: "POST",
      body: JSON.stringify(result)
    });
  }

  listUnconfirmedRelationSteps(): Promise<UnconfirmedStepsResponse> {
    return this.request<UnconfirmedStepsResponse>("/relation/steps/unconfirmed");
  }

  // ---- 分析任务（W6c 的 2 个接口；W7 的命令和面板用）

  /**
   * 提交一篇笔记的分析；同一篇笔记已有排队或执行中的任务时后端返回那个任务。
   * `options.fresh`（E4b1）为真时请求体带 `fresh: true`（“重新分析，不用上次的结果”）；不为真时请求体和以前一样只有 note_path。
   */
  analyzeNote(notePath: string, options: Pick<AnalyzeRequest, "fresh"> = {}): Promise<AnalysisJob> {
    const body: AnalyzeRequest = options.fresh === true
      ? { note_path: notePath, fresh: true }
      : { note_path: notePath };
    return this.request<AnalysisJob>("/relation/analyze", {
      method: "POST",
      body: JSON.stringify(body)
    });
  }

  getAnalysisJob(jobId: string): Promise<AnalysisJob> {
    return this.request<AnalysisJob>(`/relation/analyze/${encodeURIComponent(jobId)}`);
  }
}

export function formatApiErrorMessage(error: unknown): string {
  if (error instanceof KnowledgeStewardApiError) {
    return error.detail
      ? `Backend error ${error.status}: ${error.detail}`
      : `Backend error ${error.status}`;
  }
  if (error instanceof Error) {
    return error.message;
  }
  return String(error);
}

async function extractErrorDetail(response: Response): Promise<string | undefined> {
  try {
    const payload = (await response.json()) as { detail?: unknown };
    if (typeof payload.detail === "string") {
      return payload.detail;
    }
    if (payload.detail !== undefined) {
      return JSON.stringify(payload.detail);
    }
  } catch {
    // 后端偶尔会返回空体或非 JSON 错误页，这里静默回落到状态码即可。
  }
  return undefined;
}
