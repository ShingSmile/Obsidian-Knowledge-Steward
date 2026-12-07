// 审批面板预览的入口（W10 A；B 换成新面板的状态，加了自检）。打包后由 preview/dist/index.html 加载，
// 截图和自检的脚本是 scripts/panelPreview.mjs。
//
// 网址参数：scenario=big|ruled|small|links-only、state=<状态>、width=<像素>、theme=dark|light；
// 自检：check=1…6（按 W10 卡 B.5 的编号，场景由自检自己定）或 check=text（第 7 条：这个场景、状态下的可见文字里
// 有没有漏翻的英文）。
// 页面里的面板是真实的 RelationProposalView（从 src/views/RelationProposalView.ts 打包进来），后端状态是真实的
// KnowledgeStewardBackendRuntime（/health 由假客户端回答：ready、接口版本 2），接口客户端是真实客户端的子类
// （fakeBackend.ts）。Obsidian 本身是替身（obsidianShim.ts）。各个状态都靠点真实的按钮、勾真实的勾选框、
// 往真实的输入框里打字走到，不碰面板的私有字段。画完后在 <html> 上写 data-preview-ready="1" 和
// data-preview-height="<整页高度>"；自检的结果写在 data-preview-check（JSON）；出错写 data-preview-error（previewErrors.ts）。

import { createPreviewWorkbench } from "./obsidianShim.ts";
import { KnowledgeStewardBackendRuntime } from "../src/backend/runtime.ts";
import type { KnowledgeStewardSettings } from "../src/settings.ts";
import { RelationProposalView } from "../src/views/RelationProposalView.ts";
import type { Decision, ItemDecision, ProposalItem } from "../src/writeback/relationContracts.ts";
import { splitLinkListMs } from "../src/writeback/reviewModel.ts";
import { PreviewApiClient } from "./fakeBackend.ts";
import {
  FIXTURE_MARKER,
  SCENARIOS,
  type PlannedLink,
  type PreviewScenario,
  type ScenarioId
} from "./fixtures.ts";
import { previewErrors, previewFail, reportPreviewError } from "./previewErrors.ts";

export const PREVIEW_STATES = [
  "list",
  "review",
  "merge-open",
  "supersede-open",
  "links-open",
  "link-detail-open",
  "decided",
  "result"
] as const;
export type PreviewState = (typeof PREVIEW_STATES)[number];

export const CHECKS = ["1", "2", "3", "4", "5", "6", "8", "text"] as const;
type CheckId = (typeof CHECKS)[number];

/** 面板上按钮的文字。按钮靠文字找：面板改了文字，这里跟着改。 */
const LABEL = {
  review: "审阅",
  detail: "详情",
  collapseDetail: "收起"
};
const DECISION_LABEL: Record<Decision, string> = {
  approve: "批准",
  reject: "拒绝",
  skip: "跳过"
};

// ---------------------------------------------------------------- 出错就记下来

window.addEventListener("error", (event) => {
  reportPreviewError(`页面里有未捕获的异常：${event.message}`);
});
window.addEventListener("unhandledrejection", (event) => {
  const reason = event.reason instanceof Error ? event.reason.message : String(event.reason);
  reportPreviewError(`页面里有未处理的 Promise 拒绝：${reason}`);
});
const originalConsoleError = console.error.bind(console);
console.error = (...args: unknown[]) => {
  reportPreviewError(`console.error：${args.map(String).join(" ")}`);
  originalConsoleError(...args);
};
// 兜底：任何真实的网络请求都说明有接口没被假客户端接住。
window.fetch = async (input: RequestInfo | URL): Promise<Response> => {
  return previewFail(`面板发了真实的网络请求（${String(input)}）；预览里所有接口都应该由假客户端接住`);
};

// ---------------------------------------------------------------- 等待、点击、打字

function tick(ms = 5): Promise<void> {
  return new Promise((resolve) => {
    setTimeout(resolve, ms);
  });
}

function checkErrors(): void {
  if (previewErrors().length > 0) {
    throw new Error(previewErrors().join(" | "));
  }
}

/** 等面板安静下来：假后端没有在途请求，并且连续几个宏任务都是这样（面板的后续处理都排在微任务里）。 */
async function settle(client: PreviewApiClient): Promise<void> {
  let quiet = 0;
  for (let round = 0; round < 2000; round += 1) {
    await tick();
    checkErrors();
    quiet = client.busy ? 0 : quiet + 1;
    if (quiet >= 3) {
      return;
    }
  }
  previewFail("面板一直没有安静下来（假后端的请求一直没结束）");
}

