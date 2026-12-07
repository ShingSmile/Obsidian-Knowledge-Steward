import { ItemView, WorkspaceLeaf } from "obsidian";

import type { KnowledgeStewardApiClient } from "../api/client";
import type {
  BackendRuntimeSnapshot,
  BackendRuntimeStatus,
  KnowledgeStewardBackendRuntime
} from "../backend/runtime";
import { describeApiError } from "../writeback/analyzeFlow";
import { RELATION_API_VERSION, runProposalSteps, type ProposalRunSummary } from "../writeback/proposalRunner";
import type {
  Decision,
  ItemEvidence,
  NoteRole,
  ProposalDecisionResponse,
  ProposalItem,
  RelationProposal,
  RelationProposalStatus,
  SectionSnapshot
} from "../writeback/relationContracts";
import {
  activate,
  activateLinkList,
  afterSubmitText,
  analysisCountLines,
  analysisResultLines,
  linksNotSelected,
  linksWereSelected,
  approvalEffect,
  buildDecisionRequest,
  collapseItem,
  collapseLinkList,
  compileFailureLines,
  countReviewItems,
  createReviewSession,
  describeProposalOutcome,
  draftInputText,
  headingTrail,
  isDraftEdited,
  itemHeadline,
  linksFilteredByRules,
  missingText,
  noteFolder,
  noteName,
  outcomeCountsText,
  pause,
  previewOps,
  progressText,
  relationLabel,
  resume,
  sectionName,
  setDecision,
  setDraft,
  setLinkSelected,
  subheadingNote,
  summarizeOutcome,
  summarizeSession,
  type OutcomeLine,
  type OutcomeSummary,
  type ReviewItem,
  type ReviewSession
} from "../writeback/reviewModel";

// 关系提案的审批面板（W7；W10 卡 B.2 重做）。只负责画界面和转发事件：计时、预览、拼请求、状态说明、汇总都在
// writeback/reviewModel.ts，分析的轮询在 writeback/analyzeFlow.ts（由 main.ts 的命令调）。
// 合并、取代一条一张卡，逐条批准 / 拒绝 / 跳过；互链是一个清单，默认不写，勾了才写。
// 任何一处写入都是用户对那一条点出来的：没有“全部批准”“全选”，默认值只在“不写”这一侧，没有自动提交。
// 界面文字是中文；后端返回的原话原样显示（前面加“后端的说明：”）。

export const RELATION_PROPOSAL_VIEW_TYPE = "knowledge-steward-relation-proposals";

export interface RelationProposalViewDeps {
  getClient: () => KnowledgeStewardApiClient;
  getBackendRuntime: () => KnowledgeStewardBackendRuntime;
  /** “分析当前笔记”按钮：和命令走同一个流程（main.ts）。 */
  analyzeActiveNote: () => Promise<void>;
}

interface ResultState {
  proposalId: string;
  newNotePath: string;
  proposalStatus: RelationProposalStatus;
  outcome: OutcomeSummary;
  error: string | null;
}

/** 正在审的提案对应的分析任务计数（取不到就是 null，不显示那几行）。 */
interface JobCounts {
  proposalId: string;
  counts: Readonly<Record<string, unknown>>;
}

/** 一条互链在清单里的几个元素：勾选、展开详情时就地改，不整块重画（不丢焦点、不跳）。 */
interface LinkRowRefs {
  row: HTMLElement;
  slot: HTMLElement;
  button: HTMLButtonElement;
}

const DECISION_OPTIONS: ReadonlyArray<{ decision: Decision; label: string }> = [
  { decision: "approve", label: "批准" },
  { decision: "reject", label: "拒绝" },
  { decision: "skip", label: "跳过" }
];

const MARKER_PATTERN = /%%ks:op_[0-9A-Za-z_]+%%/g;
const MARKER_NOTE = "行尾的 %%ks:op_…%% 是防止重复写入的编号，阅读模式下看不到。";

export class RelationProposalView extends ItemView {
  private readonly deps: RelationProposalViewDeps;
  private backend: BackendRuntimeSnapshot;
  private backendKey: string;
  private unsubscribeBackendRuntime: (() => void) | null = null;
  private proposals: RelationProposal[] = [];
  private listError: string | null = null;
  private loadingList = false;
  /** 正在提交或写入时的说明；不为空时所有会改状态的按钮都不可点。 */
  private busy: string | null = null;
  private session: ReviewSession | null = null;
  private jobCounts: JobCounts | null = null;
  /** 互链清单标题下的说明；任务计数晚到时就地换文字。 */
  private linksDescEl: HTMLElement | null = null;
  private submitError: string | null = null;
  private result: ResultState | null = null;
  /** 正展开详情的互链（同一时刻只展开一条）。 */
  private openLinkDetailId: string | null = null;
  /** “不用处理”区块展开着没有。 */
  private restOpen = false;
  /** 写入结果里“写入成功的”列表展开着没有。 */
  private writtenOpen = false;
  /** 刚点开的卡片：重画后把它滚进视野（别的卡片收起后它的位置会变）。 */
  private scrollToItemId: string | null = null;
  private pendingScrollTarget: HTMLElement | null = null;
  /** 重画后把焦点还给哪个可点区域（data-ks-focus）：用键盘展开、收起时焦点不丢。 */
  private focusKey: string | null = null;
  // 本次画出来的、要就地更新的元素。
  private summaryBox: HTMLElement | null = null;
  private submitBox: HTMLElement | null = null;
  private selectedCountEl: HTMLElement | null = null;
  private uncheckedNoteEl: HTMLElement | null = null;
  private linkRows = new Map<string, LinkRowRefs>();

  constructor(leaf: WorkspaceLeaf, deps: RelationProposalViewDeps) {
    super(leaf);
    this.deps = deps;
    this.backend = deps.getBackendRuntime().getSnapshot();
    this.backendKey = snapshotKey(this.backend);
  }

  getViewType(): string {
    return RELATION_PROPOSAL_VIEW_TYPE;
  }

  getDisplayText(): string {
    return "关系提案";
  }

