import { KnowledgeStewardApiError } from "../api/client.ts";
import type { AnalysisJob, AnalysisJobStatus, AnalyzeRequest } from "./relationContracts.ts";
import { noteName } from "./reviewModel.ts";

// “分析当前笔记的关系”（W7 卡“任务方案”第 3 节）：提交分析任务、轮询、结束后的提示。纯逻辑，不依赖 Obsidian；
// main.ts 只把“当前笔记的路径”“弹提示”“打开面板并刷新”传进来。分析只由命令触发，不监听文件（Q-005）。
// 同一篇笔记重复触发时后端返回同一个任务，这里不防重（规则 4）。提示文字是中文（W10 卡 B.3），笔记用名字（《笔记名》）。
// E4b1：“重新分析当前笔记（不用上次的结果）”走同一套流程，只是提交时带 fresh: true；轮询时后端暂时连不上（正在重启）
// 不马上放弃——任务能活过后端重启，后端起来后用原来的任务号接着做。

export const ANALYZE_COMMAND_NAME = "分析当前笔记的关系";
export const REANALYZE_FRESH_COMMAND_NAME = "重新分析当前笔记（不用上次的结果）";
export const DEFAULT_POLL_INTERVAL_MS = 2000;
export const DEFAULT_POLL_TIMEOUT_MS = 30 * 60 * 1000;
/** 取任务连续失败（连不上后端、请求超时、后端 5xx）累计不到这么久就照常按间隔再取（E4b1）。 */
export const DEFAULT_POLL_ERROR_GRACE_MS = 60 * 1000;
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
  /** `options.fresh`：E4b1 的“不用上次的结果”。不带 options 时和以前一样。 */
  analyzeNote(notePath: string, options?: Pick<AnalyzeRequest, "fresh">): Promise<AnalysisJob>;
}

export interface PollAnalysisOptions {
  intervalMs?: number;
  timeoutMs?: number;
  /**
   * E4b1：取任务连续失败累计不到这么久（按等过的间隔累计）就接着按 intervalMs 再取，取到了清零；默认 60 秒，0 是一失败
   * 就放弃。后端答了 4xx（比如任务不存在的 404）不算“暂时连不上”，马上原样抛出去。
   */
  errorGraceMs?: number;
  sleep?: (ms: number) => Promise<void>;
  /** 任务的状态或阶段变了（含第一次取到）时调。 */
  onUpdate?: (job: AnalysisJob) => void;
}

/** 等满 timeoutMs 任务还没结束。任务本身还在后端跑。 */
export class AnalysisPollTimeoutError extends Error {
  readonly jobId: string;
  readonly lastJob: AnalysisJob;