function describeTarget(element: HTMLElement): string {
  return (element.textContent ?? "").trim().slice(0, 40) || element.tagName.toLowerCase();
}

/** 像真的鼠标点击那样：按下、聚焦、抬起、click。按钮、勾选框、div role=button 都行。 */
async function press(element: HTMLElement, client: PreviewApiClient): Promise<void> {
  if (!element.isConnected) {
    previewFail(`“${describeTarget(element)}”已经不在页面上了`);
  }
  if ((element instanceof HTMLButtonElement || element instanceof HTMLInputElement) && element.disabled) {
    previewFail(`“${describeTarget(element)}”不可点`);
  }
  if (element.getAttribute("aria-disabled") === "true") {
    previewFail(`“${describeTarget(element)}”不可点（aria-disabled）`);
  }
  const init = { bubbles: true, cancelable: true, composed: true };
  element.dispatchEvent(new PointerEvent("pointerdown", init));
  element.dispatchEvent(new MouseEvent("mousedown", init));
  element.focus();
  element.dispatchEvent(new PointerEvent("pointerup", init));
  element.dispatchEvent(new MouseEvent("mouseup", init));
  element.click();
  await settle(client);
}

/** 像打字那样改输入框：聚焦、改值、发 input 事件。`append` 为 true 时接在原来的内容后面，一个字一个字地打。 */
async function type(
  field: HTMLInputElement | HTMLTextAreaElement,
  text: string,
  client: PreviewApiClient,
  append = false
): Promise<void> {
  if (field.disabled) {
    previewFail("输入框不可编辑");
  }
  field.focus();
  if (!append) {
    field.value = text;
    field.dispatchEvent(new InputEvent("input", { bubbles: true, inputType: "insertText", data: text }));
    await settle(client);
    return;
  }
  for (const char of text) {
    field.value += char;
    field.dispatchEvent(new InputEvent("input", { bubbles: true, inputType: "insertText", data: char }));
    await settle(client);
  }
}

function findButton(root: ParentNode, label: string, where: string): HTMLButtonElement {
  const matches = Array.from(root.querySelectorAll("button")).filter((button) => {
    const text = (button.textContent ?? "").trim();
    return text === label || text === `✓ ${label}`;
  });
  if (matches.length !== 1) {
    return previewFail(`在${where}找到 ${matches.length} 个文字是“${label}”的按钮，应该正好 1 个`);
  }
  return matches[0];
}

function requireElement<T extends Element>(root: ParentNode, selector: string, what: string): T {
  const element = root.querySelector<T>(selector);
  if (!element) {
    return previewFail(`页面上找不到${what}（${selector}）`);
  }
  return element;
}

// ---------------------------------------------------------------- 按状态操作面板

class PanelDriver {
  constructor(
    readonly root: HTMLElement,
    readonly client: PreviewApiClient,
    readonly scenario: PreviewScenario
  ) {}

  pendingItems(): ProposalItem[] {
    return this.scenario.proposal.items
      .filter((item) => item.status === "pending")
      .sort((first, second) => first.ordinal - second.ordinal);
  }

  decideItems(): ProposalItem[] {
    return this.pendingItems().filter((item) => item.relation !== "link");
  }

  linkItems(): ProposalItem[] {
    return this.pendingItems().filter((item) => item.relation === "link");
  }

  item(ordinal: number): ProposalItem {
    const item = this.pendingItems().find((candidate) => candidate.ordinal === ordinal);
    if (!item) {
      return previewFail(`场景 ${this.scenario.id} 里没有序号 ${ordinal} 的待审条目`);
    }
    return item;
  }

  async openReview(): Promise<void> {
    await press(findButton(this.root, LABEL.review, "提案列表里"), this.client);
    const cards = this.root.querySelectorAll(".ks-rel-card").length;
    if (cards !== this.decideItems().length) {
      previewFail(`打开审阅后有 ${cards} 张卡片，要决定的条目是 ${this.decideItems().length} 条`);
    }
  }

  card(ordinal: number): HTMLElement {
    const item = this.item(ordinal);
    return requireElement<HTMLElement>(this.root, `.ks-rel-card[data-item-id="${item.item_id}"]`, `序号 ${ordinal} 的卡片`);
  }