  async onOpen(): Promise<void> {
    this.unsubscribeBackendRuntime = this.deps.getBackendRuntime().subscribe((snapshot) => {
      this.backend = snapshot;
      // 只在状态或接口版本变了时重画：重画会让正在打字的稿子框失去焦点。
      const key = snapshotKey(snapshot);
      if (key !== this.backendKey) {
        this.backendKey = key;
        this.render();
      }
    });
    // 计时的接线：窗口失焦、面板不是当前面板、页面不可见 → pause；回来 → resume。
    this.registerDomEvent(window, "blur", () => this.syncClock());
    this.registerDomEvent(window, "focus", () => this.syncClock());
    this.registerDomEvent(document, "visibilitychange", () => this.syncClock());
    this.registerEvent(this.app.workspace.on("active-leaf-change", () => this.syncClock()));
    this.render();
    await this.refresh();
  }

  async onClose(): Promise<void> {
    if (this.session) {
      pause(this.session, Date.now());
    }
    this.unsubscribeBackendRuntime?.();
    this.unsubscribeBackendRuntime = null;
  }

  /** 重新探测后端、重新取没做完的提案（“刷新”按钮；分析出了待审条目后 main.ts 也调它）。 */
  async refresh(): Promise<void> {
    await this.deps.getBackendRuntime().refreshStatus();
    await this.refreshList();
  }

  // ---------------------------------------------------------------- 数据

  private relationAvailable(): boolean {
    return availabilityMessage(this.backend) === null;
  }

  private async refreshList(): Promise<void> {
    if (this.loadingList) {
      return;
    }
    if (!this.relationAvailable()) {
      this.render();
      return;
    }
    this.loadingList = true;
    this.render();
    try {
      const client = this.deps.getClient();
      const [executing, pending] = await Promise.all([
        client.listRelationProposals("executing"),
        client.listRelationProposals("pending")
      ]);
      this.proposals = [...executing.proposals, ...pending.proposals];
      this.listError = null;
    } catch (error) {
      this.listError = `没能取到关系提案：${describeApiError(error)}`;
    } finally {
      this.loadingList = false;
      this.render();
    }
  }

  /** 本地先改一下列表里这份提案的状态（刷新失败时“继续写入”也还在）；终态的从列表拿掉。 */
  private patchListedStatus(proposalId: string, status: RelationProposalStatus): void {
    if (status === "pending" || status === "executing") {
      this.proposals = this.proposals.map((proposal) => (
        proposal.proposal_id === proposalId ? { ...proposal, status } : proposal
      ));
    } else {
      this.proposals = this.proposals.filter((proposal) => proposal.proposal_id !== proposalId);
    }
  }

  /**
   * 再读一次这份提案的分析任务（analysis_run_id 就是任务号），给“这次分析的结果”补几行计数。
   * 取不到（旧数据、接口报错）就不显示那几行，不报错、不挡审阅。到了只重画说明框，不打断正在做的事。
   */
  private async loadJobCounts(proposal: RelationProposal): Promise<void> {
    const runId = proposal.analysis_run_id ?? null;
    if (runId === null || runId === "") {
      return;
    }
    try {
      const job = await this.deps.getClient().getAnalysisJob(runId);
      const proposalId = job.proposal_id ?? null;
      if (proposalId !== null && proposalId !== proposal.proposal_id) {
        return;
      }
      const session = this.session;
      if (!session || session.proposal.proposal_id !== proposal.proposal_id) {
        return;
      }
      this.jobCounts = { proposalId: proposal.proposal_id, counts: job.counts ?? {} };
      if (this.summaryBox?.isConnected) {
        this.renderSummaryBox(this.summaryBox, session);
      }
      if (this.linksDescEl?.isConnected) {
        this.linksDescEl.textContent = this.linkListDesc(session);
      }
    } catch {
      // 取不到任务就不显示任务的计数。
    }
  }

  // ---------------------------------------------------------------- 事件

  private syncClock(): void {
    const session = this.session;
    if (!session) {
      return;
    }
    const looking = (
      document.visibilityState === "visible"
      && document.hasFocus()
      && this.app.workspace.getActiveViewOfType(RelationProposalView) === this
    );
    if (looking) {
      resume(session, Date.now());
    } else {
      pause(session, Date.now());
    }
  }

  private openReview(proposal: RelationProposal): void {
    if (this.busy !== null) {
      return;
    }
    if (this.session) {
      pause(this.session, Date.now());
    }
    this.session = createReviewSession(proposal);
    this.jobCounts = null;
    this.submitError = null;
    this.result = null;
    this.openLinkDetailId = null;
    this.restOpen = false;
    this.render();
    void this.loadJobCounts(proposal);
  }

  private closeReview(): void {
    if (this.session) {
      pause(this.session, Date.now());
    }
    this.session = null;
    this.jobCounts = null;
    this.submitError = null;
    this.openLinkDetailId = null;
    this.render();
  }

  /** 点卡头：收起的就展开（开始给它计时，收起别的卡片和互链清单）；展开的就收起（停表）。 */
  private toggleCard(itemId: string): void {
    const session = this.session;
    if (!session || this.busy !== null) {
      return;
    }
    if (session.activeItemId === itemId) {
      collapseItem(session, itemId, Date.now());
    } else {
      activate(session, itemId, Date.now());
      this.scrollToItemId = itemId;
      this.openLinkDetailId = null;
    }
    this.focusKey = `card:${itemId}`;
    this.render();
  }

  /** 在展开的卡片里点或聚焦。不重画：重画会把正要点下去的按钮换掉，点击就丢了。 */
  private activateItem(itemId: string): void {
    if (this.session && this.session.activeItemId === itemId) {
      activate(this.session, itemId, Date.now());
    }
  }

  /** 点互链清单的头：展开（开始给清单计时，收起卡片）或收起（停表）。 */
  private toggleLinkList(): void {
    const session = this.session;
    if (!session || this.busy !== null) {
      return;
    }
    if (session.linkListActive) {
      collapseLinkList(session, Date.now());
      this.openLinkDetailId = null;
    } else {
      activateLinkList(session, Date.now());
    }
    this.focusKey = "links";
    this.render();
  }

  /** 在展开的清单里点或聚焦：接着给清单计时。不重画。 */
  private touchLinkList(): void {
    if (this.session && this.session.linkListActive) {
      activateLinkList(this.session, Date.now());
    }
  }

