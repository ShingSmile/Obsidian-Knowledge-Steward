import assert from "node:assert/strict";
import test from "node:test";

import { KnowledgeStewardApiError } from "../api/client.ts";
import {
  AnalysisPollTimeoutError,
  NO_NOTE_MESSAGE,
  describeAnalysisJob,
  describeApiError,
  markdownNotePath,
  pollAnalysisJob,
  runAnalyzeCommand,
  summarizeAnalysisJob,
  type AnalyzeNoteApi
} from "./analyzeFlow.ts";
import type { AnalysisJob } from "./relationContracts.ts";

// 任务、笔记路径全是编造的。规则编号指 W7 卡“任务方案”第 3 节。

const NOTE = "收件箱/新笔记.md";
const NAME = "《新笔记》";
const JOB_ID = "job_0123456789ab";

function job(fields: Partial<AnalysisJob>): AnalysisJob {
  return {
    job_id: JOB_ID,
    note_path: NOTE,
    status: "queued",
    phase: null,
    error_code: null,
    error: null,
    proposal_id: null,
    requested_at: "2026-12-02T08:00:00+00:00",
    started_at: null,
    finished_at: null,
    counts: {},
    usage: {
      chat_calls: 0,
      embedding_calls: 0,
      input_tokens: 0,
      cached_input_tokens: 0,
      output_tokens: 0,
      cost: null,
      cost_currency: null,
      unpriced_calls: 0
    },
    model: null,
    prompt_version: null,
    code_version: null,
    ...fields
  };
}

const DONE_WITH_ITEMS = job({
  status: "done",
  proposal_id: "prop_abc",
  counts: { items_pending: 3, items_recorded: 2, items_failed: 1 }
});

/** 按顺序返回脚本里的任务状态；取完以后一直返回最后一个。 */
class ScriptedApi implements AnalyzeNoteApi {
  readonly analyzeCalls: string[] = [];
  readonly getCalls: string[] = [];
  private readonly script: Array<AnalysisJob | Error>;
  private readonly submitted: AnalysisJob | Error;

  constructor(script: Array<AnalysisJob | Error>, submitted: AnalysisJob | Error = job({})) {
    this.script = script;
    this.submitted = submitted;
  }

  async analyzeNote(notePath: string): Promise<AnalysisJob> {
    this.analyzeCalls.push(notePath);
    if (this.submitted instanceof Error) {
      throw this.submitted;
    }
    return this.submitted;
  }

  async getAnalysisJob(jobId: string): Promise<AnalysisJob> {
    this.getCalls.push(jobId);
    const index = Math.min(this.getCalls.length - 1, this.script.length - 1);
    const next = this.script[index];
    if (next instanceof Error) {
      throw next;
    }
    return next;
  }
}

function recordingSleep(): { sleep: (ms: number) => Promise<void>; slept: number[] } {
  const slept: number[] = [];
  return {
    slept,
    sleep: async (ms: number) => {
      slept.push(ms);
    }
  };
}

// ---------------------------------------------------------------- 规则 1

test("3.1 no open Markdown note: notify and stop without calling the backend", async () => {
  assert.equal(markdownNotePath(null), null);
  assert.equal(markdownNotePath({ path: "画布/草图.canvas", extension: "canvas" }), null);
  assert.equal(markdownNotePath({ path: "附件/图.png", extension: "png" }), null);
  assert.equal(markdownNotePath({ path: NOTE, extension: "md" }), NOTE);

  const api = new ScriptedApi([DONE_WITH_ITEMS]);
  const notices: string[] = [];
  let shown = 0;
  const result = await runAnalyzeCommand({
    api,
    notePath: markdownNotePath(null),
    notify: (message) => notices.push(message),
    showProposals: () => {
      shown += 1;
    }
  });
  assert.equal(result.kind, "no_note");
  assert.deepEqual(notices, [NO_NOTE_MESSAGE]);
  assert.deepEqual(api.analyzeCalls, []);
  assert.deepEqual(api.getCalls, []);
  assert.equal(shown, 0);
});

test("3.1 the vault-relative path is submitted, then that job is polled", async () => {
  const { sleep } = recordingSleep();
  const api = new ScriptedApi([job({ status: "running", phase: "judging" }), DONE_WITH_ITEMS]);
  await runAnalyzeCommand({ api, notePath: NOTE, notify: () => {}, showProposals: () => {}, poll: { sleep } });
  assert.deepEqual(api.analyzeCalls, [NOTE]);
  assert.deepEqual(api.getCalls, [JOB_ID, JOB_ID]);
});