  constructor(jobId: string, lastJob: AnalysisJob, timeoutMs: number) {
    const state = lastJob.status === "queued" ? "还在排队" : "还没做完";
    super(
      `《${noteName(lastJob.note_path)}》的分析等了 ${Math.round(timeoutMs / 60000)} 分钟${state}，它还在后端继续跑。`
      + "过一会儿在关系提案面板上点“刷新”看结果。"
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
 * 取任务时出的错是不是“后端暂时连不上”（E4b1）：后端答了 4xx（任务不存在的 404 等）不是，原样报错；连不上、请求超时、
 * 后端答了 5xx 是，轮询时在 errorGraceMs 之内接着取。
 */
export function isTransientPollError(error: unknown): boolean {
  return !(error instanceof KnowledgeStewardApiError && error.status >= 400 && error.status < 500);
}

/**
 * 规则 2：先取一次，之后每隔 intervalMs 取一次；状态或阶段变了就调 onUpdate；done / failed 时返回任务。
 * 累计等了 timeoutMs 还没结束就抛 AnalysisPollTimeoutError（只在取到任务时判断）。
 * 取任务出错（E4b1 起）：任务能活过后端重启，所以后端暂时连不上（isTransientPollError）时不马上放弃，连续失败累计
 * 不到 errorGraceMs 就照常隔 intervalMs 再取，取到了清零；超过了，或者后端答了 4xx，原样抛出去。
 */
export async function pollAnalysisJob(
  api: AnalysisJobApi,
  jobId: string,
  options: PollAnalysisOptions = {}
): Promise<AnalysisJob> {
  const intervalMs = options.intervalMs ?? DEFAULT_POLL_INTERVAL_MS;
  const timeoutMs = options.timeoutMs ?? DEFAULT_POLL_TIMEOUT_MS;
  const errorGraceMs = options.errorGraceMs ?? DEFAULT_POLL_ERROR_GRACE_MS;
  const sleep = options.sleep ?? defaultSleep;
  if (!(intervalMs > 0)) {
    throw new RangeError(`intervalMs must be positive, got ${intervalMs}`);
  }
  if (!(errorGraceMs >= 0)) {
    throw new RangeError(`errorGraceMs must not be negative, got ${errorGraceMs}`);
  }
  let waitedMs = 0;
  let failingMs = 0;
  let lastKey: string | null = null;
  for (;;) {
    let job: AnalysisJob;
    try {
      job = await api.getAnalysisJob(jobId);
    } catch (error) {
      if (!isTransientPollError(error) || failingMs >= errorGraceMs) {
        throw error;
      }
      await sleep(intervalMs);
      waitedMs += intervalMs;
      failingMs += intervalMs;
      continue;
    }
    failingMs = 0;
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
  indexing: "更新库的索引（第一次可能要十几分钟）",
  recalling: "找相关的旧内容",
  judging: "模型判断中",
  // E3b2：有要查证的对时才有这个阶段（提了合并、取代或没把握的，再用只读的方式查一下库）。
  verifying: "核实有风险的判断",
  compiling: "生成提案"
};

/** 失败的 error_code（W6c：拒绝原因的短名、interrupted、exception）。 */
const ERROR_TEXT: Record<string, string> = {
  interrupted: "分析还没做完后端就重启了，请再分析一次",
  exception: "后端出了意外的错误",
  invalid_path: "笔记路径不是有效的库内相对路径",
  absolute_path: "笔记路径不是有效的库内相对路径",
  not_canonical: "笔记路径不是有效的库内相对路径",
  not_markdown: "只能分析 Markdown 笔记",
  vault_missing: "后端的库目录（KS_VAULT_DIR）不存在",
  outside_vault: "这篇笔记不在后端的库目录里（检查 KS_VAULT_DIR）",
  not_found: "后端在它的库目录里找不到这篇笔记（检查 KS_VAULT_DIR）",
  excluded_dir: "这篇笔记在后端跳过的文件夹里",
  chat_not_configured: "后端没有配置强模型（判断关系用的对话模型）",
  embedding_not_configured: "后端没有配置向量模型",
  chat_unavailable: "强模型的服务没连上或拒绝了请求",
  embedding_unavailable: "向量模型的服务没连上或拒绝了请求",
  new_note_unreadable: "这篇笔记读不出来",
  invalid_link_min_confidence: "后端的 KS_RELATION_LINK_MIN_CONFIDENCE 不是 0 到 1 之间的数",
  invalid_link_select: "后端的 KS_RELATION_LINK_SELECT 只能是 on 或 off（空着算 on）",
  invalid_guide: "后端的知识库规范文件读不了，请重新运行 vault_guide.sh approve",
  invalid_verify:
    "后端的查证设置不对：KS_RELATION_VERIFY 只能是 on 或 off（空着算 on），"
    + "KS_RELATION_VERIFY_DEADLINE_S 只能是正数（秒）或 off"
};

/** 失败原因：认得的 error_code 给说明；exception 和没见过的 error_code 带上后端的 error 原文。 */
export function describeAnalysisError(job: AnalysisJob): string {
  const code = job.error_code ?? null;
  const error = job.error ?? null;
  if (code === null) {
    return error ?? "原因不明";
  }
  const known = ERROR_TEXT[code];
  if (known !== undefined && code !== "exception") {
    return known;
  }
  const head = known ?? code;
  return error ? `${head}：${error}` : head;
}

/** 任务现在的状态，一句话。 */
export function describeAnalysisJob(job: AnalysisJob): string {
  const name = noteName(job.note_path);
  const status: AnalysisJobStatus = job.status;
  switch (status) {
    case "queued":
      return `正在分析《${name}》：排队中…`;
    case "running": {
      const phase = job.phase ?? null;
      if (phase === null || phase === "") {
        return `正在分析《${name}》…`;
      }
      return `正在分析《${name}》：${PHASE_TEXT[phase] ?? phase}…`;
    }
    case "done":
    case "failed":
      return summarizeAnalysisJob(job).message;
    default:
      return `《${name}》的分析：${String(status)}`;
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

/**
 * done 的任务里有章节没判时，接在提示后面的话（没有就是空串）。不说出来，用户会以为整篇都分析过了，
 * 那几节里该提的关系就悄悄漏掉；判断失败的再分析一次会重试（已经提过的靠去重不会重复）。
 */
function unjudgedNote(sections: UnjudgedSections): string {
  let note = "";
  if (sections.judgeFailedSections > 0) {
    note += `有 ${sections.judgeFailedSections} 节这次没判成，再分析一次会重试。`;
  }
  if (sections.sectionsOverLimit > 0) {
    note += `有 ${sections.sectionsOverLimit} 节超过每篇上限，没有分析。`;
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
      message: `《${noteName(job.note_path)}》分析失败：${describeAnalysisError(job)}。`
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
  const name = noteName(job.note_path);
  if (proposalId !== null && pendingItems > 0) {
    return {
      kind: "proposals",
      proposalId,
      pendingItems,
      ...unjudged,
      message: `《${name}》分析完成：${pendingItems} 条建议待处理，已打开面板。${note}`
    };
  }
  return {
    kind: "nothing",
    ...unjudged,
    message: `《${name}》分析完成：没有需要处理的内容。${note}`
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
  /** E4b1：“重新分析当前笔记（不用上次的结果）”——提交时带 fresh: true。不为真时提交和以前一样。 */
  fresh?: boolean;
}

export type AnalyzeCommandResult =
  | AnalysisOutcome
  | { kind: "no_note"; message: string }
  | { kind: "submit_error"; message: string }
  | { kind: "timeout"; jobId: string; message: string }
  | { kind: "poll_error"; jobId: string; message: string };

export const NO_NOTE_MESSAGE = `先打开一篇 Markdown 笔记，再运行“${ANALYZE_COMMAND_NAME}”。`;
export const NO_NOTE_MESSAGE_FRESH = `先打开一篇 Markdown 笔记，再运行“${REANALYZE_FRESH_COMMAND_NAME}”。`;

/**
 * 规则 1、3：没有打开的 Markdown 笔记 → 提示并结束；否则提交分析、轮询（排队和每个阶段各提示一次），
 * 结束后按 summarizeAnalysisJob 提示；有待审条目时调 showProposals。每种结局都只 notify 一次结论。
 * E4b1：deps.fresh 为真时提交带 fresh: true，其余完全一样。
 */
export async function runAnalyzeCommand(deps: AnalyzeCommandDeps): Promise<AnalyzeCommandResult> {
  const fresh = deps.fresh === true;
  if (deps.notePath === null) {
    const message = fresh ? NO_NOTE_MESSAGE_FRESH : NO_NOTE_MESSAGE;
    deps.notify(message);
    return { kind: "no_note", message };
  }

  let submitted: AnalysisJob;
  try {
    submitted = fresh
      ? await deps.api.analyzeNote(deps.notePath, { fresh: true })
      : await deps.api.analyzeNote(deps.notePath);
  } catch (error) {
    const message = `没能开始分析《${noteName(deps.notePath)}》：${describeApiError(error)}`;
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
    // E4b1：任务能活过后端重启。连不上（已经等过 errorGraceMs）时告诉用户任务没丢；后端答了 4xx（任务不存在等）时才要再分析。
    const next = isTransientPollError(error)
      ? "后端还在跑的话分析也还在继续；后端停了的话，重新启动后会自己接着做这次分析。过一会儿在关系提案面板上点“刷新”看结果。"
      : "请再分析一次。";
    const message = `等《${noteName(deps.notePath)}》的分析结果时和后端断开了：${describeApiError(error)}。${next}`;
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

/**
 * 接口出错时给用户看的一句话（中文）。后端返回的原话照旧原样显示，前面加“后端的说明：”。
 * 旧面板和别处用的 formatApiErrorMessage（英文）不动。
 */
export function describeApiError(error: unknown): string {
  if (error instanceof KnowledgeStewardApiError) {
    return error.detail
      ? `后端返回了错误（${error.status}）。后端的说明：${error.detail}`
      : `后端返回了错误（${error.status}）`;
  }
  if (error instanceof Error) {
    const timeout = /^Request timed out after (\d+)ms$/.exec(error.message);
    if (timeout) {
      return `请求超时（等了 ${timeout[1]} 毫秒）`;
    }
    if (error instanceof TypeError) {
      return `连不上后端（${error.message}）`;
    }
    return error.message;
  }
  return String(error);
}

function defaultSleep(ms: number): Promise<void> {
  return new Promise((resolve) => {
    globalThis.setTimeout(resolve, ms);
  });
}