  private decide(itemId: string, decision: Decision | null): void {
    if (!this.session || this.busy !== null) {
      return;
    }
    setDecision(this.session, itemId, decision, Date.now());
    this.submitError = null;
    this.render();
  }

  /** 勾或不勾一条互链：只改计数和提交区，不重画清单（清单不收起、不跳、勾选框不丢焦点）。 */
  private toggleLink(itemId: string, selected: boolean): void {
    const session = this.session;
    if (!session || this.busy !== null) {
      return;
    }
    setLinkSelected(session, itemId, selected);
    this.submitError = null;
    this.updateLinkCounters(session);
    if (this.submitBox?.isConnected) {
      this.renderSubmitBox(this.submitBox, session);
    }
  }

  /** 展开或收起一条互链的详情（同一时刻只展开一条）。点的那一行在屏幕上的位置不变。 */
  private toggleLinkDetail(itemId: string): void {
    const session = this.session;
    const refs = this.linkRows.get(itemId);
    if (!session || !refs) {
      return;
    }
    const entry = session.linkItems.find((candidate) => candidate.item.item_id === itemId);
    if (!entry) {
      return;
    }
    const before = refs.row.getBoundingClientRect().top;
    const previous = this.openLinkDetailId;
    if (previous !== null) {
      const previousRefs = this.linkRows.get(previous);
      if (previousRefs) {
        previousRefs.slot.empty();
        previousRefs.row.classList.remove("is-detail-open");
        previousRefs.button.textContent = "详情";
        previousRefs.button.setAttribute("aria-expanded", "false");
      }
    }
    if (previous === itemId) {
      this.openLinkDetailId = null;
    } else {
      this.openLinkDetailId = itemId;
      refs.row.classList.add("is-detail-open");
      refs.button.textContent = "收起";
      refs.button.setAttribute("aria-expanded", "true");
      this.renderLinkDetail(refs.slot, session, entry);
    }
    const scroller = this.contentEl;
    const shift = refs.row.getBoundingClientRect().top - before;
    if (shift !== 0 && scroller.scrollHeight > scroller.clientHeight) {
      scroller.scrollTop += shift;
    }
  }

  private async submit(): Promise<void> {
    const session = this.session;
    if (!session || this.busy !== null) {
      return;
    }
    // buildDecisionRequest 只取累计的时间：先停表，正在计的那一段才算进去。
    pause(session, Date.now());
    const built = buildDecisionRequest(session);
    if (!built.ok) {
      this.submitError = `还有 ${built.missing.length} 条没决定。`;
      this.render();
      return;
    }

    const proposal = session.proposal;
    this.busy = "正在提交这次的决定…";
    this.submitError = null;
    this.render();
    let response: ProposalDecisionResponse;
    try {
      response = await this.deps.getClient().submitRelationDecision(proposal.proposal_id, built.request);
    } catch (error) {
      // 后端的原话；本地的选择和稿子都留着。
      this.busy = null;
      this.submitError = `提交没成功。${describeApiError(error)}`;
      this.render();
      return;
    }

    this.session = null;
    this.jobCounts = null;
    this.openLinkDetailId = null;
    this.writtenOpen = false;
    this.patchListedStatus(proposal.proposal_id, response.proposal_status);
    this.result = {
      proposalId: proposal.proposal_id,
      newNotePath: proposal.new_note_path,
      proposalStatus: response.proposal_status,
      outcome: summarizeOutcome(proposal, response.items),
      error: null
    };
    if (response.proposal_status === "executing") {
      await this.runSteps(proposal);
      return;
    }
    this.busy = null;
    this.render();
    await this.refreshList();
  }

  /** 提交后提案是 executing，或列表里的“继续写入”：跑执行循环，做完再取一次提案显示最终结果。 */
  private async runSteps(proposal: RelationProposal): Promise<void> {
    const proposalId = proposal.proposal_id;
    const result: ResultState = this.result?.proposalId === proposalId
      ? this.result
      : {
        proposalId,
        newNotePath: proposal.new_note_path,
        proposalStatus: proposal.status,
        outcome: summarizeOutcome(proposal),
        error: null
      };
    result.error = null;
    this.result = result;
    this.busy = "正在把批准的改动写进笔记…";
    this.render();

    const client = this.deps.getClient();
    let summary: ProposalRunSummary | null = null;
    try {
      summary = await runProposalSteps(this.app, client, proposalId);
    } catch (error) {
      result.error = (
        `写入中断了：${describeApiError(error)}。这份提案还留在列表里，点“继续写入”可以接着写。`
      );
    }

    if (summary !== null) {
      result.proposalStatus = summary.proposal_status;
      this.patchListedStatus(proposalId, summary.proposal_status);
      try {
        const { proposals } = await client.listRelationProposals(summary.proposal_status);
        const final = proposals.find((candidate) => candidate.proposal_id === proposalId);
        if (final) {
          result.outcome = summarizeOutcome(final);
        } else {
          result.error = "写完了，但没找到这份提案的最终状态。请点“刷新”。";
        }
      } catch (error) {
        result.error = `写完了，但没取到最终状态：${describeApiError(error)}`;
      }
    }

    this.busy = null;
    this.render();
    await this.refreshList();
  }

  // ---------------------------------------------------------------- 画

  private render(): void {
    const { contentEl } = this;
    const scrollTop = contentEl.scrollTop;
    contentEl.empty();
    contentEl.addClass("knowledge-steward-view", "ks-relation-view");
    this.summaryBox = null;
    this.submitBox = null;
    this.selectedCountEl = null;
    this.linksDescEl = null;
    this.uncheckedNoteEl = null;
    this.linkRows = new Map();

    const blocked = availabilityMessage(this.backend);
    this.renderHeader(contentEl, blocked);
    if (blocked === null) {
      if (this.busy !== null) {
        contentEl.createDiv({ cls: "ks-rel-callout ks-rel-callout-busy", text: this.busy });
      }
      this.renderResult(contentEl);
      this.renderProposalList(contentEl);
      this.renderReview(contentEl);
    }
    // 重画不跳回顶部（点完一条的决定还停在原处）；刚点开的卡片滚进视野；焦点还给刚点的可点区域。
    contentEl.scrollTop = scrollTop;
    this.pendingScrollTarget?.scrollIntoView({ block: "nearest" });
    this.pendingScrollTarget = null;
    if (this.focusKey !== null) {
      const target = Array.from(contentEl.querySelectorAll<HTMLElement>("[data-ks-focus]"))
        .find((element) => element.getAttribute("data-ks-focus") === this.focusKey);
      this.focusKey = null;
      target?.focus({ preventScroll: true });
    }
  }