// ---------------------------------------------------------------- 规则 2

test("3.2 polls every intervalMs and calls onUpdate only when status or phase changes", async () => {
  const { sleep, slept } = recordingSleep();
  const api = new ScriptedApi([
    job({ status: "queued" }),
    job({ status: "queued" }),
    job({ status: "running", phase: "indexing" }),
    job({ status: "running", phase: "indexing" }),
    job({ status: "running", phase: "judging" }),
    DONE_WITH_ITEMS
  ]);
  const updates: string[] = [];
  const finished = await pollAnalysisJob(api, JOB_ID, {
    intervalMs: 50,
    sleep,
    onUpdate: (update) => updates.push(`${update.status}/${update.phase ?? "-"}`)
  });
  assert.equal(finished, DONE_WITH_ITEMS);
  assert.deepEqual(updates, ["queued/-", "running/indexing", "running/judging", "done/-"]);
  assert.equal(api.getCalls.length, 6);
  assert.deepEqual(slept, [50, 50, 50, 50, 50]);
});

test("3.2 default interval is 2 s; a failed job is returned, not thrown", async () => {
  const { sleep, slept } = recordingSleep();
  const failed = job({ status: "failed", error_code: "interrupted" });
  const api = new ScriptedApi([job({ status: "running" }), failed]);
  assert.equal(await pollAnalysisJob(api, JOB_ID, { sleep }), failed);
  assert.deepEqual(slept, [2000]);
});

test("3.2 gives up after timeoutMs with the last job attached (the job itself keeps running)", async () => {
  const { sleep, slept } = recordingSleep();
  const running = job({ status: "running", phase: "indexing" });
  const api = new ScriptedApi([running]);
  await assert.rejects(
    pollAnalysisJob(api, JOB_ID, { intervalMs: 10, timeoutMs: 30, sleep }),
    (error: unknown) => {
      assert.ok(error instanceof AnalysisPollTimeoutError);
      assert.equal(error.jobId, JOB_ID);
      assert.equal(error.lastJob, running);
      assert.match(error.message, /还在后端继续跑/);
      return true;
    }
  );
  assert.deepEqual(slept, [10, 10, 10]);
  assert.equal(api.getCalls.length, 4);
});

test("3.2 a fetch error stops polling at once and is rethrown (no retry)", async () => {
  const { sleep, slept } = recordingSleep();
  const down = new TypeError("fetch failed");
  const api = new ScriptedApi([job({ status: "running" }), down, DONE_WITH_ITEMS]);
  await assert.rejects(pollAnalysisJob(api, JOB_ID, { intervalMs: 10, sleep }), (error: unknown) => error === down);
  assert.equal(api.getCalls.length, 2);
  assert.deepEqual(slept, [10]);
});

// ---------------------------------------------------------------- 规则 3

test("3.3 pending items: tell how many, then open and refresh the panel", async () => {
  const { sleep } = recordingSleep();
  const api = new ScriptedApi([job({ status: "queued" }), job({ status: "running", phase: "recalling" }), DONE_WITH_ITEMS]);
  const notices: string[] = [];
  let shown = 0;
  const result = await runAnalyzeCommand({
    api,
    notePath: NOTE,
    notify: (message) => notices.push(message),
    showProposals: async () => {
      shown += 1;
    },
    poll: { sleep }
  });
  assert.deepEqual(result, {
    kind: "proposals",
    proposalId: "prop_abc",
    pendingItems: 3,
    judgeFailedSections: 0,
    sectionsOverLimit: 0,
    message: `${NAME}分析完成：3 条建议待处理，已打开面板。`
  });
  assert.deepEqual(notices, [
    `正在分析${NAME}：排队中…`,
    `正在分析${NAME}：找相关的旧内容…`,
    `${NAME}分析完成：3 条建议待处理，已打开面板。`
  ]);
  assert.equal(shown, 1);
});

