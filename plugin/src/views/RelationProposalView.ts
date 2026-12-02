import { ItemView, WorkspaceLeaf } from "obsidian";

import { formatApiErrorMessage, type KnowledgeStewardApiClient } from "../api/client";
import type {
  BackendRuntimeSnapshot,
  KnowledgeStewardBackendRuntime
} from "../backend/runtime";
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
  buildDecisionRequest,
  countPendingItems,
  createReviewSession,
  draftInputText,
  formatCompileFailures,
  isDraftEdited,
  pause,
  previewOps,
  relationLabel,
  resume,
  sectionTitle,
  setDecision,
  setDraft,
  summarizeOutcome,
  type OutcomeLine,
  type ReviewItem,
  type ReviewSession
} from "../writeback/reviewModel";

// 关系提案的审批面板（W7）。只负责画界面和转发事件：计时、预览、拼请求、状态说明都在
// writeback/reviewModel.ts，分析的轮询在 writeback/analyzeFlow.ts（由 main.ts 的命令调）。
// 没有用户逐条点击就不提交任何决定：没有“全部批准”、没有默认选择、没有自动提交。
// 界面文字用英文，和旧面板 KnowledgeStewardView 一致。

export const RELATION_PROPOSAL_VIEW_TYPE = "knowledge-steward-relation-proposals";

export interface RelationProposalViewDeps {
  getClient: () => KnowledgeStewardApiClient;
  getBackendRuntime: () => KnowledgeStewardBackendRuntime;
  /** “Analyze current note”按钮：和命令走同一个流程（main.ts）。 */
  analyzeActiveNote: () => Promise<void>;
}

interface ResultState {
  proposalId: string;
  newNotePath: string;
  heading: string;
  proposalStatus: RelationProposalStatus;
  lines: OutcomeLine[];
  error: string | null;
}