  private renderHeader(container: HTMLElement, blocked: string | null): void {
    const header = container.createDiv({ cls: "ks-rel-header" });
    header.createEl("h2", { text: "关系提案" });
    const actions = header.createDiv({ cls: "ks-rel-row-actions" });
    const refreshButton = actions.createEl("button", { text: this.loadingList ? "正在刷新…" : "刷新" });
    refreshButton.disabled = this.loadingList || this.busy !== null;
    refreshButton.addEventListener("click", () => {
      void this.refresh();
    });
    const analyzeButton = actions.createEl("button", { text: "分析当前笔记" });
    analyzeButton.addEventListener("click", () => {
      void this.deps.analyzeActiveNote();
    });

    if (blocked === null) {
      container.createDiv({ cls: "ks-rel-meta ks-rel-backend-ok", text: "后端已连接" });
    } else {
      container.createDiv({ cls: "ks-rel-callout ks-rel-callout-error", text: blocked });
    }
  }

  private renderProposalList(container: HTMLElement): void {
    const section = container.createDiv({ cls: "ks-rel-section" });
    section.createEl("h3", { text: `待处理的提案（${this.proposals.length}）` });
    if (this.listError !== null) {
      section.createDiv({ cls: "ks-rel-callout ks-rel-callout-error", text: this.listError });
    }
    if (this.proposals.length === 0 && this.listError === null) {
      section.createDiv({
        cls: "ks-rel-callout",
        text: this.loadingList
          ? "正在加载…"
          : "没有待处理的提案。打开一篇笔记，点上面的“分析当前笔记”。"
      });
      return;
    }

    for (const proposal of this.proposals) {
      const isOpen = this.session?.proposal.proposal_id === proposal.proposal_id;
      const card = section.createDiv({ cls: classes("ks-rel-proposal", isOpen && "is-selected") });
      const info = card.createDiv({ cls: "ks-rel-proposal-info" });
      info.createDiv({ cls: "ks-rel-proposal-name", text: noteName(proposal.new_note_path) });
      const folder = noteFolder(proposal.new_note_path);
      info.createDiv({
        cls: "ks-rel-meta",
        text: `${folder === "" ? "库的根目录" : folder} · 创建于 ${formatTimestamp(proposal.created_at)}`
      });
      if (proposal.status === "executing") {
        info.createDiv({ cls: "ks-rel-proposal-counts ks-rel-warning", text: "上次没写完" });
        const button = card.createEl("button", { cls: "mod-cta", text: "继续写入" });
        button.disabled = this.busy !== null;
        button.addEventListener("click", () => {
          if (this.busy === null) {
            void this.runSteps(proposal);
          }
        });
      } else {
        const counts = countReviewItems(proposal);
        const parts = [
          counts.decide > 0 ? `要决定 ${counts.decide} 条` : null,
          counts.link > 0 ? `互链建议 ${counts.link} 条` : null
        ].filter((part): part is string => part !== null);
        info.createDiv({ cls: "ks-rel-proposal-counts", text: parts.join(" · ") });
        const button = card.createEl("button", { text: isOpen ? "审阅中" : "审阅" });
        button.disabled = this.busy !== null || isOpen;
        button.addEventListener("click", () => this.openReview(proposal));
      }
    }
  }

  private renderResult(container: HTMLElement): void {
    const result = this.result;
    if (!result) {
      return;
    }
    const outcome = result.outcome;
    const section = container.createDiv({ cls: "ks-rel-section ks-rel-result" });
    const header = section.createDiv({ cls: "ks-rel-section-header" });
    header.createEl("h3", { text: "写入结果" });
    const dismiss = header.createEl("button", { text: "知道了" });
    dismiss.disabled = this.busy !== null;
    dismiss.addEventListener("click", () => {
      this.result = null;
      this.render();
    });
    section.createDiv({ cls: "ks-rel-meta", text: `《${noteName(result.newNotePath)}》` });
    const writing = this.busy !== null && result.proposalStatus === "executing";
    section.createDiv({
      cls: "ks-rel-result-status",
      text: writing ? "正在写入…" : describeProposalOutcome(result.proposalStatus, outcome.counts)
    });
    section.createDiv({ cls: "ks-rel-result-counts", text: outcomeCountsText(outcome.counts) });
    if (result.error !== null) {
      section.createDiv({ cls: "ks-rel-callout ks-rel-callout-error", text: result.error });
    }

    if (outcome.notWritten.length > 0) {
      renderOutcomeGroup(section, `没写成（${outcome.notWritten.length}）`, outcome.notWritten, "is-bad");
    }
    if (outcome.waiting.length > 0) {
      renderOutcomeGroup(section, `还没写（${outcome.waiting.length}）`, outcome.waiting, "is-waiting");
    }
    if (outcome.declined.length > 0 || outcome.unselectedLinks !== null) {
      const group = renderOutcomeGroup(section, "按你的决定没写", outcome.declined, "is-declined");
      if (outcome.unselectedLinks !== null) {
        group.createDiv({ cls: "ks-rel-outcome-line is-declined" })
          .createDiv({ cls: "ks-rel-outcome-reason", text: outcome.unselectedLinks.text });
      }
    }
    if (outcome.written.length > 0) {
      const details = section.createEl("details", { cls: "ks-rel-fold" });
      details.open = this.writtenOpen;
      details.addEventListener("toggle", () => {
        this.writtenOpen = details.open;
      });
      details.createEl("summary", { text: `写入成功的 ${outcome.written.length} 条` });
      for (const line of outcome.written) {
        renderOutcomeLine(details, line, "is-good");
      }
    }
  }