test("3.3 nothing to review: say so and leave the panel alone", async () => {
  const cases = [
    job({ status: "done", proposal_id: null, counts: { items_deduped: 4 } }),
    // 提案存进去了，但只有“不动”和编译失败的条目。
    job({ status: "done", proposal_id: "prop_quiet", counts: { items_pending: 0, items_recorded: 2 } })
  ];
  for (const finished of cases) {
    const notices: string[] = [];
    let shown = 0;
    const result = await runAnalyzeCommand({
      api: new ScriptedApi([finished]),
      notePath: NOTE,
      notify: (message) => notices.push(message),
      showProposals: () => {
        shown += 1;
      },
      poll: recordingSleep()
    });
    assert.equal(result.kind, "nothing");
    assert.deepEqual(notices, [`${NAME}分析完成：没有需要处理的内容。`]);
    assert.equal(shown, 0);
  }
});

// 有章节没判成 / 超出每篇上限没判（主控 2026-12-02 补）：done 的两种提示后面都要说出来。

const PRODUCED = `${NAME}分析完成：2 条建议待处理，已打开面板。`;
const NOTHING = `${NAME}分析完成：没有需要处理的内容。`;
const FAILED_1 = "有 1 节这次没判成，再分析一次会重试。";
const FAILED_3 = "有 3 节这次没判成，再分析一次会重试。";
const OVER_1 = "有 1 节超过每篇上限，没有分析。";
const OVER_4 = "有 4 节超过每篇上限，没有分析。";

function finished(counts: Record<string, number>, proposalId: string | null) {
  return summarizeAnalysisJob(job({ status: "done", proposal_id: proposalId, counts }));
}

test("3.3 judge-failed sections are reported after the pending-items message", () => {
  const one = finished({ items_pending: 2, judge_failed_sections: 1, sections_over_limit: 0 }, "prop_abc");
  assert.equal(one.kind, "proposals");
  assert.equal(one.message, PRODUCED + FAILED_1);
  const three = finished({ items_pending: 2, judge_failed_sections: 3 }, "prop_abc");
  assert.equal(three.message, PRODUCED + FAILED_3);
  assert.ok(three.kind === "proposals" && three.judgeFailedSections === 3 && three.sectionsOverLimit === 0);
});

test("3.3 over-limit sections are reported after the nothing-new message", () => {
  const one = finished({ items_pending: 0, sections_over_limit: 1 }, "prop_quiet");
  assert.equal(one.kind, "nothing");
  assert.equal(one.message, NOTHING + OVER_1);
  const four = finished({ sections_over_limit: 4, judge_failed_sections: 0 }, null);
  assert.equal(four.message, NOTHING + OVER_4);
  assert.ok(four.kind === "nothing" && four.sectionsOverLimit === 4 && four.judgeFailedSections === 0);
});

test("3.3 both counts above 0: both sentences, failed first, for either outcome", () => {
  const counts = { judge_failed_sections: 3, sections_over_limit: 1 };
  assert.equal(finished({ ...counts, items_pending: 2 }, "prop_abc").message, PRODUCED + FAILED_3 + OVER_1);
  assert.equal(finished(counts, null).message, NOTHING + FAILED_3 + OVER_1);
});

test("3.3 both counts 0, missing or not numbers: the message is unchanged", () => {
  const zero = { judge_failed_sections: 0, sections_over_limit: 0 };
  assert.equal(finished({ ...zero, items_pending: 2 }, "prop_abc").message, PRODUCED);
  assert.equal(finished(zero, null).message, NOTHING);
  assert.equal(finished({ items_pending: 2 }, "prop_abc").message, PRODUCED);
  assert.equal(finished({}, null).message, NOTHING);
  // 后端给了不是数字的值（契约之外）：按 0。
  const odd = JSON.parse('{"items_pending": 2, "judge_failed_sections": "2", "sections_over_limit": null}') as Record<string, number>;
  const outcome = finished(odd, "prop_abc");
  assert.equal(outcome.message, PRODUCED);
  assert.ok(outcome.kind === "proposals" && outcome.judgeFailedSections === 0 && outcome.sectionsOverLimit === 0);
});

test("3.3 the command's final notice carries the unjudged-sections sentence", async () => {
  const notices: string[] = [];
  const result = await runAnalyzeCommand({
    api: new ScriptedApi([
      job({ status: "done", proposal_id: "prop_abc", counts: { items_pending: 2, judge_failed_sections: 1 } })
    ]),
    notePath: NOTE,
    notify: (message) => notices.push(message),
    showProposals: () => {},
    poll: recordingSleep()
  });
  assert.equal(result.kind, "proposals");
  assert.deepEqual(notices, [PRODUCED + FAILED_1]);
});