  /** 点开一张卡片：卡头里应该写着它的旧笔记名。 */
  async openCard(ordinal: number): Promise<HTMLElement> {
    const item = this.item(ordinal);
    const oldName = item.old_section.note_path.split("/").pop()?.replace(/\.md$/, "") ?? "";
    const head = requireElement<HTMLElement>(this.card(ordinal), ".ks-rel-card-head", `序号 ${ordinal} 的卡头`);
    if (!(head.textContent ?? "").includes(oldName)) {
      previewFail(`序号 ${ordinal} 的卡头里没有旧笔记名《${oldName}》`);
    }
    if (!this.card(ordinal).classList.contains("is-open")) {
      await press(head, this.client);
    }
    const card = this.card(ordinal);
    if (!card.classList.contains("is-open")) {
      previewFail(`点开序号 ${ordinal} 的卡片后，没有看到它展开`);
    }
    return card;
  }

  async decide(ordinal: number): Promise<void> {
    const plan = this.scenario.decisions[ordinal];
    if (!plan) {
      previewFail(`夹具没有给序号 ${ordinal} 的条目安排决定`);
    }
    const card = await this.openCard(ordinal);
    if (plan.edit !== undefined) {
      const textarea = requireElement<HTMLTextAreaElement>(card, "textarea", `序号 ${ordinal} 的合并稿输入框`);
      await type(textarea, `${textarea.value}\n\n${plan.edit}`, this.client);
    }
    await press(findButton(card, DECISION_LABEL[plan.decision], `序号 ${ordinal} 的卡片里`), this.client);
  }

  async decideAll(): Promise<void> {
    for (const item of this.decideItems()) {
      await this.decide(item.ordinal);
    }
  }

  linksBox(): HTMLElement {
    return requireElement<HTMLElement>(this.root, ".ks-rel-links", "互链清单");
  }

  async expandLinks(): Promise<void> {
    if (!this.linksBox().classList.contains("is-open")) {
      await press(requireElement<HTMLElement>(this.root, ".ks-rel-links-head", "互链清单的头"), this.client);
    }
    if (!this.linksBox().classList.contains("is-open")) {
      previewFail("点了互链清单的头，清单没有展开");
    }
  }

  linkRow(ordinal: number): HTMLElement {
    const item = this.item(ordinal);
    return requireElement<HTMLElement>(this.root, `.ks-rel-link-row[data-item-id="${item.item_id}"]`, `序号 ${ordinal} 的互链`);
  }

  async openLinkDetail(ordinal: number): Promise<HTMLElement> {
    const row = this.linkRow(ordinal);
    if (!row.classList.contains("is-detail-open")) {
      await press(findButton(row, LABEL.detail, `序号 ${ordinal} 的互链那一行`), this.client);
    }
    if (!row.classList.contains("is-detail-open")) {
      previewFail(`点了序号 ${ordinal} 的“详情”，没有展开`);
    }
    return row;
  }

  async checkLink(plan: PlannedLink): Promise<void> {
    if (plan.note !== undefined) {
      const row = await this.openLinkDetail(plan.ordinal);
      const input = requireElement<HTMLInputElement>(row, "input[type=text]", `序号 ${plan.ordinal} 的区别说明输入框`);
      await type(input, plan.note, this.client);
      await press(findButton(row, LABEL.collapseDetail, `序号 ${plan.ordinal} 的互链那一行`), this.client);
    }
    const checkbox = requireElement<HTMLInputElement>(this.linkRow(plan.ordinal), "input[type=checkbox]", `序号 ${plan.ordinal} 的勾选框`);
    if (!checkbox.checked) {
      await press(checkbox, this.client);
    }
    if (!checkbox.checked) {
      previewFail(`点了序号 ${plan.ordinal} 的勾选框，没有勾上`);
    }
  }

  async checkPlannedLinks(): Promise<void> {
    if (this.linkItems().length === 0) {
      return;
    }
    await this.expandLinks();
    for (const plan of this.scenario.checkedLinks) {
      await this.checkLink(plan);
    }
  }

  submitButton(): HTMLButtonElement {
    return requireElement<HTMLButtonElement>(this.root, ".ks-rel-submit-button", "提交按钮");
  }

  async submit(): Promise<void> {
    await press(this.submitButton(), this.client);
  }