  private renderReview(container: HTMLElement): void {
    const session = this.session;
    if (!session) {
      return;
    }
    const proposal = session.proposal;
    const section = container.createDiv({ cls: "ks-rel-section ks-rel-review" });
    const header = section.createDiv({ cls: "ks-rel-section-header" });
    header.createEl("h3", { text: `审阅：《${noteName(proposal.new_note_path)}》` });
    const close = header.createEl("button", { text: "关闭" });
    close.disabled = this.busy !== null;
    close.addEventListener("click", () => this.closeReview());

    this.summaryBox = section.createDiv({ cls: "ks-rel-summary" });
    this.renderSummaryBox(this.summaryBox, session);

    if (session.decideItems.length > 0) {
      const decide = section.createDiv({ cls: "ks-rel-group", attr: { "data-ks-part": "decide" } });
      decide.createEl("h4", { text: `要你决定（${session.decideItems.length}）` });
      decide.createDiv({ cls: "ks-rel-hint", text: "合并和取代会改动旧笔记，逐条看过再决定。" });
      for (const entry of session.decideItems) {
        this.renderDecideCard(decide, session, entry);
      }
    }
    if (session.linkItems.length > 0) {
      this.renderLinkList(section, session);
    }
    this.renderRest(section, session);

    this.submitBox = section.createDiv({ cls: "ks-rel-submit" });
    this.renderSubmitBox(this.submitBox, session);
  }

  /** “这次分析的结果”：数字从 proposal.items 数；取到分析任务时再补几行。 */
  private renderSummaryBox(box: HTMLElement, session: ReviewSession): void {
    box.empty();
    box.createDiv({ cls: "ks-rel-summary-title", text: "这次分析的结果" });
    const counts = this.jobCounts?.proposalId === session.proposal.proposal_id ? this.jobCounts.counts : null;
    const job = counts === null ? null : analysisCountLines(counts);
    if (job?.judged) {
      box.createDiv({ cls: "ks-rel-summary-line", text: `${job.judged}。` });
    }
    // 总数 = 提案里的条目 + 按规则没提的互链 + 取舍没留的互链（任务取不到时就是条目数），列表各行加起来等于它。
    const result = analysisResultLines(
      summarizeSession(session),
      linksFilteredByRules(counts),
      linksNotSelected(counts)
    );
    box.createDiv({ cls: "ks-rel-summary-line", text: result.intro });
    const list = box.createEl("ul", { cls: "ks-rel-summary-list" });
    for (const line of result.lines) {
      list.createEl("li", { text: line });
    }
    for (const note of job?.notes ?? []) {
      box.createDiv({ cls: "ks-rel-summary-line ks-rel-warning", text: `${note}。` });
    }
    box.createDiv({ cls: "ks-rel-summary-line ks-rel-strong", text: result.closing });
  }

  /**
   * 要决定的条目一张卡。同一时刻只展开一张，展开的就是正在计时的那条（session.activeItemId）：
   * 点卡头 = 展开 → activate；再点卡头或点了决定 → 停表、收起；再展开 → 接着累计。
   * 计时口径是“条目展开到点下决定”（W2 卡第 10 节），所以卡片默认收起、要展开才看得到内容和按钮。
   */
  private renderDecideCard(container: HTMLElement, session: ReviewSession, entry: ReviewItem): void {
    const item = entry.item;
    const itemId = item.item_id;
    const expanded = session.activeItemId === itemId;
    const card = container.createDiv({
      cls: classes("ks-rel-card", entry.decision && `is-${entry.decision}`, expanded && "is-open"),
      attr: { "data-item-id": itemId }
    });
    if (expanded && this.scrollToItemId === itemId) {
      this.scrollToItemId = null;
      this.pendingScrollTarget = card;
    }

    const head = card.createDiv({
      cls: "ks-rel-card-head",
      attr: {
        role: "button",
        tabindex: this.busy === null ? "0" : "-1",
        "aria-expanded": String(expanded),
        "aria-disabled": String(this.busy !== null),
        "data-ks-focus": `card:${itemId}`
      }
    });
    const line = head.createDiv({ cls: "ks-rel-card-line" });
    line.createSpan({ cls: "ks-rel-chevron", text: expanded ? "▾" : "▸" });
    line.createSpan({ cls: `ks-rel-tag ks-rel-tag-${item.relation}`, text: relationLabel(item.relation) });
    line.createSpan({ cls: "ks-rel-card-title", text: itemHeadline(item) });
    const state = head.createDiv({ cls: "ks-rel-card-state", text: decisionLine(entry) });
    bindActivation(head, () => this.toggleCard(itemId));
    if (!expanded) {
      return;
    }

    const body = card.createDiv({ cls: "ks-rel-card-body" });
    // 展开的卡片里点或聚焦（比如面板失焦回来后接着改稿）：接着计它。
    body.addEventListener("pointerdown", () => this.activateItem(itemId));
    body.addEventListener("focusin", () => this.activateItem(itemId));

    const effect = body.createDiv({ cls: "ks-rel-effect" });
    effect.createDiv({ cls: "ks-rel-label", text: "批准后会发生什么" });
    for (const sentence of approvalEffect(item)) {
      effect.createDiv({ text: sentence });
    }

    renderReason(body, item);
    renderSections(body, item);
    renderEvidence(body, item.evidence);

    let previewBox: HTMLElement | null = null;
    if (entry.draftInput === "multi_line") {
      const field = body.createDiv({ cls: "ks-rel-block" });
      field.createDiv({ cls: "ks-rel-label", text: "合并稿" });
      field.createDiv({
        cls: "ks-rel-hint",
        text: "这是把两节拼在一起的初稿，请改成你要的样子。批准后旧笔记这一节的正文会换成它。"
      });
      const textarea = field.createEl("textarea", { cls: "ks-rel-textarea", attr: { rows: "10" } });
      textarea.value = draftInputText(entry);
      textarea.disabled = this.busy !== null;
      // 输入时只改稿子和预览，不整块重画（重画会让输入框失去焦点），也不回填输入框。
      textarea.addEventListener("input", () => {
        const stored = setDraft(session, itemId, textarea.value);
        if (previewBox) {
          renderPreview(previewBox, item, stored);
        }
        state.textContent = decisionLine(entry);
      });
    }
    previewBox = body.createDiv({ cls: "ks-rel-block ks-rel-preview" });
    renderPreview(previewBox, item, entry.draft);

    const actions = body.createDiv({ cls: "ks-rel-row-actions ks-rel-decide-actions" });
    for (const option of DECISION_OPTIONS) {
      const selected = entry.decision === option.decision;
      const button = actions.createEl("button", {
        cls: classes(selected && "mod-cta"),
        text: selected ? `✓ ${option.label}` : option.label,
        attr: { "aria-pressed": selected ? "true" : "false" }
      });
      button.disabled = this.busy !== null;
      button.addEventListener("click", () => this.decide(itemId, option.decision));
    }
    if (entry.decision !== null) {
      const clear = actions.createEl("button", { text: "清除选择" });
      clear.disabled = this.busy !== null;
      clear.addEventListener("click", () => this.decide(itemId, null));
    }
    body.createDiv({
      cls: "ks-rel-hint",
      text: "拒绝：两节内容不变就不再提。跳过：这次先不决定，下次分析还会再提。"
    });
  }