test("3.3 failure: explain the error_code; exception and unknown codes carry the backend text", () => {
  const message = (fields: Partial<AnalysisJob>) => summarizeAnalysisJob(job({ status: "failed", ...fields })).message;
  assert.equal(
    message({ error_code: "interrupted" }),
    `${NAME}分析失败：分析还没做完后端就重启了，请再分析一次。`
  );
  assert.equal(
    message({ error_code: "not_found" }),
    `${NAME}分析失败：后端在它的库目录里找不到这篇笔记（检查 KS_VAULT_DIR）。`
  );
  assert.equal(
    message({ error_code: "exception", error: "RuntimeError: boom" }),
    `${NAME}分析失败：后端出了意外的错误：RuntimeError: boom。`
  );
  assert.equal(message({ error_code: "brand_new", error: null }), `${NAME}分析失败：brand_new。`);
  assert.equal(message({ error_code: null, error: null }), `${NAME}分析失败：原因不明。`);
  assert.deepEqual(summarizeAnalysisJob(job({ status: "failed", error_code: "not_markdown" })).kind, "failed");
  assert.throws(() => summarizeAnalysisJob(job({ status: "running" })), /not finished/);
});

test("3.3 the command reports a failed job once and does not open the panel", async () => {
  const notices: string[] = [];
  let shown = 0;
  const result = await runAnalyzeCommand({
    api: new ScriptedApi([job({ status: "running", phase: "indexing" }), job({ status: "failed", error_code: "chat_not_configured" })]),
    notePath: NOTE,
    notify: (message) => notices.push(message),
    showProposals: () => {
      shown += 1;
    },
    poll: recordingSleep()
  });
  assert.equal(result.kind, "failed");
  assert.deepEqual(notices, [
    `正在分析${NAME}：更新库的索引（第一次可能要十几分钟）…`,
    `${NAME}分析失败：后端没有配置强模型（判断关系用的对话模型）。`
  ]);
  assert.equal(shown, 0);
});

test("3.3 submit error, poll error and timeout each end with one message", async () => {
  const submitNotices: string[] = [];
  const submit = await runAnalyzeCommand({
    api: new ScriptedApi([], new KnowledgeStewardApiError(404, "Not Found")),
    notePath: NOTE,
    notify: (message) => submitNotices.push(message),
    showProposals: () => {}
  });
  assert.equal(submit.kind, "submit_error");
  assert.deepEqual(submitNotices, [`没能开始分析${NAME}：后端返回了错误（404）。后端的说明：Not Found`]);

  const pollNotices: string[] = [];
  const lost = await runAnalyzeCommand({
    api: new ScriptedApi([new TypeError("fetch failed")]),
    notePath: NOTE,
    notify: (message) => pollNotices.push(message),
    showProposals: () => {}
  });
  assert.equal(lost.kind, "poll_error");
  assert.equal(pollNotices.length, 1);
  assert.match(pollNotices[0], /^等《新笔记》的分析结果时和后端断开了.*fetch failed/);

  const slowNotices: string[] = [];
  const { sleep } = recordingSleep();
  const slow = await runAnalyzeCommand({
    api: new ScriptedApi([job({ status: "running", phase: "indexing" })]),
    notePath: NOTE,
    notify: (message) => slowNotices.push(message),
    showProposals: () => {},
    poll: { intervalMs: 1000, timeoutMs: 3000, sleep }
  });
  assert.equal(slow.kind, "timeout");
  assert.equal(slowNotices.length, 2);
  assert.match(slowNotices[1], /过一会儿在关系提案面板上点“刷新”/);
});

test("3.3 job descriptions for queued, running phases and unknown phases", () => {
  assert.equal(describeAnalysisJob(job({ status: "queued" })), `正在分析${NAME}：排队中…`);
  assert.equal(describeAnalysisJob(job({ status: "running" })), `正在分析${NAME}…`);
  assert.equal(describeAnalysisJob(job({ status: "running", phase: "compiling" })), `正在分析${NAME}：生成提案…`);
  assert.equal(describeAnalysisJob(job({ status: "running", phase: "verifying" })), `正在分析${NAME}：核实有风险的判断…`);
  assert.equal(describeAnalysisJob(job({ status: "running", phase: "warming_up" })), `正在分析${NAME}：warming_up…`);
  assert.equal(describeAnalysisJob(DONE_WITH_ITEMS), `${NAME}分析完成：3 条建议待处理，已打开面板。`);
});

// ---------------------------------------------------------------- 规则 4