  async run(state: PreviewState): Promise<void> {
    if (state === "list") {
      return;
    }
    await this.openReview();
    switch (state) {
      case "review":
        return;
      case "merge-open":
      case "supersede-open": {
        const ordinal = state === "merge-open" ? this.scenario.open.merge : this.scenario.open.supersede;
        if (ordinal === undefined) {
          previewFail(`场景 ${this.scenario.id} 没有安排 ${state}`);
        }
        await this.openCard(ordinal);
        return;
      }
      case "links-open":
        await this.expandLinks();
        return;
      case "link-detail-open": {
        const ordinal = this.scenario.open.link;
        if (ordinal === undefined) {
          previewFail(`场景 ${this.scenario.id} 没有安排 link-detail-open`);
        }
        await this.expandLinks();
        await this.openLinkDetail(ordinal);
        return;
      }
      case "decided":
        await this.decideAll();
        await this.checkPlannedLinks();
        return;
      case "result": {
        await this.decideAll();
        await this.checkPlannedLinks();
        await this.submit();
        const final = this.client.snapshot(this.scenario.proposal.proposal_id);
        if (final.status !== "done" && final.status !== "partial") {
          previewFail(`提交并写完之后提案还是 ${final.status}`);
        }
        return;
      }
    }
  }
}

// ---------------------------------------------------------------- 挂面板

interface Mounted {
  driver: PanelDriver;
  split: HTMLElement;
}

async function mount(scenario: PreviewScenario, width: number): Promise<Mounted> {
  // 和 Obsidian 右侧栏差不多的容器：.workspace-split.mod-right-split > .workspace-leaf > 面板的 containerEl。
  const split = document.createElement("div");
  split.className = "workspace-split mod-right-split";
  split.style.width = `${width}px`;
  const leafEl = document.createElement("div");
  leafEl.className = "workspace-leaf";
  split.appendChild(leafEl);
  document.body.appendChild(split);

  const client = new PreviewApiClient(scenario);
  // settings.ts 会引入 Obsidian 的设置页，这里只按类型写一份（值同 DEFAULT_SETTINGS，不配启动命令）。
  const settings: KnowledgeStewardSettings = {
    backendUrl: "http://127.0.0.1:8787",
    requestTimeoutMs: 5000,
    backendStartCommand: "",
    backendStartWorkingDirectory: "",
    backendStartupTimeoutMs: 15000,
    backendHealthCheckIntervalMs: 1500,
    autoStartBackendOnLoad: false
  };
  const runtime = new KnowledgeStewardBackendRuntime(() => client, () => settings, {
    spawnCommand: () => previewFail("预览里不启动后端进程"),
    sleep: () => previewFail("预览里不等后端启动")
  });

  const workbench = createPreviewWorkbench();
  const view = new RelationProposalView(workbench.leaf, {
    getClient: () => client,
    getBackendRuntime: () => runtime,
    analyzeActiveNote: async () => previewFail("预览里不点“分析当前笔记”")
  });
  // Obsidian 打开面板时做的事：挂上 containerEl、标上视图类型、设为当前面板、调 onOpen。
  view.containerEl.setAttribute("data-type", view.getViewType());
  leafEl.appendChild(view.containerEl);
  workbench.setActiveView(view);
  await view.onOpen();
  await settle(client);
  return { driver: new PanelDriver(view.contentEl, client, scenario), split };
}

// ---------------------------------------------------------------- 自检（W10 卡 B.5）

class CheckLog {
  readonly lines: string[] = [];
  ok = true;

  expect(condition: boolean, message: string): void {
    this.lines.push(`${condition ? "✓" : "✗"} ${message}`);
    if (!condition) {
      this.ok = false;
    }
  }
}

/** 冻住 Date.now：面板计时用它，自检里由 advance 推进，累计的毫秒数就是确定的。 */
function freezeClock(start: number): { now: () => number; advance: (ms: number) => void } {
  let current = start;
  Date.now = () => current;
  return {
    now: () => current,
    advance: (ms: number) => {
      current += ms;
    }
  };
}

function textOf(element: Element | null): string {
  return (element?.textContent ?? "").replace(/\s+/g, " ").trim();
}

function linkIds(scenario: PreviewScenario): Set<string> {
  return new Set(scenario.proposal.items.filter((item) => item.status === "pending" && item.relation === "link").map((item) => item.item_id));
}

function countDecisions(decisions: readonly ItemDecision[], decision: Decision): number {
  return decisions.filter((entry) => entry.decision === decision).length;
}