  /** 互链清单：默认收起；展开后按这篇笔记的章节分组，每条一个勾选框。 */
  private renderLinkList(container: HTMLElement, session: ReviewSession): void {
    const open = session.linkListActive;
    const box = container.createDiv({
      cls: classes("ks-rel-links", open && "is-open"),
      attr: { "data-ks-part": "links" }
    });
    const head = box.createDiv({
      cls: "ks-rel-links-head",
      attr: {
        role: "button",
        tabindex: this.busy === null ? "0" : "-1",
        "aria-expanded": String(open),
        "aria-disabled": String(this.busy !== null),
        "data-ks-focus": "links"
      }
    });
    const line = head.createDiv({ cls: "ks-rel-card-line" });
    line.createSpan({ cls: "ks-rel-chevron", text: open ? "▾" : "▸" });
    line.createSpan({ cls: "ks-rel-card-title", text: `互链建议（${session.linkItems.length}）· 可选` });
    this.linksDescEl = head.createDiv({
      cls: "ks-rel-links-desc",
      text: this.linkListDesc(session)
    });
    this.selectedCountEl = head.createDiv({ cls: "ks-rel-card-state" });
    bindActivation(head, () => this.toggleLinkList());

    if (open) {
      const body = box.createDiv({ cls: "ks-rel-links-body" });
      body.addEventListener("pointerdown", () => this.touchLinkList());
      body.addEventListener("focusin", () => this.touchLinkList());
      for (const group of groupByNewSection(session.linkItems)) {
        const groupEl = body.createDiv({ cls: "ks-rel-link-group" });
        const groupHead = groupEl.createDiv({ cls: "ks-rel-link-group-head" });
        groupHead.createSpan({ cls: "ks-rel-muted", text: "这篇笔记 · " });
        groupHead.createSpan({ cls: "ks-rel-strong", text: `〈${sectionName(group.section)}〉` });
        for (const entry of group.entries) {
          this.renderLinkRow(groupEl, session, entry);
        }
      }
      this.uncheckedNoteEl = body.createDiv({ cls: "ks-rel-hint ks-rel-links-foot" });
    }
    this.updateLinkCounters(session);
  }

  /** 互链清单标题下的说明：这次做过取舍时，每条下面的一句话就是“点过去能得到什么”。 */
  private linkListDesc(session: ReviewSession): string {
    const counts = this.jobCounts?.proposalId === session.proposal.proposal_id ? this.jobCounts.counts : null;
    return linksWereSelected(counts)
      ? "每条下面的一句话，是点过去能得到什么。勾选的会在两篇笔记里各加一行指向对方的链接，不勾的不写。"
      : "相关但不重复的内容。勾选的会在两篇笔记里各加一行指向对方的链接，不勾的不写。";
  }

  private renderLinkRow(container: HTMLElement, session: ReviewSession, entry: ReviewItem): void {
    const item = entry.item;
    const itemId = item.item_id;
    const detailOpen = this.openLinkDetailId === itemId;
    const row = container.createDiv({
      cls: classes("ks-rel-link-row", detailOpen && "is-detail-open"),
      attr: { "data-item-id": itemId }
    });
    const main = row.createDiv({ cls: "ks-rel-link-main" });
    const label = main.createEl("label", { cls: "ks-rel-link-label" });
    const checkbox = label.createEl("input", { type: "checkbox", cls: "ks-rel-link-check" });
    checkbox.checked = entry.selected;
    checkbox.disabled = this.busy !== null;
    checkbox.addEventListener("change", () => this.toggleLink(itemId, checkbox.checked));
    const text = label.createDiv({ cls: "ks-rel-link-text" });
    text.createDiv({
      cls: "ks-rel-link-title",
      text: `《${noteName(item.old_section.note_path)}》›〈${sectionName(item.old_section)}〉`
    });
    text.createDiv({ cls: "ks-rel-link-reason", text: item.reason ? item.reason : "模型没有给出理由。" });
    const button = main.createEl("button", {
      cls: "ks-rel-link-detail-button",
      text: detailOpen ? "收起" : "详情",
      attr: { "aria-expanded": String(detailOpen) }
    });
    button.addEventListener("click", () => this.toggleLinkDetail(itemId));
    const slot = row.createDiv({ cls: "ks-rel-link-detail" });
    this.linkRows.set(itemId, { row, slot, button });
    if (detailOpen) {
      this.renderLinkDetail(slot, session, entry);
    }
  }

  /** 一条互链的详情：两节的原文、引文、区别说明、将写入的内容。 */
  private renderLinkDetail(slot: HTMLElement, session: ReviewSession, entry: ReviewItem): void {
    const item = entry.item;
    slot.empty();
    const effect = slot.createDiv({ cls: "ks-rel-effect" });
    effect.createDiv({ text: `勾上后，${approvalEffect(item).join("")}` });
    if (typeof item.confidence === "number") {
      effect.createDiv({ cls: "ks-rel-meta", text: `模型的把握 ${item.confidence.toFixed(2)}` });
    }
    renderSections(slot, item);
    renderEvidence(slot, item.evidence);
    const field = slot.createDiv({ cls: "ks-rel-block" });
    field.createEl("label", { cls: "ks-rel-label", text: "区别说明（可不填）" });
    const input = field.createEl("input", {
      cls: "ks-rel-input",
      type: "text",
      placeholder: "留空就只写链接"
    });
    input.value = draftInputText(entry);
    input.disabled = this.busy !== null;
    const previewBox = slot.createDiv({ cls: "ks-rel-block ks-rel-preview" });
    renderPreview(previewBox, item, entry.draft);
    // 输入时只改稿子和预览，不重画（不丢焦点），也不回填输入框。
    input.addEventListener("input", () => {
      const stored = setDraft(session, item.item_id, input.value);
      renderPreview(previewBox, item, stored);
    });
  }

