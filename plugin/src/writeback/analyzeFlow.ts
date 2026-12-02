import { formatApiErrorMessage } from "../api/client.ts";
import type { AnalysisJob, AnalysisJobStatus } from "./relationContracts.ts";

// “分析当前笔记的关系”（W7 卡“任务方案”第 3 节）：提交分析任务、轮询、结束后的提示。纯逻辑，不依赖 Obsidian；
// main.ts 只把“当前笔记的路径”“弹提示”“打开面板并刷新”传进来。分析只由命令触发，不监听文件（Q-005）。
// 同一篇笔记重复触发时后端返回同一个任务，这里不防重（规则 4）。界面文字用英文，和旧面板一致。

export const DEFAULT_POLL_INTERVAL_MS = 2000;
export const DEFAULT_POLL_TIMEOUT_MS = 30 * 60 * 1000;
/** W6b 的 AnalysisResult 计数里“存进提案的待审条目数”的键名。 */
export const PENDING_ITEMS_COUNT_KEY = "items_pending";
/** 判断失败（重试后仍失败）的章节数：这些章节这次没判成，再分析一次会重试。 */
export const JUDGE_FAILED_SECTIONS_COUNT_KEY = "judge_failed_sections";
/** 合格但超出每篇上限、没有判断的章节数。 */
export const SECTIONS_OVER_LIMIT_COUNT_KEY = "sections_over_limit";

export interface AnalysisJobApi {
  getAnalysisJob(jobId: string): Promise<AnalysisJob>;
}

export interface AnalyzeNoteApi extends AnalysisJobApi {
  analyzeNote(notePath: string): Promise<AnalysisJob>;
}

export interface PollAnalysisOptions {
  intervalMs?: number;
  timeoutMs?: number;
  sleep?: (ms: number) => Promise<void>;
  /** 任务的状态或阶段变了（含第一次取到）时调。 */
  onUpdate?: (job: AnalysisJob) => void;
}

/** 等满 timeoutMs 任务还没结束。任务本身还在后端跑。 */
export class AnalysisPollTimeoutError extends Error {
  readonly jobId: string;
  readonly lastJob: AnalysisJob;

  constructor(jobId: string, lastJob: AnalysisJob, timeoutMs: number) {
    super(
      `Relation analysis ${jobId} is still ${lastJob.status} after ${Math.round(timeoutMs / 60000)} min; `
      + "it keeps running in the backend. Refresh the relation proposal panel later."
    );
    this.name = "AnalysisPollTimeoutError";
    this.jobId = jobId;
    this.lastJob = lastJob;
  }
}

export function isTerminalJobStatus(status: AnalysisJobStatus): boolean {
  return status === "done" || status === "failed";
}

/**
 * 规则 2：先取一次，之后每隔 intervalMs 取一次；状态或阶段变了就调 onUpdate；done / failed 时返回任务。
 * 累计等了 timeoutMs 还没结束就抛 AnalysisPollTimeoutError。取任务出错就停下、原样抛出去（后端在本机，
 * 取不到多半是后端停了，那样任务也没了），不重试。
 */
export async function pollAnalysisJob(
  api: AnalysisJobApi,
  jobId: string,
  options: PollAnalysisOptions = {}
): Promise<AnalysisJob> {
  const intervalMs = options.intervalMs ?? DEFAULT_POLL_INTERVAL_MS;
  const timeoutMs = options.timeoutMs ?? DEFAULT_POLL_TIMEOUT_MS;
  const sleep = options.sleep ?? defaultSleep;
  if (!(intervalMs > 0)) {
    throw new RangeError(`intervalMs must be positive, got ${intervalMs}`);
  }
  let waitedMs = 0;
  let lastKey: string | null = null;
  for (;;) {
    const job = await api.getAnalysisJob(jobId);
    const key = `${job.status}|${job.phase ?? ""}`;
    if (key !== lastKey) {
      lastKey = key;
      options.onUpdate?.(job);
    }
    if (isTerminalJobStatus(job.status)) {
      return job;
    }
    if (waitedMs >= timeoutMs) {
      throw new AnalysisPollTimeoutError(jobId, job, timeoutMs);
    }
    await sleep(intervalMs);
    waitedMs += intervalMs;
  }
}

// ---------------------------------------------------------------- 状态说明

const PHASE_TEXT: Record<string, string> = {
  indexing: "updating the vault index (the first run can take more than ten minutes)",
  recalling: "finding candidate sections",
  judging: "judging relations with the model",
  compiling: "building the proposal"
};