async function check1(log: CheckLog, width: number): Promise<void> {
  const { driver } = await mount(SCENARIOS.big, width);
  await driver.openReview();
  const root = driver.root;
  const cards = root.querySelectorAll('[data-ks-part="decide"] .ks-rel-card').length;
  log.expect(cards === 3, `“要你决定”里有 3 张卡（实际 ${cards}）`);
  log.expect(textOf(root.querySelector('[data-ks-part="decide"] h4')) === "要你决定（3）", "标题是“要你决定（3）”");
  const links = driver.linksBox();
  log.expect(!links.classList.contains("is-open"), "互链清单默认收起");
  log.expect(links.querySelectorAll(".ks-rel-link-row").length === 0, "收起时清单里一行也不画");
  const head = textOf(root.querySelector(".ks-rel-links-head"));
  log.expect(head.includes("互链建议（26）"), `清单的头写着 26 条（“${head.slice(0, 30)}…”）`);
  const rest = textOf(root.querySelector('[data-ks-part="rest"] summary'));
  log.expect(rest.includes("不用动 14 对") && rest.includes("没法自动改 2 对"), `“不用处理”里是 14 和 2（“${rest}”）`);
}

async function check2(log: CheckLog, width: number): Promise<void> {
  const big = await mount(SCENARIOS.big, width);
  const driver = big.driver;
  await driver.openReview();
  log.expect(driver.submitButton().disabled, "big：一条都没决定时提交按钮不可点");
  const decide = driver.decideItems();
  for (const [index, item] of decide.entries()) {
    await driver.decide(item.ordinal);
    const last = index === decide.length - 1;
    const disabled = driver.submitButton().disabled;
    log.expect(last ? !disabled : disabled, `big：决定了 ${index + 1}/${decide.length} 条，提交按钮${last ? "可点" : "不可点"}`);
  }
  const checked = driver.root.querySelectorAll("input[type=checkbox]:checked").length;
  log.expect(checked === 0, `big：一条互链都没勾（勾了 ${checked} 条）也能提交`);
  big.split.remove();

  const linksOnly = await mount(SCENARIOS["links-only"], width);
  await linksOnly.driver.openReview();
  log.expect(!linksOnly.driver.submitButton().disabled, "links-only：没有要决定的条目时可以直接提交");
}

async function check3(log: CheckLog, width: number): Promise<void> {
  const clock = freezeClock(1_764_640_000_000);
  const scenario = SCENARIOS.big;
  const { driver, split } = await mount(scenario, width);
  await driver.openReview();
  for (const item of driver.decideItems()) {
    await driver.openCard(item.ordinal);
    clock.advance(1000);
    await press(findButton(driver.card(item.ordinal), DECISION_LABEL[scenario.decisions[item.ordinal].decision], "卡片里"), driver.client);
  }
  clock.advance(500);
  await driver.expandLinks();
  const expandedAt = clock.now();
  clock.advance(2345);
  const planned = scenario.checkedLinks.map((plan) => ({ ordinal: plan.ordinal }));
  for (const plan of planned) {
    await driver.checkLink(plan);
    clock.advance(1111);
  }
  const listMs = clock.now() - expandedAt;
  await driver.submit();
  split.remove();

  const request = driver.client.decisionRequests[0];
  log.expect(request !== undefined && driver.client.decisionRequests.length === 1, "假的接口客户端收到 1 次提交");
  if (!request) {
    return;
  }
  const decisions = request.decisions;
  const ids = linkIds(scenario);
  const links = decisions.filter((entry) => ids.has(entry.item_id));
  const cards = decisions.filter((entry) => !ids.has(entry.item_id));
  log.expect(decisions.length === 29, `请求里有 29 条决定（实际 ${decisions.length}）`);
  log.expect(links.length === 26 && countDecisions(links, "approve") === 5, `互链里 5 条 approve（实际 ${countDecisions(links, "approve")}）`);
  log.expect(countDecisions(links, "reject") === 21, `互链里 21 条 reject（实际 ${countDecisions(links, "reject")}）`);
  const checkedIds = new Set(planned.map((plan) => driver.item(plan.ordinal).item_id));
  log.expect(links.every((entry) => (entry.decision === "approve") === checkedIds.has(entry.item_id)), "approve 的正好是勾了的那 5 条");
  const expectedCards = driver.decideItems().map((item) => `${item.item_id}:${scenario.decisions[item.ordinal].decision}`);
  log.expect(
    cards.length === 3 && cards.map((entry) => `${entry.item_id}:${entry.decision}`).join(",") === expectedCards.join(","),
    `另 3 条是卡片上点的决定（${cards.map((entry) => entry.decision).join("、")}）`
  );
  log.expect(cards.every((entry) => entry.decision_ms === 1000), `每张卡片的 decision_ms 是展开到点决定的 1000（实际 ${cards.map((entry) => entry.decision_ms).join("、")}）`);
  const sum = links.reduce((total, entry) => total + (entry.decision_ms ?? 0), 0);
  log.expect(sum === listMs, `互链的 decision_ms 之和 ${sum} = 清单累计的 ${listMs} 毫秒`);
  const expectedSplit = splitLinkListMs(listMs, links.length);
  log.expect(
    links.map((entry) => entry.decision_ms).join(",") === expectedSplit.join(","),
    `按序号平摊：前 ${listMs % links.length} 条 ${Math.floor(listMs / links.length) + 1}，其余 ${Math.floor(listMs / links.length)}`
  );
}