test("3.4 repeated triggers for one note are not de-duplicated in the plugin", async () => {
  // 后端对同一篇笔记返回同一个任务；插件照常提交、照常各自轮询。
  const api = new ScriptedApi([job({ status: "running", phase: "judging" }), DONE_WITH_ITEMS]);
  let shown = 0;
  const run = () => runAnalyzeCommand({
    api,
    notePath: NOTE,
    notify: () => {},
    showProposals: () => {
      shown += 1;
    },
    poll: recordingSleep()
  });
  const [first, second] = await Promise.all([run(), run()]);
  assert.deepEqual(api.analyzeCalls, [NOTE, NOTE]);
  assert.equal(first.kind, "proposals");
  assert.equal(second.kind, "proposals");
  assert.equal(shown, 2);
});

// ---------------------------------------------------------------- W10 B.3：中文提示的补充

test("B.3 failure reasons in Chinese, including the link confidence setting (W11)", () => {
  const message = (fields: Partial<AnalysisJob>) => summarizeAnalysisJob(job({ status: "failed", ...fields })).message;
  assert.equal(message({ error_code: "vault_missing" }), `${NAME}分析失败：后端的库目录（KS_VAULT_DIR）不存在。`);
  assert.equal(message({ error_code: "chat_unavailable" }), `${NAME}分析失败：强模型的服务没连上或拒绝了请求。`);
  assert.equal(message({ error_code: "embedding_unavailable" }), `${NAME}分析失败：向量模型的服务没连上或拒绝了请求。`);
  assert.equal(
    message({ error_code: "invalid_link_min_confidence" }),
    `${NAME}分析失败：后端的 KS_RELATION_LINK_MIN_CONFIDENCE 不是 0 到 1 之间的数。`
  );
  assert.equal(
    message({ error_code: "invalid_link_select" }),
    `${NAME}分析失败：后端的 KS_RELATION_LINK_SELECT 只能是 on 或 off（空着算 on）。`
  );
  assert.equal(message({ error_code: null, error: "磁盘满了" }), `${NAME}分析失败：磁盘满了。`);
});

test("E3b2 the verifying phase and the two new failure reasons", async () => {
  const message = (fields: Partial<AnalysisJob>) => summarizeAnalysisJob(job({ status: "failed", ...fields })).message;
  assert.equal(
    message({ error_code: "invalid_guide", error: null }),
    `${NAME}分析失败：后端的知识库规范文件读不了，请重新运行 vault_guide.sh approve。`
  );
  assert.equal(
    message({ error_code: "invalid_verify", error: null }),
    `${NAME}分析失败：后端的查证设置不对：KS_RELATION_VERIFY 只能是 on 或 off（空着算 on），`
      + "KS_RELATION_VERIFY_DEADLINE_S 只能是正数（秒）或 off。"
  );
  // 轮询时阶段从 judging 换到 verifying 再到 compiling，各提示一次。
  const updates: string[] = [];
  const api = new ScriptedApi([
    job({ status: "running", phase: "judging" }),
    job({ status: "running", phase: "verifying" }),
    job({ status: "running", phase: "verifying" }),
    job({ status: "running", phase: "compiling" }),
    DONE_WITH_ITEMS
  ]);
  await pollAnalysisJob(api, JOB_ID, {
    sleep: recordingSleep().sleep,
    onUpdate: (update) => updates.push(describeAnalysisJob(update))
  });
  assert.deepEqual(updates.slice(0, 3), [
    `正在分析${NAME}：模型判断中…`,
    `正在分析${NAME}：核实有风险的判断…`,
    `正在分析${NAME}：生成提案…`
  ]);
  assert.equal(updates.length, 4); // 两次 verifying 只提示一次，最后一次是完成
});

test("B.3 API errors in Chinese: the backend's own words follow “后端的说明：”", () => {
  assert.equal(describeApiError(new KnowledgeStewardApiError(400, "draft contains a marker")), "后端返回了错误（400）。后端的说明：draft contains a marker");
  assert.equal(describeApiError(new KnowledgeStewardApiError(502)), "后端返回了错误（502）");
  assert.equal(describeApiError(new Error("Request timed out after 5000ms")), "请求超时（等了 5000 毫秒）");
  assert.equal(describeApiError(new TypeError("Failed to fetch")), "连不上后端（Failed to fetch）");
  assert.equal(describeApiError(new Error("别的错误")), "别的错误");
  assert.equal(describeApiError("字符串"), "字符串");
});