/** 失败的 error_code（W6c：拒绝原因的短名、interrupted、exception）。 */
const ERROR_TEXT: Record<string, string> = {
  interrupted: "the backend restarted before the analysis finished; run it again",
  exception: "unexpected error in the backend",
  invalid_path: "the note path is not a valid vault-relative path",
  absolute_path: "the note path is not a valid vault-relative path",
  not_canonical: "the note path is not a valid vault-relative path",
  not_markdown: "only Markdown notes can be analyzed",
  vault_missing: "the backend's vault folder (KS_VAULT_DIR) does not exist",
  outside_vault: "the note is outside the backend's vault folder (check KS_VAULT_DIR)",
  not_found: "the backend cannot find this note in its vault folder (check KS_VAULT_DIR)",
  excluded_dir: "the note is in a folder the backend skips",
  chat_not_configured: "the backend has no chat model configured",
  embedding_not_configured: "the backend has no embedding model configured",
  chat_unavailable: "the chat model service was unavailable",
  embedding_unavailable: "the embedding service was unavailable",
  new_note_unreadable: "the note could not be read"
};

/** 失败原因：认得的 error_code 给说明；exception 和没见过的 error_code 带上后端的 error 原文。 */
export function describeAnalysisError(job: AnalysisJob): string {
  const code = job.error_code ?? null;
  const error = job.error ?? null;
  if (code === null) {
    return error ?? "unknown error";
  }
  const known = ERROR_TEXT[code];
  if (known !== undefined && code !== "exception") {
    return known;
  }
  const head = known ?? code;
  return error ? `${head}: ${error}` : head;
}

/** 任务现在的状态，一句话。 */
export function describeAnalysisJob(job: AnalysisJob): string {
  const notePath = job.note_path;
  const status: AnalysisJobStatus = job.status;
  switch (status) {
    case "queued":
      return `Relation analysis of ${notePath} is queued.`;
    case "running": {
      const phase = job.phase ?? null;
      if (phase === null || phase === "") {
        return `Analyzing ${notePath}…`;
      }
      return `Analyzing ${notePath}: ${PHASE_TEXT[phase] ?? phase}…`;
    }
    case "done":
    case "failed":
      return summarizeAnalysisJob(job).message;
    default:
      return `Relation analysis of ${notePath}: ${String(status)}`;
  }
}

/** 任务做完了，但有章节没判：判断失败的、超出每篇上限的。 */
export interface UnjudgedSections {
  judgeFailedSections: number;
  sectionsOverLimit: number;
}

export type AnalysisOutcome =
  | ({ kind: "proposals"; proposalId: string; pendingItems: number; message: string } & UnjudgedSections)
  | ({ kind: "nothing"; message: string } & UnjudgedSections)
  | { kind: "failed"; errorCode: string | null; message: string };

/** 计数里的一个值；键不存在或不是有限的数字按 0。 */
function countOf(counts: Record<string, number>, key: string): number {
  const value: unknown = counts[key];
  return typeof value === "number" && Number.isFinite(value) ? value : 0;
}

function plural(count: number, one: string, many: string): string {
  return `${count} ${count === 1 ? one : many}`;
}

/**
 * done 的任务里有章节没判时，接在提示后面的话（没有就是空串）。不说出来，用户会以为整篇都分析过了，
 * 那几节里该提的关系就悄悄漏掉；判断失败的再分析一次会重试（已经提过的靠去重不会重复）。
 */
function unjudgedNote(sections: UnjudgedSections): string {
  let note = "";
  if (sections.judgeFailedSections > 0) {
    const them = sections.judgeFailedSections === 1 ? "it" : "them";
    note += ` ${plural(sections.judgeFailedSections, "section", "sections")} could not be judged this time;`
      + ` run the analysis again to retry ${them}.`;
  }
  if (sections.sectionsOverLimit > 0) {
    const were = sections.sectionsOverLimit === 1 ? "was" : "were";
    note += ` ${plural(sections.sectionsOverLimit, "section", "sections")} ${were} not analyzed`
      + " because the note is over the per-note section limit.";
  }
  return note;
}

/**
 * 规则 3：结束后的提示。有待审条目（有提案号且计数里待审条目数 > 0）→ proposals；没有 → nothing；
 * 失败 → failed，带 error_code 的说明。done 的两种都在后面补一句“有几个章节没判成 / 超出上限没判”
 * （计数 judge_failed_sections、sections_over_limit 大于 0 时）。只接受 done / failed 的任务。
 */