  /** 清单头上的“已勾选 N 条”和清单底部“没勾的 N 条”。 */
  private updateLinkCounters(session: ReviewSession): void {
    const selected = session.linkItems.filter((entry) => entry.selected).length;
    const unchecked = session.linkItems.length - selected;
    if (this.selectedCountEl) {
      this.selectedCountEl.textContent = `已勾选 ${selected} 条`;
    }
    if (this.uncheckedNoteEl) {
      this.uncheckedNoteEl.textContent = unchecked > 0
        ? `没勾的 ${unchecked} 条：提交后记为“不要”，两节内容不变就不再提。`
        : "全部勾选了。";
    }
  }

  /** “不用处理”：不用动的、没法自动改的。默认收起，纯说明。两个数都是 0 时不显示。 */
  private renderRest(container: HTMLElement, session: ReviewSession): void {
    const summary = summarizeSession(session);
    if (summary.recorded === 0 && summary.failed === 0) {
      return;
    }
    const details = container.createEl("details", { cls: "ks-rel-fold ks-rel-rest", attr: { "data-ks-part": "rest" } });
    details.open = this.restOpen;
    details.addEventListener("toggle", () => {
      this.restOpen = details.open;
    });
    const parts = [
      summary.recorded > 0 ? `不用动 ${summary.recorded} 对` : null,
      summary.failed > 0 ? `没法自动改 ${summary.failed} 对` : null
    ].filter((part): part is string => part !== null);
    details.createEl("summary", { text: `不用处理：${parts.join(" · ")}` });
    if (summary.recorded > 0) {
      details.createDiv({
        cls: "ks-rel-rest-line",
        text: `不用动：${summary.recorded} 对。模型判断这些内容和旧笔记之间没有要处理的关系，不改任何笔记。`
      });
    }
    if (summary.failed > 0) {
      details.createDiv({ cls: "ks-rel-rest-line", text: `有建议但没法自动改：${summary.failed} 对` });
      const list = details.createEl("ul", { cls: "ks-rel-summary-list" });
      for (const line of compileFailureLines(session.proposal)) {
        list.createEl("li", { text: line });
      }
      details.createDiv({ cls: "ks-rel-rest-line", text: "需要的话请手动处理。" });
    }
  }

  /** 提交区：进度、提交后会怎样、提交按钮。勾选互链时就地重画这一块。 */
  private renderSubmitBox(box: HTMLElement, session: ReviewSession): void {
    box.empty();
    const summary = summarizeSession(session);
    box.createDiv({ cls: "ks-rel-submit-line", text: progressText(summary) });
    box.createDiv({ cls: "ks-rel-submit-line ks-rel-strong", text: afterSubmitText(summary) });
    const actions = box.createDiv({ cls: "ks-rel-row-actions" });
    const missing = missingText(summary);
    const submit = actions.createEl("button", {
      cls: "mod-cta ks-rel-submit-button",
      text: summary.afterSubmit.write > 0 ? "提交并写入" : "提交（不写入任何内容）"
    });
    submit.disabled = missing !== null || this.busy !== null;
    submit.addEventListener("click", () => {
      void this.submit();
    });
    if (missing !== null) {
      actions.createSpan({ cls: "ks-rel-warning ks-rel-submit-missing", text: missing });
    }
    box.createDiv({ cls: "ks-rel-hint", text: "提交之前不会改任何笔记。" });
    if (this.submitError !== null) {
      box.createDiv({ cls: "ks-rel-callout ks-rel-callout-error", text: this.submitError });
    }
  }
}

// ---------------------------------------------------------------- 画的小工具（不含判断）

/** 一块可点区域（div role=button）：点击、回车、空格都触发。 */
function bindActivation(element: HTMLElement, handler: () => void): void {
  element.addEventListener("click", handler);
  element.addEventListener("keydown", (event) => {
    if (event.key === "Enter" || event.key === " ") {
      event.preventDefault();
      handler();
    }
  });
}

function renderReason(container: HTMLElement, item: ProposalItem): void {
  const block = container.createDiv({ cls: "ks-rel-block" });
  block.createDiv({ cls: "ks-rel-label", text: "模型的理由" });
  const reason = block.createDiv({ cls: "ks-rel-reason", text: item.reason ? item.reason : "模型没有给出理由。" });
  if (typeof item.confidence === "number") {
    reason.createSpan({ cls: "ks-rel-meta ks-rel-confidence", text: ` 把握 ${item.confidence.toFixed(2)}` });
  }
}

function renderSections(container: HTMLElement, item: ProposalItem): void {
  const block = container.createDiv({ cls: "ks-rel-block" });
  block.createDiv({ cls: "ks-rel-label", text: "两节的原文" });
  const columns = block.createDiv({ cls: "ks-rel-columns" });
  renderSectionBox(columns, "new", item.new_section);
  renderSectionBox(columns, "old", item.old_section);
}

function renderSectionBox(container: HTMLElement, role: NoteRole, section: SectionSnapshot): void {
  const box = container.createDiv({ cls: "ks-rel-section-box" });
  const title = role === "new"
    ? `这篇笔记 ·〈${sectionName(section)}〉`
    : `旧笔记《${noteName(section.note_path)}》·〈${sectionName(section)}〉`;
  box.createDiv({ cls: "ks-rel-section-title", text: title });
  box.createDiv({ cls: "ks-rel-meta", text: section.note_path });
  const trail = [headingTrail(section), subheadingNote(section)].filter((part): part is string => part !== null);
  box.createDiv({ cls: "ks-rel-meta", text: trail.join(" · ") });
  box.createDiv({ cls: "ks-rel-text", text: section.text });
}