async function check4(log: CheckLog, width: number): Promise<void> {
  const scenario = SCENARIOS.big;
  const { driver, split } = await mount(scenario, width);
  await driver.openReview();
  await driver.decideAll();
  await driver.submit();
  split.remove();
  const request = driver.client.decisionRequests[0];
  log.expect(request !== undefined, "假的接口客户端收到了提交");
  if (!request) {
    return;
  }
  const ids = linkIds(scenario);
  const links = request.decisions.filter((entry) => ids.has(entry.item_id));
  log.expect(request.decisions.length === 29, `请求里仍然每个待审条目一条决定（${request.decisions.length} 条）`);
  log.expect(links.length === 26 && links.every((entry) => entry.decision === "skip"), `26 条互链都是 skip（skip ${countDecisions(links, "skip")} 条）`);
  log.expect(links.every((entry) => entry.decision_ms === 0), "26 条互链的 decision_ms 都是 0");
}

async function check5(log: CheckLog, width: number): Promise<void> {
  const scenario = SCENARIOS.big;
  const { driver } = await mount(scenario, width);
  await driver.openReview();
  const mergeOrdinal = scenario.open.merge ?? previewFail("big 没有安排 merge-open");
  const card = await driver.openCard(mergeOrdinal);
  const textarea = requireElement<HTMLTextAreaElement>(card, "textarea", "合并稿输入框");
  const previewBefore = textOf(card.querySelector(".ks-rel-preview"));
  await type(textarea, "试一试", driver.client, true);
  log.expect(document.activeElement === textarea && textarea.isConnected, "合并稿：一个字一个字打完，焦点还在原来的输入框上");
  const previewAfter = textOf(card.querySelector(".ks-rel-preview"));
  log.expect(previewAfter !== previewBefore && previewAfter.includes("试一试"), "合并稿：“将写入的内容”跟着变了");

  const linkOrdinal = scenario.open.link ?? previewFail("big 没有安排 link-detail-open");
  await driver.expandLinks();
  const row = await driver.openLinkDetail(linkOrdinal);
  const input = requireElement<HTMLInputElement>(row, "input[type=text]", "区别说明输入框");
  const linkBefore = textOf(row.querySelector(".ks-rel-preview"));
  await type(input, "侧重点不同", driver.client, true);
  log.expect(document.activeElement === input && input.isConnected, "区别说明：一个字一个字打完，焦点还在原来的输入框上");
  const linkAfter = textOf(row.querySelector(".ks-rel-preview"));
  log.expect(linkAfter !== linkBefore && linkAfter.includes("—— 侧重点不同"), "区别说明：“将写入的内容”跟着变了");
  log.expect(driver.linksBox().classList.contains("is-open"), "打字之后互链清单仍然展开");
}

async function check6(log: CheckLog, width: number): Promise<void> {
  const scenario = SCENARIOS.big;
  const { driver } = await mount(scenario, width);
  await driver.openReview();
  await driver.expandLinks();
  const links = driver.linkItems();
  const target = links[Math.floor(links.length / 2)];
  const row = driver.linkRow(target.ordinal);
  row.scrollIntoView({ block: "center" });
  await tick(20);
  const scrollBefore = window.scrollY;
  const topBefore = row.getBoundingClientRect().top;
  const checkbox = requireElement<HTMLInputElement>(row, "input[type=checkbox]", "勾选框");
  await press(checkbox, driver.client);
  await tick(20);
  const scrollAfter = window.scrollY;
  const topAfter = row.getBoundingClientRect().top;
  log.expect(scrollBefore > 0, `页面先滚到了中间（滚动位置 ${scrollBefore}）`);
  log.expect(checkbox.checked && checkbox.isConnected, "勾上了，勾选框还是原来那个（没有整块重画）");
  log.expect(driver.linksBox().classList.contains("is-open"), "勾选之后清单仍然展开");
  log.expect(Math.abs(scrollAfter - scrollBefore) <= 2, `页面滚动位置变化 ${Math.abs(scrollAfter - scrollBefore)} 像素（≤ 2）`);
  log.expect(Math.abs(topAfter - topBefore) <= 2, `这一行在屏幕上移动了 ${Math.abs(topAfter - topBefore)} 像素（≤ 2）`);
  log.expect(document.activeElement === checkbox, "焦点还在勾选框上");
  const count = textOf(driver.root.querySelector(".ks-rel-links-head .ks-rel-card-state"));
  log.expect(count === "已勾选 1 条", `清单头上的计数跟着变了（“${count}”）`);
}