export function summarizeAnalysisJob(job: AnalysisJob): AnalysisOutcome {
  if (job.status === "failed") {
    return {
      kind: "failed",
      errorCode: job.error_code ?? null,
      message: `Relation analysis of ${job.note_path} failed: ${describeAnalysisError(job)}.`
    };
  }
  if (job.status !== "done") {
    throw new Error(`analysis job ${job.job_id} is ${job.status}, not finished`);
  }
  const pendingItems = job.counts[PENDING_ITEMS_COUNT_KEY] ?? 0;
  const proposalId = job.proposal_id ?? null;
  const unjudged: UnjudgedSections = {
    judgeFailedSections: countOf(job.counts, JUDGE_FAILED_SECTIONS_COUNT_KEY),
    sectionsOverLimit: countOf(job.counts, SECTIONS_OVER_LIMIT_COUNT_KEY)
  };
  const note = unjudgedNote(unjudged);
  if (proposalId !== null && pendingItems > 0) {
    const noun = pendingItems === 1 ? "item" : "items";
    return {
      kind: "proposals",
      proposalId,
      pendingItems,
      ...unjudged,
      message: `Relation analysis of ${job.note_path} produced ${pendingItems} ${noun} to review.${note}`
    };
  }
  return {
    kind: "nothing",
    ...unjudged,
    message: `Relation analysis of ${job.note_path}: nothing new to propose.${note}`
  };
}

// ---------------------------------------------------------------- 命令

/** 当前文件是 Markdown 笔记就返回它的库内相对路径，否则 null。 */
export function markdownNotePath(file: { path: string; extension: string } | null): string | null {
  if (file === null || file.extension !== "md") {
    return null;
  }
  return file.path;
}

export interface AnalyzeCommandDeps {
  api: AnalyzeNoteApi;
  /** 当前打开的 Markdown 笔记的库内相对路径；没有就是 null（见 markdownNotePath）。 */
  notePath: string | null;
  notify: (message: string) => void;
  /** 有待审条目时调：打开关系提案面板并刷新。 */
  showProposals: () => void | Promise<void>;
  poll?: Omit<PollAnalysisOptions, "onUpdate">;
}

export type AnalyzeCommandResult =
  | AnalysisOutcome
  | { kind: "no_note"; message: string }
  | { kind: "submit_error"; message: string }
  | { kind: "timeout"; jobId: string; message: string }
  | { kind: "poll_error"; jobId: string; message: string };

export const NO_NOTE_MESSAGE = "Open a Markdown note first, then run “Analyze relations of current note”.";

/**
 * 规则 1、3：没有打开的 Markdown 笔记 → 提示并结束；否则提交分析、轮询（排队和每个阶段各提示一次），
 * 结束后按 summarizeAnalysisJob 提示；有待审条目时调 showProposals。每种结局都只 notify 一次结论。
 */
export async function runAnalyzeCommand(deps: AnalyzeCommandDeps): Promise<AnalyzeCommandResult> {
  if (deps.notePath === null) {
    deps.notify(NO_NOTE_MESSAGE);
    return { kind: "no_note", message: NO_NOTE_MESSAGE };
  }

  let submitted: AnalysisJob;
  try {
    submitted = await deps.api.analyzeNote(deps.notePath);
  } catch (error) {
    const message = `Could not start relation analysis of ${deps.notePath}: ${formatApiErrorMessage(error)}`;
    deps.notify(message);
    return { kind: "submit_error", message };
  }

  let finished: AnalysisJob;
  try {
    finished = await pollAnalysisJob(deps.api, submitted.job_id, {
      ...deps.poll,
      onUpdate: (job) => {
        if (!isTerminalJobStatus(job.status)) {
          deps.notify(describeAnalysisJob(job));
        }
      }
    });
  } catch (error) {
    if (error instanceof AnalysisPollTimeoutError) {
      deps.notify(error.message);
      return { kind: "timeout", jobId: submitted.job_id, message: error.message };
    }
    const message = (
      `Lost contact with the backend while waiting for relation analysis of ${deps.notePath}: `
      + `${formatApiErrorMessage(error)}. If the backend stopped, the analysis stopped with it; run it again.`
    );
    deps.notify(message);
    return { kind: "poll_error", jobId: submitted.job_id, message };
  }

  const outcome = summarizeAnalysisJob(finished);
  deps.notify(outcome.message);
  if (outcome.kind === "proposals") {
    await deps.showProposals();
  }
  return outcome;
}

function defaultSleep(ms: number): Promise<void> {
  return new Promise((resolve) => {
    globalThis.setTimeout(resolve, ms);
  });
}