function renderEvidence(container: HTMLElement, evidence: readonly ItemEvidence[]): void {
  const block = container.createDiv({ cls: "ks-rel-block" });
  if (evidence.length === 0) {
    block.createDiv({ cls: "ks-rel-label", text: "模型引用的原文" });
    block.createDiv({ cls: "ks-rel-meta", text: "模型没有给出引文。" });
    return;
  }
  block.createDiv({ cls: "ks-rel-label", text: `模型引用的原文（${evidence.length} 处）` });
  for (const quote of evidence) {
    const line = block.createDiv({ cls: "ks-rel-quote" });
    line.createSpan({ cls: "ks-rel-strong", text: quote.side === "new" ? "这篇笔记：" : "旧笔记：" });
    line.createSpan({ text: `“${quote.quote}”` });
    line.createSpan({
      cls: quote.verified ? "ks-rel-found" : "ks-rel-warning",
      text: quote.verified ? " 已在原文中找到" : " 原文中没有找到"
    });
    if (quote.note) {
      line.createDiv({ cls: "ks-rel-meta", text: quote.note });
    }
  }
}

function renderPreview(box: HTMLElement, item: ProposalItem, draft: string | null): void {
  box.empty();
  box.createDiv({ cls: "ks-rel-label", text: "将写入的内容（逐字）" });
  for (const note of previewOps(item, draft)) {
    box.createDiv({ cls: "ks-rel-preview-note", text: `${roleLabel(note.role)}《${noteName(note.note_path)}》` });
    for (const op of note.ops) {
      box.createDiv({ cls: "ks-rel-meta", text: op.placement });
      renderVerbatim(box.createDiv({ cls: "ks-rel-verbatim" }), op.text);
    }
  }
  box.createDiv({ cls: "ks-rel-hint", text: MARKER_NOTE });
}

/** 逐字显示要写的文字，`%%ks:op_…%%` 变淡。 */
function renderVerbatim(container: HTMLElement, text: string): void {
  let last = 0;
  for (const match of text.matchAll(MARKER_PATTERN)) {
    const start = match.index ?? 0;
    if (start > last) {
      container.appendChild(document.createTextNode(text.slice(last, start)));
    }
    container.createSpan({ cls: "ks-rel-marker", text: match[0] });
    last = start + match[0].length;
  }
  if (last < text.length) {
    container.appendChild(document.createTextNode(text.slice(last)));
  }
}

function renderOutcomeGroup(
  container: HTMLElement,
  title: string,
  lines: readonly OutcomeLine[],
  tone: string
): HTMLElement {
  const group = container.createDiv({ cls: "ks-rel-outcome-group" });
  group.createDiv({ cls: "ks-rel-outcome-title", text: title });
  for (const line of lines) {
    renderOutcomeLine(group, line, tone);
  }
  return group;
}

function renderOutcomeLine(container: HTMLElement, line: OutcomeLine, tone: string): void {
  const row = container.createDiv({ cls: `ks-rel-outcome-line ${tone}` });
  const head = row.createDiv({ cls: "ks-rel-card-line" });
  head.createSpan({ cls: `ks-rel-tag ks-rel-tag-${line.relation}`, text: relationLabel(line.relation) });
  head.createSpan({ text: line.title });
  row.createDiv({ cls: "ks-rel-outcome-reason", text: line.text });
}

function groupByNewSection(entries: readonly ReviewItem[]): Array<{ section: SectionSnapshot; entries: ReviewItem[] }> {
  const groups: Array<{ key: string; section: SectionSnapshot; entries: ReviewItem[] }> = [];
  for (const entry of entries) {
    const section = entry.item.new_section;
    const key = section.section_id ?? `${section.note_path}#${section.heading_path ?? ""}#${section.start_line}`;
    let group = groups.find((candidate) => candidate.key === key);
    if (!group) {
      group = { key, section, entries: [] };
      groups.push(group);
    }
    group.entries.push(entry);
  }
  return groups;
}

function decisionLine(entry: ReviewItem): string {
  if (entry.decision === null) {
    return "还没决定";
  }
  const option = DECISION_OPTIONS.find((candidate) => candidate.decision === entry.decision);
  const label = option ? option.label : entry.decision;
  const edited = entry.decision === "approve" && entry.draftInput === "multi_line" && isDraftEdited(entry)
    ? "（用了你改过的合并稿）"
    : "";
  return `你的决定：${label}${edited}`;
}

function roleLabel(role: NoteRole | null): string {
  if (role === "new") {
    return "这篇笔记";
  }
  if (role === "old") {
    return "旧笔记";
  }
  return "另一篇笔记";
}

const BACKEND_STATUS_TEXT: Record<BackendRuntimeStatus, string> = {
  checking: "正在检查后端",
  starting: "后端正在启动",
  ready: "后端已连接",
  unavailable: "后端连不上",
  failed: "后端没能启动"
};

/** 后端可用且接口版本对得上时为 null，否则是要显示的那一句。正在探测时沿用上一次的健康结果，不闪。 */
function availabilityMessage(snapshot: BackendRuntimeSnapshot): string | null {
  const health = snapshot.health;
  const usable = snapshot.status === "ready" || (snapshot.status === "checking" && health !== null);
  if (!usable || health === null) {
    const state = BACKEND_STATUS_TEXT[snapshot.status] ?? `后端：${snapshot.status}`;
    return (
      `${state}。请先启动后端：在终端里运行 bash scripts/run_backend.sh（见安装说明 3.3 节），`
      + "启动后点“刷新”。"
      + `（详情：${snapshot.status_message}）`
    );
  }
  const version = health.api_version ?? null;
  if (version !== RELATION_API_VERSION) {
    return (
      `后端的关系接口版本是 ${version ?? "（没有）"}，这个面板需要 ${RELATION_API_VERSION}。`
      + "请把后端和插件更新到同一个版本。"
    );
  }
  return null;
}

function snapshotKey(snapshot: BackendRuntimeSnapshot): string {
  return `${snapshot.status}|${snapshot.health?.api_version ?? ""}`;
}

function classes(...names: Array<string | false | null | undefined>): string[] {
  return names.filter((name): name is string => typeof name === "string" && name.length > 0);
}

function formatTimestamp(value: string): string {
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) {
    return value;
  }
  return parsed.toLocaleString();
}