/** 白名单：产品名、环境变量名、编号这类本来就是英文的东西，先从文字里去掉。 */
const ENGLISH_WHITELIST: RegExp[] = [
  /%%ks:op_[0-9A-Za-z_]+%%/g,
  /\bop_[0-9a-f]+\b/g,
  /\bKS_[A-Z_]+\b/g,
  /Knowledge Steward/g,
  /Markdown/g
];

/** 夹具里出现过的英文单词（笔记正文、标题、路径、理由都是夹具编的，里面的英文是“内容”，不是界面文字）。 */
/** W13：规则之后整篇再挑一遍——说明框的那一行、清单标题下的说明、条目理由的前缀；取舍失败时那条提示。 */
async function check8(log: CheckLog, width: number): Promise<void> {
  const selected = await mount(SCENARIOS.selected, width);
  await selected.driver.openReview();
  const box = textOf(selected.driver.root.querySelector(".ks-rel-summary"));
  log.expect(
    box.includes("2 对过了规则，整篇再挑一遍时没有留下"),
    `selected：说明框里有“取舍没留 2 对”那一行（“${box.slice(0, 60)}…”）`
  );
  log.expect(box.includes("比较了 47 对内容"), "selected：总数 47 = 提案里 27 条 + 按规则没提的 18 + 取舍没留的 2");
  const desc = textOf(selected.driver.root.querySelector(".ks-rel-links-desc"));
  log.expect(desc.startsWith("每条下面的一句话，是点过去能得到什么"), `selected：清单说明换成了取舍版（“${desc.slice(0, 20)}…”）`);
  log.expect(!box.includes("没能把互链再挑一遍"), "selected：没有失败提示");
  const prefixes = new Set(
    SCENARIOS.selected.proposal.items.filter((item) => item.status === "pending" && item.relation === "link").map((item) => (item.reason ?? "").split("：")[0])
  );
  log.expect(prefixes.has("读这一节时") && prefixes.has("读旧笔记那一节时") && prefixes.size === 2, "selected：互链理由带两种前缀，两个方向都有");

  const failed = await mount(SCENARIOS["select-failed"], width);
  await failed.driver.openReview();
  const failedBox = textOf(failed.driver.root.querySelector(".ks-rel-summary"));
  log.expect(failedBox.includes("这次没能把互链再挑一遍，下面的互链是按规则留下的"), "select-failed：说明框里有失败提示");
  log.expect(!failedBox.includes("整篇再挑一遍时没有留下"), "select-failed：没有“取舍没留”那一行");
  const failedDesc = textOf(failed.driver.root.querySelector(".ks-rel-links-desc"));
  log.expect(failedDesc.startsWith("相关但不重复的内容"), "select-failed：清单说明保持原文");
}

function fixtureWords(scenario: PreviewScenario): Set<string> {
  const source = JSON.stringify([scenario.proposal, scenario.job, scenario.checkedLinks, scenario.decisions]);
  return new Set(source.match(/[A-Za-z]{4,}/g) ?? []);
}

function visibleText(root: HTMLElement): string {
  const parts = [root.innerText];
  for (const element of Array.from(root.querySelectorAll<HTMLElement>("[placeholder], [title], [aria-label]"))) {
    for (const name of ["placeholder", "title", "aria-label"]) {
      const value = element.getAttribute(name);
      if (value) {
        parts.push(value);
      }
    }
  }
  return parts.join("\n");
}

async function checkText(log: CheckLog, scenario: PreviewScenario, state: PreviewState, width: number): Promise<void> {
  const { driver } = await mount(scenario, width);
  await driver.run(state);
  let text = visibleText(driver.root);
  for (const pattern of ENGLISH_WHITELIST) {
    text = text.replace(pattern, " ");
  }
  const allowed = fixtureWords(scenario);
  const leaked = Array.from(new Set(text.match(/[A-Za-z]{4,}/g) ?? [])).filter((word) => !allowed.has(word));
  log.expect(leaked.length === 0, `${scenario.id}/${state}：可见文字里没有漏翻的英文${leaked.length > 0 ? `（发现：${leaked.join("、")}）` : ""}`);
}