const DECISION_OPTIONS: ReadonlyArray<{ decision: Decision; label: string }> = [
  { decision: "approve", label: "Approve" },
  { decision: "reject", label: "Reject" },
  { decision: "skip", label: "Skip" }
];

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
  private submitError: string | null = null;
  private result: ResultState | null = null;
  /** 刚点开的条目：重画后把它滚进视野（别的卡片收起后它的位置会变）。 */
  private scrollToItemId: string | null = null;
  private pendingScrollTarget: HTMLElement | null = null;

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
    return "Relation proposals";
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

  /** 重新探测后端、重新取没做完的提案（“Refresh”按钮；分析出了待审条目后 main.ts 也调它）。 */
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
      this.listError = `Could not load relation proposals: ${formatApiErrorMessage(error)}`;
    } finally {
      this.loadingList = false;
      this.render();
    }
  }

  /** 本地先改一下列表里这份提案的状态（刷新失败时“Continue writing”也还在）；终态的从列表拿掉。 */
  private patchListedStatus(proposalId: string, status: RelationProposalStatus): void {
    if (status === "pending" || status === "executing") {
      this.proposals = this.proposals.map((proposal) => (
        proposal.proposal_id === proposalId ? { ...proposal, status } : proposal
      ));
    } else {
      this.proposals = this.proposals.filter((proposal) => proposal.proposal_id !== proposalId);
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
    this.submitError = null;
    this.result = null;
    this.render();
  }

  private closeReview(): void {
    if (this.session) {
      pause(this.session, Date.now());
    }
    this.session = null;
    this.submitError = null;
    this.render();
  }

  /** 点开一个条目（点卡片头）：开始给它计时、展开它、收起别的。 */
  private openItem(itemId: string): void {
    if (!this.session || this.busy !== null || this.session.activeItemId === itemId) {
      return;
    }
    activate(this.session, itemId, Date.now());
    this.scrollToItemId = itemId;
    this.render();
  }

  /** 在展开的卡片里点或聚焦。不重画：重画会把正要点下去的按钮换掉，点击就丢了。 */
  private activateItem(itemId: string): void {
    if (this.session) {
      activate(this.session, itemId, Date.now());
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

  private async submit(): Promise<void> {
    const session = this.session;
    if (!session || this.busy !== null) {
      return;
    }
    // buildDecisionRequest 只取累计的时间：先停表，正在计的那一段才算进去。
    pause(session, Date.now());
    const built = buildDecisionRequest(session);
    if (!built.ok) {
      this.submitError = `${built.missing.length} item(s) still need a decision.`;
      this.render();
      return;
    }

    const proposal = session.proposal;
    this.busy = "Submitting this round of decisions…";
    this.submitError = null;
    this.render();
    let response: ProposalDecisionResponse;
    try {
      response = await this.deps.getClient().submitRelationDecision(proposal.proposal_id, built.request);
    } catch (error) {
      // 后端的原话；本地的选择和稿子都留着。
      this.busy = null;
      this.submitError = `Submit failed. ${formatApiErrorMessage(error)}`;
      this.render();
      return;
    }

    this.session = null;
    this.patchListedStatus(proposal.proposal_id, response.proposal_status);
    this.result = {
      proposalId: proposal.proposal_id,
      newNotePath: proposal.new_note_path,
      heading: "Decisions recorded",
      proposalStatus: response.proposal_status,
      lines: summarizeOutcome(proposal, response.items),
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

  /** 提交后提案是 executing，或列表里的“Continue writing”：跑执行循环，做完再取一次提案显示最终结果。 */
  private async runSteps(proposal: RelationProposal): Promise<void> {
    const proposalId = proposal.proposal_id;
    const result: ResultState = this.result?.proposalId === proposalId
      ? this.result
      : {
        proposalId,
        newNotePath: proposal.new_note_path,
        heading: "Writing",
        proposalStatus: proposal.status,
        lines: summarizeOutcome(proposal),
        error: null
      };
    result.error = null;
    this.result = result;
    this.busy = "Writing approved changes to the notes…";
    this.render();

    const client = this.deps.getClient();
    let summary: ProposalRunSummary | null = null;
    try {
      summary = await runProposalSteps(this.app, client, proposalId);
    } catch (error) {
      result.error = (
        `Writing stopped: ${formatApiErrorMessage(error)}. The proposal stays in the list as executing; `
        + "press “Continue writing” to resume."
      );
    }

    if (summary !== null) {
      result.heading = "Final result";
      result.proposalStatus = summary.proposal_status;
      this.patchListedStatus(proposalId, summary.proposal_status);
      try {
        const { proposals } = await client.listRelationProposals(summary.proposal_status);
        const final = proposals.find((candidate) => candidate.proposal_id === proposalId);
        if (final) {
          result.lines = summarizeOutcome(final);
        } else {
          result.error = "Writing finished, but the final state of this proposal was not found. Press Refresh.";
        }
      } catch (error) {
        result.error = `Writing finished, but the final state could not be loaded: ${formatApiErrorMessage(error)}`;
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

    this.renderHeader(contentEl);
    const blocked = availabilityMessage(this.backend);
    if (blocked !== null) {
      contentEl.createDiv({ cls: "knowledge-steward-callout", text: blocked });
    } else {
      if (this.busy !== null) {
        contentEl.createDiv({ cls: "knowledge-steward-callout", text: this.busy });
      }
      this.renderResult(contentEl);
      this.renderProposalList(contentEl);
      this.renderReview(contentEl);
    }
    // 重画不跳回顶部（点完一条的决定还停在原处）；刚点开的条目滚进视野。
    contentEl.scrollTop = scrollTop;
    this.pendingScrollTarget?.scrollIntoView({ block: "nearest" });
    this.pendingScrollTarget = null;
  }

  private renderHeader(container: HTMLElement): void {
    const header = container.createDiv({ cls: "knowledge-steward-section-header" });
    header.createEl("h2", { text: "Relation proposals" });
    const actions = header.createDiv({ cls: "ks-relation-top-actions" });
    const refreshButton = actions.createEl("button", { text: this.loadingList ? "Refreshing…" : "Refresh" });
    refreshButton.disabled = this.loadingList || this.busy !== null;
    refreshButton.addEventListener("click", () => {
      void this.refresh();
    });
    const analyzeButton = actions.createEl("button", { text: "Analyze current note" });
    analyzeButton.addEventListener("click", () => {
      void this.deps.analyzeActiveNote();
    });

    const version = this.backend.health?.api_version ?? null;
    container.createDiv({
      cls: "knowledge-steward-meta",
      text: `Backend: ${this.backend.status} · relation API version: ${version ?? "missing"} (needs ${RELATION_API_VERSION})`
    });
  }

  private renderProposalList(container: HTMLElement): void {
    const section = container.createDiv({ cls: "knowledge-steward-section" });
    section.createEl("h3", { text: `Open proposals (${this.proposals.length})` });
    if (this.listError !== null) {
      section.createDiv({ cls: "knowledge-steward-callout knowledge-steward-callout-error", text: this.listError });
    }
    if (this.proposals.length === 0 && this.listError === null) {
      section.createDiv({
        cls: "knowledge-steward-callout",
        text: this.loadingList
          ? "Loading…"
          : "No open relation proposals. Open a note and run “Analyze relations of current note”."
      });
      return;
    }

    for (const proposal of this.proposals) {
      const isOpen = this.session?.proposal.proposal_id === proposal.proposal_id;
      const card = section.createDiv({
        cls: classes("knowledge-steward-card", isOpen && "knowledge-steward-inbox-item-selected")
      });
      card.createDiv({ cls: "ks-relation-strong", text: proposal.new_note_path });
      const progress = proposal.status === "executing"
        ? "writing not finished"
        : `${countPendingItems(proposal)} item(s) to review`;
      card.createDiv({
        cls: "knowledge-steward-inline-meta",
        text: `Created ${formatTimestamp(proposal.created_at)} · ${proposal.status} · ${progress}`
      });
      const actions = card.createDiv({ cls: "ks-relation-row-actions" });
      if (proposal.status === "executing") {
        const button = actions.createEl("button", { cls: "mod-cta", text: "Continue writing" });
        button.disabled = this.busy !== null;
        button.addEventListener("click", () => {
          if (this.busy === null) {
            void this.runSteps(proposal);
          }
        });
      } else {
        const button = actions.createEl("button", { text: isOpen ? "Reviewing" : "Review" });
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
    const section = container.createDiv({ cls: "knowledge-steward-section" });
    const header = section.createDiv({ cls: "knowledge-steward-section-header" });
    header.createEl("h3", { text: result.heading });
    const dismiss = header.createEl("button", { text: "Dismiss" });
    dismiss.disabled = this.busy !== null;
    dismiss.addEventListener("click", () => {
      this.result = null;
      this.render();
    });
    section.createDiv({
      cls: "knowledge-steward-inline-meta",
      text: `${result.newNotePath} · proposal ${result.proposalStatus}`
    });
    if (result.error !== null) {
      section.createDiv({ cls: "knowledge-steward-callout knowledge-steward-callout-error", text: result.error });
    }
    const list = section.createEl("ul", { cls: "knowledge-steward-list" });
    for (const line of result.lines) {
      const entry = list.createEl("li", { cls: `ks-relation-outcome-${line.status}` });
      entry.createSpan({ cls: "ks-relation-strong", text: `${relationLabel(line.relation)}: ` });
      entry.createSpan({ text: line.title });
      entry.createDiv({ cls: "knowledge-steward-inline-meta", text: line.text });
    }
  }

  private renderReview(container: HTMLElement): void {
    const session = this.session;
    if (!session) {
      return;
    }
    const proposal = session.proposal;
    const section = container.createDiv({ cls: "knowledge-steward-section" });
    const header = section.createDiv({ cls: "knowledge-steward-section-header" });
    header.createEl("h3", { text: `Review: ${proposal.new_note_path}` });
    const close = header.createEl("button", { text: "Close" });
    close.disabled = this.busy !== null;
    close.addEventListener("click", () => this.closeReview());
    section.createDiv({ cls: "knowledge-steward-inline-meta", text: proposal.summary });

    const failures = formatCompileFailures(session.compileFailures);
    if (failures !== null) {
      section.createDiv({ cls: "knowledge-steward-callout", text: failures });
    }

    session.items.forEach((entry, index) => {
      this.renderItem(section, session, entry, index);
    });

    const built = buildDecisionRequest(session);
    const decided = session.items.filter((entry) => entry.decision !== null).length;
    const footer = section.createDiv({ cls: "knowledge-steward-card ks-relation-submit" });
    footer.createDiv({
      text: `${decided} of ${session.items.length} decided. Nothing is sent until you submit; `
        + "approved items are then written to the notes."
    });
    const actions = footer.createDiv({ cls: "ks-relation-row-actions" });
    const submit = actions.createEl("button", { cls: "mod-cta", text: "Submit this round of decisions" });
    submit.disabled = !built.ok || this.busy !== null;
    submit.addEventListener("click", () => {
      void this.submit();
    });
    if (this.submitError !== null) {
      footer.createDiv({ cls: "knowledge-steward-callout knowledge-steward-callout-error", text: this.submitError });
    }
  }

  /**
   * 一个条目一张卡。同一时刻只展开一张，展开的就是正在计时的那条（session.activeItemId）：
   * 点卡片头 = 点开 → activate；点了决定 → 停表、收起；再点开 → 接着累计。
   * 计时口径是“条目展开到点下决定”（W2 卡第 10 节），所以条目默认收起、要点开才看得到内容和按钮。
   */
  private renderItem(container: HTMLElement, session: ReviewSession, entry: ReviewItem, index: number): void {
    const item = entry.item;
    const itemId = item.item_id;
    const expanded = session.activeItemId === itemId;
    const card = container.createDiv({
      cls: classes(
        "knowledge-steward-card",
        "ks-relation-item",
        entry.decision && `ks-relation-item-${entry.decision}`,
        expanded && "ks-relation-item-open"
      )
    });
    if (expanded && this.scrollToItemId === itemId) {
      this.scrollToItemId = null;
      this.pendingScrollTarget = card;
    }

    const head = card.createEl("button", { cls: "ks-relation-item-head", attr: { "aria-expanded": String(expanded) } });
    head.disabled = this.busy !== null;
    head.createSpan({ cls: "ks-relation-strong", text: `${expanded ? "▾" : "▸"} ${index + 1}. ${relationLabel(item.relation)}` });
    head.createSpan({
      cls: `knowledge-steward-risk knowledge-steward-risk-${item.risk_level}`,
      text: `Risk: ${item.risk_level.toUpperCase()}`
    });
    head.createSpan({ text: `${sectionTitle(item.new_section)} → ${sectionTitle(item.old_section)}` });
    head.createSpan({ cls: "knowledge-steward-inline-meta", text: decisionLine(entry) });
    head.addEventListener("click", () => this.openItem(itemId));
    if (!expanded) {
      return;
    }

    // 展开的卡片里点或聚焦（比如面板失焦回来后接着改稿）：接着计它。
    card.addEventListener("pointerdown", () => this.activateItem(itemId));
    card.addEventListener("focusin", () => this.activateItem(itemId));

    card.createDiv({ cls: "knowledge-steward-inline-meta", text: `Confidence: ${formatConfidence(item.confidence)}` });
    if (item.reason) {
      card.createDiv({ cls: "ks-relation-reason", text: `Why: ${item.reason}` });
    }

    const columns = card.createDiv({ cls: "ks-relation-columns" });
    renderSection(columns, "New section", item.new_section);
    renderSection(columns, "Old section", item.old_section);
    renderEvidence(card, item.evidence);

    const previewBox = card.createDiv({ cls: "ks-relation-preview" });
    renderPreview(previewBox, item, entry.draft);
    if (entry.draftInput !== null) {
      this.renderDraftEditor(card, session, entry, previewBox);
    }

    const actions = card.createDiv({ cls: "ks-relation-row-actions" });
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
      const clear = actions.createEl("button", { text: "Clear choice" });
      clear.disabled = this.busy !== null;
      clear.addEventListener("click", () => this.decide(itemId, null));
    }
  }

  private renderDraftEditor(
    card: HTMLElement,
    session: ReviewSession,
    entry: ReviewItem,
    previewBox: HTMLElement
  ): void {
    const itemId = entry.item.item_id;
    const field = card.createDiv({ cls: "knowledge-steward-field" });
    const multiLine = entry.draftInput === "multi_line";
    field.createEl("label", {
      cls: "knowledge-steward-label",
      text: multiLine ? "Merged text (edit before approving)" : "Note on how the two differ (optional)"
    });
    // 输入时只改稿子和预览，不整块重画（重画会让输入框失去焦点），也不回填输入框。
    const onInput = (input: HTMLInputElement | HTMLTextAreaElement): void => {
      const stored = setDraft(session, itemId, input.value);
      renderPreview(previewBox, entry.item, stored);
    };
    if (multiLine) {
      const textarea = field.createEl("textarea", { cls: "knowledge-steward-textarea", attr: { rows: "10" } });
      textarea.value = draftInputText(entry);
      textarea.disabled = this.busy !== null;
      textarea.addEventListener("input", () => onInput(textarea));
    } else {
      const input = field.createEl("input", {
        cls: "knowledge-steward-input",
        type: "text",
        placeholder: "Leave empty to write only the link"
      });
      input.value = draftInputText(entry);
      input.disabled = this.busy !== null;
      input.addEventListener("input", () => onInput(input));
    }
  }
}

// ---------------------------------------------------------------- 画的小工具（不含判断）

function renderSection(container: HTMLElement, label: string, section: SectionSnapshot): void {
  const box = container.createDiv({ cls: "ks-relation-section" });
  box.createDiv({ cls: "knowledge-steward-label", text: label });
  box.createDiv({ cls: "knowledge-steward-inline-meta", text: section.note_path });
  if (section.heading_path) {
    box.createDiv({ cls: "knowledge-steward-inline-meta", text: section.heading_path });
  }
  box.createEl("pre", { cls: "knowledge-steward-code ks-relation-text", text: section.text });
}

function renderEvidence(container: HTMLElement, evidence: readonly ItemEvidence[]): void {
  const box = container.createDiv({ cls: "ks-relation-evidence" });
  box.createDiv({ cls: "knowledge-steward-label", text: `Evidence (${evidence.length})` });
  if (evidence.length === 0) {
    box.createDiv({ cls: "knowledge-steward-inline-meta", text: "No evidence attached." });
    return;
  }
  const list = box.createEl("ul", { cls: "knowledge-steward-list" });
  for (const quote of evidence) {
    const entry = list.createEl("li");
    entry.createSpan({ cls: "ks-relation-strong", text: `${quote.side === "new" ? "New" : "Old"} section: ` });
    entry.createSpan({ text: `“${quote.quote}”` });
    entry.createSpan({
      cls: quote.verified ? "ks-relation-verified" : "ks-relation-unverified",
      text: quote.verified ? " (verified)" : " (not verified)"
    });
    if (quote.note) {
      entry.createDiv({ cls: "knowledge-steward-inline-meta", text: quote.note });
    }
  }
}

function renderPreview(box: HTMLElement, item: ProposalItem, draft: string | null): void {
  box.empty();
  box.createDiv({ cls: "knowledge-steward-label", text: "Written after approval" });
  for (const note of previewOps(item, draft)) {
    box.createDiv({ cls: "ks-relation-strong", text: `${roleLabel(note.role)}: ${note.note_path}` });
    for (const op of note.ops) {
      box.createDiv({ cls: "knowledge-steward-inline-meta", text: op.placement });
      box.createEl("pre", { cls: "knowledge-steward-code", text: op.text });
    }
  }
}

function decisionLine(entry: ReviewItem): string {
  if (entry.decision === null) {
    return "Not decided yet.";
  }
  const option = DECISION_OPTIONS.find((candidate) => candidate.decision === entry.decision);
  const label = option ? option.label : entry.decision;
  const edited = entry.decision === "approve" && isDraftEdited(entry) ? " with your edited text" : "";
  return `Your choice: ${label}${edited}.`;
}

function roleLabel(role: NoteRole | null): string {
  if (role === "new") {
    return "New note";
  }
  if (role === "old") {
    return "Old note";
  }
  return "Other note";
}

/** 后端可用且接口版本对得上时为 null，否则是要显示的那一句。正在探测时沿用上一次的健康结果，不闪。 */
function availabilityMessage(snapshot: BackendRuntimeSnapshot): string | null {
  const health = snapshot.health;
  const usable = snapshot.status === "ready" || (snapshot.status === "checking" && health !== null);
  if (!usable || health === null) {
    return (
      `Backend is ${snapshot.status}: ${snapshot.status_message} `
      + "Start it from the Knowledge Steward panel or the “Start backend” command, then press Refresh."
    );
  }
  const version = health.api_version ?? null;
  if (version !== RELATION_API_VERSION) {
    return (
      `Backend relation API version is ${version ?? "missing"}; this panel needs ${RELATION_API_VERSION}. `
      + "Update the backend or the plugin so that they match."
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

function formatConfidence(confidence: number | null | undefined): string {
  return typeof confidence === "number" ? confidence.toFixed(2) : "n/a";
}

function formatTimestamp(value: string): string {
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) {
    return value;
  }
  return parsed.toLocaleString();
}