async function runCheck(check: CheckId, scenario: PreviewScenario, state: PreviewState, width: number): Promise<CheckLog> {
  const log = new CheckLog();
  switch (check) {
    case "1":
      await check1(log, width);
      break;
    case "2":
      await check2(log, width);
      break;
    case "3":
      await check3(log, width);
      break;
    case "4":
      await check4(log, width);
      break;
    case "5":
      await check5(log, width);
      break;
    case "6":
      await check6(log, width);
      break;
    case "8":
      await check8(log, width);
      break;
    case "text":
      await checkText(log, scenario, state, width);
      break;
  }
  return log;
}

// ---------------------------------------------------------------- 字体检查

/** 没有中文字体时“中”和“文”都画成同一个方框。 */
function cjkFontMissing(): boolean {
  const canvas = document.createElement("canvas");
  canvas.width = 48;
  canvas.height = 32;
  const context = canvas.getContext("2d");
  if (!context) {
    return false;
  }
  const draw = (text: string): string => {
    context.clearRect(0, 0, canvas.width, canvas.height);
    context.font = `24px ${getComputedStyle(document.body).fontFamily}`;
    context.fillStyle = "#000";
    context.fillText(text, 4, 26);
    return Array.from(context.getImageData(0, 0, canvas.width, canvas.height).data).join(",");
  };
  return draw("中") === draw("文");
}

// ---------------------------------------------------------------- 启动

interface Params {
  scenario: PreviewScenario;
  state: PreviewState;
  width: number;
  theme: "dark" | "light";
  check: CheckId | null;
}

function readParams(): Params {
  const params = new URLSearchParams(window.location.search);
  const scenarioId = params.get("scenario") ?? "big";
  const state = params.get("state") ?? "review";
  const width = Number(params.get("width") ?? "400");
  const theme = params.get("theme") ?? "dark";
  const check = params.get("check");
  if (!(scenarioId in SCENARIOS)) {
    previewFail(`没有场景 ${scenarioId}（可选：${Object.keys(SCENARIOS).join("、")}）`);
  }
  if (!(PREVIEW_STATES as readonly string[]).includes(state)) {
    previewFail(`没有状态 ${state}（可选：${PREVIEW_STATES.join("、")}）`);
  }
  if (!Number.isInteger(width) || width < 240 || width > 2000) {
    previewFail(`宽度 ${String(params.get("width"))} 不对（要 240–2000 的整数像素）`);
  }
  if (theme !== "dark" && theme !== "light") {
    previewFail(`主题 ${theme} 不对（dark 或 light）`);
  }
  if (check !== null && !(CHECKS as readonly string[]).includes(check)) {
    previewFail(`没有自检 ${check}（可选：${CHECKS.join("、")}）`);
  }
  return {
    scenario: SCENARIOS[scenarioId as ScenarioId],
    state: state as PreviewState,
    width,
    theme,
    check: check as CheckId | null
  };
}

async function main(): Promise<void> {
  const root = document.documentElement;
  root.setAttribute("data-preview-fixture", FIXTURE_MARKER);
  const { scenario, state, width, theme, check } = readParams();
  document.body.classList.add(theme === "dark" ? "theme-dark" : "theme-light");
  if (cjkFontMissing()) {
    root.setAttribute("data-preview-cjk", "missing");
  }

  if (check !== null) {
    const log = await runCheck(check, scenario, state, width);
    checkErrors();
    root.setAttribute("data-preview-check", JSON.stringify({ ok: log.ok, lines: log.lines }));
    root.setAttribute("data-preview-height", "1");
    root.setAttribute("data-preview-ready", "1");
    return;
  }

  const { driver, split } = await mount(scenario, width);
  await driver.run(state);

  // 鼠标点完按钮后不会留下键盘焦点框；页面滚回顶部，整页截图从头截。
  if (document.activeElement instanceof HTMLElement) {
    document.activeElement.blur();
  }
  window.scrollTo(0, 0);
  await tick(20);
  checkErrors();
  root.setAttribute("data-preview-height", String(Math.ceil(split.getBoundingClientRect().height)));
  root.setAttribute("data-preview-ready", "1");
}

main().catch((error: unknown) => {
  if (previewErrors().length === 0) {
    reportPreviewError(error instanceof Error ? error.message : String(error));
  }
});
