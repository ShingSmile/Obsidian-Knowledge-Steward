// 审批面板预览的夹具（W10 A；B 加了场景 ruled、links-only 和分析任务的计数）。全部是编造的：笔记、章节、判断理由、证据都是为预览写的“中文技术笔记的样子”，
// 没有取自任何真实笔记或数据文件。类型用真实的契约（src/writeback/relationContracts.ts）标注；
// 补丁模板照后端编译器（backend/app/writeback/compile.py）的写法拼，行号是按章节在笔记里的排布推出来的近似值
// （面板不显示行号，只显示定位行的原文）。
// 标记串 KS-PREVIEW-FIXTURE 用来确认夹具没有进正式的 main.js（`npm run build` 之后 grep 不到）。

import type {
  AnalysisJob,
  Decision,
  ItemEvidence,
  ItemStatus,
  NoteFingerprint,
  NoteRole,
  ProposalItem,
  Relation,
  RelationProposal,
  SectionSnapshot,
  WritebackOp
} from "../src/writeback/relationContracts.ts";

export const FIXTURE_MARKER = "KS-PREVIEW-FIXTURE";

export type ScenarioId = "big" | "ruled" | "selected" | "select-failed" | "small" | "links-only";

export interface PlannedDecision {
  decision: Decision;
  /** 合并：在合并稿末尾另起一段追加的文字。批准前在输入框里真的打进去。 */
  edit?: string;
}

export interface PlannedLink {
  ordinal: number;
  /** 填进“区别说明”的文字（勾选前在详情里真的打进去）。 */
  note?: string;
}

export interface WriteOutcome {
  status: ItemStatus;
  status_detail: string;
}

export interface PreviewScenario {
  id: ScenarioId;
  proposal: RelationProposal;
  /** 提案的 analysis_run_id 对应的分析任务；null = 取不到（假后端回 404，面板应该照常审阅、不显示任务的计数）。 */
  job: AnalysisJob | null;
  /** 各个“展开”状态点开哪一条（序号 ordinal）：merge-open、supersede-open 点开的卡片，link-detail-open 展开详情的互链。 */
  open: { link?: number; merge?: number; supersede?: number };
  /** 要决定的条目（合并、取代）的决定（按序号）。`decided`、`result` 状态全部点一遍。 */
  decisions: Record<number, PlannedDecision>;
  /** `decided`、`result` 状态在互链清单里勾的条目（按这个顺序勾）。 */
  checkedLinks: PlannedLink[];
  /** 提交决定时假后端就判成作废的批准条目（序号 → status_detail）。 */
  staleOnDecision: Record<number, string>;
  /** 写入之后没有写成的批准条目（序号 → 最终状态）；其余批准的都算写成。 */
  writeOutcomes: Record<number, WriteOutcome>;
}

// ---------------------------------------------------------------- 小工具

interface SectionSource {
  note: string;
  headingPath: string;
  text: string;
}

function md(...lines: string[]): string {
  return lines.join("\n");
}

function sec(note: string, headingPath: string, text: string): SectionSource {
  return { note, headingPath, text };
}

/** FNV-1a，只用来生成稳定的、看起来像真的编号。 */
function fnv(text: string, seed: number): string {
  let hash = (0x811c9dc5 ^ seed) >>> 0;
  for (let index = 0; index < text.length; index += 1) {
    hash ^= text.charCodeAt(index);
    hash = Math.imul(hash, 0x01000193) >>> 0;
  }
  return hash.toString(16).padStart(8, "0");
}

function hexId(text: string, length: number): string {
  let out = "";
  for (let seed = 0; out.length < length; seed += 1) {
    out += fnv(text, seed);
  }
  return out.slice(0, length);
}

function lastHeading(section: SectionSource): string {
  const parts = section.headingPath.split(" > ");
  return parts[parts.length - 1];
}

/** 规则 4 的 `T(章节)`：笔记路径去掉 .md，加上自己的标题。 */
function linkTo(section: SectionSource): string {
  return `[[${section.note.replace(/\.md$/, "")}#${lastHeading(section)}]]`;
}

function markerToken(opId: string): string {
  return `%%ks:${opId}%%`;
}

// ---------------------------------------------------------------- 排布：章节在笔记里的行号

interface Located {
  snapshot: SectionSnapshot;
  lines: string[];
  /** 每个物理行的逻辑行号（空行为 0）。 */
  logical: number[];
}

/** 同一篇笔记的章节按出现顺序排：第 1 行是笔记标题，之后每节之间空一行。 */
function layout(sections: readonly SectionSource[]): Map<SectionSource, Located> {
  const located = new Map<SectionSource, Located>();
  const cursor = new Map<string, { physical: number; logical: number }>();
  for (const section of sections) {
    const position = cursor.get(section.note) ?? { physical: 3, logical: 1 };
    const lines = section.text.split("\n");
    let logical = position.logical;
    const logicalNumbers = lines.map((line) => {
      if (line.trim() === "") {
        return 0;
      }
      logical += 1;
      return logical;
    });
    const startLine = position.physical;
    const endLine = startLine + lines.length - 1;
    located.set(section, {
      snapshot: {
        note_path: section.note,
        section_id: `sec_${hexId(`${section.note}#${section.headingPath}`, 16)}`,
        heading_path: section.headingPath,
        start_line: startLine,
        end_line: endLine,
        text: section.text
      },
      lines,
      logical: logicalNumbers
    });
    cursor.set(section.note, { physical: endLine + 2, logical });
  }
  return located;
}

function lineAt(located: Located, which: "heading" | "firstBody" | "last"): { line: number; text: string } {
  const indexes = located.lines.map((_, index) => index).filter((index) => located.logical[index] > 0);
  const index = which === "heading" ? indexes[0] : which === "firstBody" ? indexes[1] : indexes[indexes.length - 1];
  return { line: located.logical[index], text: located.lines[index] };
}

// ---------------------------------------------------------------- 补丁和合并稿（照 compile.py 的模板）

function insertAfter(
  opId: string,
  itemId: string,
  located: Located,
  at: "heading" | "last",
  kind: WritebackOp["kind"],
  text: string
): WritebackOp {
  const anchor = lineAt(located, at);
  return {
    op_id: opId,
    item_id: itemId,
    note_path: located.snapshot.note_path,
    kind,
    primitive: "insert_after",
    line: anchor.line,
    line_text: anchor.text,
    end_line: null,
    end_text: null,
    text,
    status: "planned"
  };
}

function bodyOf(text: string): string {
  return text.split("\n").slice(1).join("\n").replace(/^\n+|\n+$/g, "");
}

function squash(text: string): string {
  return text.replace(/\s+/g, "").toLowerCase();
}

/** compile.build_merge_draft 的简化版：旧正文 + “以下并入自 T(新)：” + 旧正文里没有的新段落。 */
function mergeDraft(oldSection: SectionSource, newSection: SectionSource): string {
  const oldBody = bodyOf(oldSection.text);
  const oldKey = squash(oldBody);
  const additions: string[] = [];
  const seen = new Set<string>();
  for (const paragraph of bodyOf(newSection.text).split(/\n[ \t]*\n/)) {
    const key = squash(paragraph);
    if (key === "" || oldKey.includes(key) || seen.has(key)) {
      continue;
    }
    seen.add(key);
    additions.push(paragraph);
  }
  if (additions.length === 0) {
    return oldBody;
  }
  return [oldBody, `以下并入自 ${linkTo(newSection)}：`, ...additions].join("\n\n");
}

function buildOps(
  proposalId: string,
  itemId: string,
  relation: Relation,
  newSection: SectionSource,
  oldSection: SectionSource,
  located: Map<SectionSource, Located>
): { ops: WritebackOp[]; draft: string | null } {
  const newAt = located.get(newSection);
  const oldAt = located.get(oldSection);
  if (!newAt || !oldAt) {
    throw new Error(`夹具错误：${itemId} 的章节没有排布`);
  }
  const oldOp = `op_${hexId(`${proposalId}:${itemId}:${oldSection.note}`, 12)}`;
  const newOp = `op_${hexId(`${proposalId}:${itemId}:${newSection.note}`, 12)}`;
  if (relation === "link") {
    return {
      ops: [
        insertAfter(oldOp, itemId, oldAt, "last", "link",
          `> [!info] 相关：${linkTo(newSection)}{{draft}} ${markerToken(oldOp)}`),
        insertAfter(newOp, itemId, newAt, "last", "link",
          `> [!info] 相关：${linkTo(oldSection)}{{draft}} ${markerToken(newOp)}`)
      ],
      draft: ""
    };
  }
  if (relation === "supersede") {
    return {
      ops: [
        insertAfter(oldOp, itemId, oldAt, "heading", "supersede_marker",
          `> [!warning] 这一节已被 ${linkTo(newSection)} 取代 ${markerToken(oldOp)}`)
      ],
      draft: null
    };
  }
  if (relation === "merge") {
    const first = lineAt(oldAt, "firstBody");
    const last = lineAt(oldAt, "last");
    return {
      ops: [
        {
          op_id: oldOp,
          item_id: itemId,
          note_path: oldSection.note,
          kind: "merge_body",
          primitive: "replace_lines",
          line: first.line,
          line_text: first.text,
          end_line: last.line,
          end_text: last.text,
          text: `> [!info] 已并入 ${linkTo(newSection)} 的内容 ${markerToken(oldOp)}\n\n{{draft}}`,
          status: "planned"
        },
        insertAfter(newOp, itemId, newAt, "heading", "merged_marker",
          `> [!info] 这一节已合并到 ${linkTo(oldSection)} ${markerToken(newOp)}`)
      ],
      draft: mergeDraft(oldSection, newSection)
    };
  }
  return { ops: [], draft: null };
}

// ---------------------------------------------------------------- 条目和提案

/** [哪一边, 引文, 预期是否核实过（默认 true）]。核实 = 引文确实出现在那一节的正文里。 */
type EvidenceSpec = [NoteRole, string] | [NoteRole, string, boolean];

interface PairSpec {
  ordinal: number;
  relation: Relation;
  newSection: SectionSource;
  oldSection: SectionSource;
  confidence: number;
  reason: string;
  evidence?: EvidenceSpec[];
  /** 编译失败的条目（status = failed）。 */
  failed?: string;
}

function buildEvidence(itemId: string, spec: PairSpec): ItemEvidence[] {
  return (spec.evidence ?? []).map(([side, quote, expected = true]) => {
    const text = side === "new" ? spec.newSection.text : spec.oldSection.text;
    const verified = text.includes(quote);
    if (verified !== expected) {
      throw new Error(`夹具错误：${itemId} 的证据“${quote}”${expected ? "不在" : "竟然在"}${side === "new" ? "新" : "旧"}章节里`);
    }
    return { side, quote, verified, note: null };
  });
}

interface ProposalSpec {
  proposalId: string;
  newNotePath: string;
  createdAt: string;
  analysisRunId: string;
  sections: readonly SectionSource[];
  pairs: readonly PairSpec[];
}

const RISK: Record<Relation, ProposalItem["risk_level"]> = {
  merge: "high",
  supersede: "high",
  link: "low",
  none: "low"
};

function buildProposal(spec: ProposalSpec): RelationProposal {
  for (const section of spec.sections) {
    const length = [...section.text].length;
    if (length < 300 || length > 1500) {
      throw new Error(`夹具错误：章节“${section.headingPath}”有 ${length} 字，应在 300–1500 字之间`);
    }
  }
  const located = layout(spec.sections);
  const items: ProposalItem[] = spec.pairs.map((pair) => {
    const itemId = `${spec.proposalId}_i${String(pair.ordinal).padStart(3, "0")}`;
    const newAt = located.get(pair.newSection);
    const oldAt = located.get(pair.oldSection);
    if (!newAt || !oldAt) {
      throw new Error(`夹具错误：${itemId} 用到的章节没有列进 sections`);
    }
    const compiled = pair.relation === "none" || pair.failed !== undefined
      ? { ops: [], draft: null }
      : buildOps(spec.proposalId, itemId, pair.relation, pair.newSection, pair.oldSection, located);
    const status: ItemStatus = pair.relation === "none" ? "recorded" : pair.failed !== undefined ? "failed" : "pending";
    return {
      item_id: itemId,
      ordinal: pair.ordinal,
      relation: pair.relation,
      confidence: pair.confidence,
      risk_level: RISK[pair.relation],
      status,
      status_detail: pair.failed ?? null,
      reason: pair.reason,
      new_section: newAt.snapshot,
      old_section: oldAt.snapshot,
      evidence: buildEvidence(itemId, pair),
      ops: compiled.ops,
      draft: compiled.draft,
      draft_edited: null,
      dedup_key: `dk1:${hexId(`${pair.relation}|${pair.newSection.note}|${pair.newSection.text}|${pair.oldSection.note}|${pair.oldSection.text}`, 40)}`,
      decision_ms: null
    };
  });

  const notes: NoteFingerprint[] = [];
  for (const item of items) {
    for (const [role, section] of [["new", item.new_section], ["old", item.old_section]] as const) {
      if (!notes.some((note) => note.note_path === section.note_path)) {
        notes.push({ note_path: section.note_path, role, base_fingerprint: `fp1:${hexId(section.note_path, 64)}` });
      }
    }
  }

  const count = (status: ItemStatus): number => items.filter((item) => item.status === status).length;
  return {
    proposal_id: spec.proposalId,
    new_note_path: spec.newNotePath,
    status: "pending",
    summary: `${spec.newNotePath}：待审 ${count("pending")} 条，不动 ${count("recorded")} 条，无法自动修改 ${count("failed")} 条`,
    analysis_run_id: spec.analysisRunId,
    notes,
    items,
    created_at: spec.createdAt,
    decided_at: null,
    finished_at: null
  };
}

function analysisJob(proposal: RelationProposal, counts: Record<string, number>): AnalysisJob {
  return {
    job_id: proposal.analysis_run_id ?? "",
    note_path: proposal.new_note_path,
    status: "done",
    phase: null,
    error_code: null,
    error: null,
    proposal_id: proposal.proposal_id,
    requested_at: "2026-12-02T03:38:02.417733+00:00",
    started_at: "2026-12-02T03:38:02.630119+00:00",
    finished_at: proposal.created_at,
    counts,
    usage: {
      chat_calls: 15,
      embedding_calls: 3,
      input_tokens: 61234,
      cached_input_tokens: 8192,
      output_tokens: 9876,
      cost: 0.43,
      cost_currency: "CNY",
      unpriced_calls: 0
    },
    model: "preview-judge-model",
    prompt_version: "relation-judge-v2",
    code_version: "977f6e6"
  };
}

/** 按后端的样子数提案里各状态的条目，放进任务计数。 */
function itemCounts(proposal: RelationProposal): Record<string, number> {
  const count = (status: ItemStatus): number => proposal.items.filter((item) => item.status === status).length;
  return { items_pending: count("pending"), items_recorded: count("recorded"), items_failed: count("failed") };
}

// ================================================================ 场景 big：一篇长笔记，45 对候选

const RAFT = "技术笔记/分布式系统/Raft 日志复制与快照.md";
const PAPER = "技术笔记/分布式系统/Raft 论文精读.md";
const ETCD = "技术笔记/分布式系统/etcd 源码阅读/raft 模块.md";
const LINEAR = "技术笔记/分布式系统/线性一致性读.md";
const STATE_MACHINE = "技术笔记/分布式系统/状态机复制与幂等.md";
const WAL = "技术笔记/存储/WAL 与 fsync.md";
const SNAPSHOT_DRAFT = "技术笔记/存储/快照方案草稿.md";
const DDIA = "读书笔记/DDIA/第 9 章 一致性与共识.md";
const RETRO = "项目复盘/2025 配置中心迁移.md";
const INTERVIEW = "面试准备/分布式八股.md";

// ---- 新笔记的 15 节

const N0 = sec(RAFT, "Raft 日志复制与快照 > 为什么要写这篇", md(
  "## 为什么要写这篇",
  "",
  "之前读论文时记的笔记偏“概念复述”，真正去看 etcd 的 raft 模块、自己写一个玩具 KV 的时候，发现卡住我的都是论文一两句话带过的细节：follower 日志冲突时到底回退多少、快照和日志截断谁先谁后、成员变更时为什么推荐一次只动一个节点。",
  "",
  "这篇按“一条写请求从客户端进来，到被状态机应用”的顺序重新梳理一遍，重点记三件事：",
  "",
  "1. 日志复制和提交的规则，以及它们为什么能保证安全；",
  "2. 快照什么时候打、怎么发给落后的节点；",
  "3. 工程上让吞吐上去的几个手段（批量、流水线、异步落盘），以及它们各自引入的风险。",
  "",
  "不追求覆盖论文的全部内容，选主和安全性证明只在用到的地方顺带提一下。"
));

const N1 = sec(RAFT, "Raft 日志复制与快照 > 日志复制 > 日志条目里有什么", md(
  "### 日志条目里有什么",
  "",
  "每条日志只有三样东西：任期号（term）、索引（index）和命令本身。任期号是这条日志被 leader 创建时 leader 所在的任期，之后永远不变；索引是它在日志里的位置，从 1 开始连续递增。",
  "",
  "几个容易混的点：",
  "",
  "- **(term, index) 能唯一确定一条日志**。两个节点上 index 相同、term 也相同的日志，命令一定相同，而且它们之前的所有日志也都相同（日志匹配性质）。后面的一致性检查就是靠这一点只比较一条日志就够了。",
  "- 命令对 Raft 来说是不透明的字节串，Raft 不关心它是 put 还是 delete。",
  "- 除了客户端命令，还有两类特殊条目：leader 上任时追加的空条目（no-op），以及成员变更的配置条目。空条目的作用在“只提交当前任期的条目”一节里说。",
  "",
  "实现上一般会把日志存成一个数组加一个偏移量 `firstIndex`，打完快照截断前缀之后，数组下标和日志索引就不再相等，所有按索引取日志的地方都要减掉这个偏移量。"
));

const N2 = sec(RAFT, "Raft 日志复制与快照 > 日志复制 > AppendEntries 的一致性检查", md(
  "### AppendEntries 的一致性检查",
  "",
  "leader 给 follower 发 AppendEntries 时，除了要追加的新条目，还会带上紧挨在它们前面那一条日志的索引和任期：`prevLogIndex` 和 `prevLogTerm`。follower 收到后先查自己在 `prevLogIndex` 位置上有没有日志、任期是不是 `prevLogTerm`：",
  "",
  "- 对得上：说明到 `prevLogIndex` 为止两边的日志完全一样（日志匹配性质），可以放心追加；如果已有的条目和新条目在同一个索引上任期不同，从这里开始把自己后面的日志全部删掉，再追加新的。",
  "- 对不上：直接拒绝，leader 把这个 follower 的 `nextIndex` 往前挪，下次带更早的 `prevLogIndex` 重试，直到找到两边一致的位置。",
  "",
  "这个检查是归纳式的：初始状态两边都是空日志，一定一致；每次追加都先确认前一条一致，所以一致的前缀只会变长。leader 自己从不删除或覆盖自己的日志，只有 follower 会为了和 leader 对齐而截断。",
  "",
  "有两个细节论文里写得很简略，实现时要注意：",
  "",
  "1. **不能无条件截断**。follower 只有在发现冲突（同索引、不同任期）时才删除后面的日志。如果收到的是一个过期的、乱序到达的 AppendEntries，里面的条目自己早就有了，这时候截断会把已经追加、甚至已经提交的日志删掉。",
  "2. **心跳也要做一致性检查**。心跳就是不带条目的 AppendEntries，`prevLogIndex` 取 leader 认为的 `nextIndex - 1`。如果心跳也不检查，follower 可能在日志还没对齐时就把 `commitIndex` 往前推，应用到错误的条目。",
  "",
  "follower 更新 `commitIndex` 时取 `min(leaderCommit, 本次追加的最后一条的索引)`，而不是自己日志的末尾：末尾后面那部分可能是还没和 leader 对齐的旧日志。"
));

const N3 = sec(RAFT, "Raft 日志复制与快照 > 日志复制 > 冲突时怎么回退", md(
  "### 冲突时怎么回退",
  "",
  "按论文的做法，follower 每拒绝一次，leader 就把 `nextIndex` 减一。一个落后很多、或者在旧任期里写了一堆没提交日志的 follower，要来回几百次才能对齐，每次都是一个网络往返。",
  "",
  "实际实现基本都会加速回退，常见两种：",
  "",
  "- **按任期跳**（论文提到的优化）：follower 拒绝时带回 `conflictTerm`（自己在 `prevLogIndex` 上那条日志的任期）和 `conflictIndex`（这个任期的第一条日志的索引）。leader 如果自己也有 `conflictTerm` 的日志，就把 `nextIndex` 设到自己这个任期最后一条的下一个；没有就直接设成 `conflictIndex`。",
  "- **按 follower 的日志长度跳**：如果 follower 的日志比 `prevLogIndex` 短，直接带回自己的最后一个索引，leader 一步跳过去。",
  "",
  "etcd 用的是 `RejectHint` 加 `LogTerm`，思路和第一种一样，leader 那边由 `findConflictByTerm` 找下一个要试的位置。",
  "",
  "注意回退只是“找一致点”的速度问题，不影响安全：最坏情况下多跳了一些，follower 会再拒绝一次，或者多收到一些自己已有的条目——后者在一致性检查里不会触发截断。"
));

const N4 = sec(RAFT, "Raft 日志复制与快照 > 提交与应用 > 只提交当前任期的条目", md(
  "### 只提交当前任期的条目",
  "",
  "leader 发现某条日志已经复制到多数派上，并不一定能提交它。规则是：**leader 只通过“数副本”的方式提交自己当前任期的日志**；之前任期的日志，等当前任期有一条日志被提交时，按日志匹配性质顺带一起提交。",
  "",
  "反例就是论文图 8：旧 leader 在任期 2 写的一条日志被复制到了多数派，但还没提交就宕机了；新 leader（任期 3）没有这条日志，它当选后可能把这条日志覆盖掉。如果任期 4 的 leader 看到任期 2 的那条日志在多数派上就直接提交，之后又发生一次切换，已提交的日志就可能被覆盖——违反了状态机安全性。",
  "",
  "所以新 leader 上任后通常会立刻追加一条空条目（no-op）：它属于当前任期，一旦复制到多数派就能提交，前面所有任期遗留下来的日志也就跟着提交了。没有这条空条目的话，如果客户端一直没有新写入，旧任期的日志会一直处在“已复制、未提交”的状态，读请求也没法确认 `commitIndex`。"
));

const N5 = sec(RAFT, "Raft 日志复制与快照 > 提交与应用 > 应用到状态机要幂等", md(
  "### 应用到状态机要幂等",
  "",
  "日志提交之后由应用线程按顺序应用到状态机，`lastApplied` 记到哪一条。节点重启后，如果 `lastApplied` 没有持久化，会从快照之后的第一条重新应用一遍；就算持久化了，也很难做到和状态机的写入原子地一起落盘。所以要么状态机本身是幂等的，要么把 `lastApplied` 和状态机数据放在同一个存储里、同一个事务里更新。",
  "",
  "另一层幂等是客户端层面的：客户端请求超时重试，同一条命令可能被提交两次（第一次其实成功了，只是响应丢了）。论文第 8 节的做法是每个客户端带一个 ID，每条命令带一个递增的序号，状态机为每个客户端记住最后执行的序号和结果，遇到重复的直接返回上次的结果。这个去重表本身也是状态机的一部分，要一起进快照。"
));

const N6 = sec(RAFT, "Raft 日志复制与快照 > 快照 > 什么时候打快照", md(
  "### 什么时候打快照",
  "",
  "快照的作用是截断日志：状态机在某个索引处的完整状态存下来以后，这个索引之前的日志就可以删掉了。什么时候打，现在我的做法是两个条件满足任意一个就触发：",
  "",
  "- 自上次快照以来，已应用的日志累计超过 **64 MB**（按日志字节数算，而不是条数——条目大小差别很大，按条数算的话，大 value 的场景日志会膨胀得很快）；",
  "- 距离上次快照超过 **1 小时**，并且这期间至少应用过一条日志（避免空闲时反复打一样的快照）。",
  "",
  "触发之后不阻塞写入：先在应用线程里记下当前的 `lastApplied` 和对应的任期，然后基于状态机的只读视图（存储引擎的 snapshot / MVCC 版本）在后台线程里序列化。序列化完成、文件 fsync 之后，才截断这个索引之前的日志。",
  "",
  "截断时不要把日志删到正好等于快照索引：多留一段（比如 1 万条）给稍微落后的 follower，这样它们还能用普通的 AppendEntries 追上来，不必走 InstallSnapshot。",
  "",
  "以前按“每 10000 条打一次、打的时候停写”的做法已经不用了，原因见“打快照时还能写吗”一节。"
));

const N7 = sec(RAFT, "Raft 日志复制与快照 > 快照 > InstallSnapshot 的流程", md(
  "### InstallSnapshot 的流程",
  "",
  "当 leader 要发给某个 follower 的日志已经被快照截断了（`nextIndex` 小于自己的 `firstIndex`），就只能把快照整个发过去。",
  "",
  "1. leader 发 InstallSnapshot，带上快照对应的 `lastIncludedIndex`、`lastIncludedTerm`、配置信息和快照数据。快照大的话要分块发，每块带偏移量，最后一块标记 `done`。",
  "2. follower 收齐后先把快照落盘，然后看自己的日志：如果在 `lastIncludedIndex` 处有一条任期相同的日志，说明快照之后的日志还有用，只删掉快照覆盖的前缀；否则整个日志丢掉。",
  "3. 用快照重置状态机，`commitIndex`、`lastApplied` 都至少推进到 `lastIncludedIndex`。",
  "4. 回复 leader，leader 把这个 follower 的 `nextIndex` 设成 `lastIncludedIndex + 1`，之后恢复正常的日志复制。",
  "",
  "etcd 里快照的发送是交给应用层做的：raft 模块只产生一条 `MsgSnap`，真正的传输走单独的流（避免大快照阻塞普通消息），发完以后应用层再调用 `ReportSnapshot` 告诉 raft 结果。"
));

const N8 = sec(RAFT, "Raft 日志复制与快照 > 快照 > 打快照时还能写吗", md(
  "### 打快照时还能写吗",
  "",
  "能，而且应该能。停写打快照的问题在数据量上来以后非常明显：百万级 key 的状态机序列化一次要好几秒，这段时间所有写请求都卡在提交之后、应用之前，客户端看到的就是周期性的延迟尖刺。",
  "",
  "不停写的关键是拿到一个“某个索引处的一致视图”：",
  "",
  "- 存储引擎支持快照读（RocksDB 的 snapshot、LMDB 的读事务）的，直接在记下 `lastApplied` 的同时开一个只读视图，后台慢慢序列化；",
  "- 纯内存的 map 可以用写时复制：fork 子进程（Redis 的 BGSAVE 思路），或者用持久化数据结构。",
  "",
  "需要注意的是快照期间日志还在增长，截断只能截到快照索引，快照完成前不能动日志；如果快照失败，日志一条都不能少。"
));

const N9 = sec(RAFT, "Raft 日志复制与快照 > 成员变更 > 一次只变一个节点", md(
  "### 一次只变一个节点",
  "",
  "论文最初给的成员变更方法是联合共识（joint consensus）：先进入新旧配置共存的过渡状态，决策需要同时得到新、旧两个多数派的同意，再切到新配置。正确但复杂，实现的人很少。",
  "",
  "作者博士论文里给了更简单的单步变更：**每次只增加或删除一个节点**。新旧两个配置的多数派一定有交集，所以不会出现两个 leader 各自拿到“多数派”的情况，不需要过渡状态。",
  "",
  "要点：",
  "",
  "- 配置条目一追加到日志就生效（不用等提交），每个节点总是用自己日志里最新的那条配置；",
  "- 上一次变更提交之前，不能开始下一次变更；",
  "- 新 leader 上任后，要先提交一条当前任期的日志（就是那条 no-op），才能开始新的成员变更——否则会有单步变更的已知 bug（两个并发变更都“生效”，多数派不再相交）。",
  "",
  "替换一个节点要拆成两步：先加新节点，等它追上、变更提交，再删旧节点。顺序反过来的话，中间有一段时间集群只剩偶数个节点，容错能力更差。"
));

const N10 = sec(RAFT, "Raft 日志复制与快照 > 成员变更 > 先加 Learner 再提升", md(
  "### 先加 Learner 再提升",
  "",
  "直接把一个空的新节点作为投票成员加进来有风险：它要追很久的日志，这段时间它算在多数派的分母里，却投不了有用的票。三节点集群加成四节点，多数派变成 3，如果此时原来的某个节点慢一点，写入就提交不了。",
  "",
  "所以现在常见的做法是先把新节点作为 learner（etcd 叫 learner，TiKV 叫 learner peer）加进来：它接收日志和快照，但不参与投票、也不算进提交的多数派。等它的日志追到和 leader 差不多（etcd 的判断是 match 进度达到 leader 的 90%），再发一次配置变更把它提升为投票成员。",
  "",
  "提升这一步仍然是单步变更，规则和上一节一样。"
));

const N11 = sec(RAFT, "Raft 日志复制与快照 > 工程实践 > 批量发送与流水线", md(
  "### 批量发送与流水线",
  "",
  "最朴素的复制是 leader 每收到一个请求就发一次 AppendEntries，等 follower 回复后再发下一批。吞吐受限于往返延迟，跨机房部署时尤其明显。",
  "",
  "两个手段一般一起用：",
  "",
  "- **批量**：leader 把一段时间内（或攒够一定字节数）收到的请求合成一次 AppendEntries 发出去。etcd 用 `MaxSizePerMsg` 控制单条消息大小。",
  "- **流水线**：不等上一批的回复就发下一批，乐观地把 `nextIndex` 直接推进到已发送的末尾。如果某一批被拒绝，再把 `nextIndex` 退回去重发。etcd 用 `MaxInflightMsgs` 限制在途消息的数量，follower 每回复一条就释放一个窗口。",
  "",
  "流水线下 follower 可能乱序收到请求（网络重排），这正是一致性检查里“没冲突不截断”那条规则重要的地方。另外 leader 对一个刚恢复、状态未知的 follower 不应该开流水线，etcd 用 `Progress` 的 probe 状态先一条一条探到一致点，再切到 replicate 状态放开窗口。"
));

const N12 = sec(RAFT, "Raft 日志复制与快照 > 工程实践 > 落盘与 fsync", md(
  "### 落盘与 fsync",
  "",
  "Raft 的安全性依赖“回复之前已经持久化”：follower 在回复 AppendEntries 成功之前，日志必须已经落盘；投票之前，`currentTerm` 和 `votedFor` 必须已经落盘。否则节点重启后会忘记自己承诺过的东西，可能在同一个任期投两次票。",
  "",
  "fsync 很贵（普通 SSD 上一次几百微秒到几毫秒），每条日志 fsync 一次吞吐上不去。常见做法：",
  "",
  "- **组提交**：多条日志攒在一起写一次、fsync 一次，和批量发送天然配合；",
  "- **leader 并行落盘**：论文 10.2.1 节提到，leader 可以在本地落盘的同时把日志发给 follower，只要统计多数派时 leader 自己的那一票等本地落盘完成再算；",
  "- 日志文件预分配，避免 fsync 时还要更新文件长度这种元数据。",
  "",
  "不能为了吞吐关掉 fsync：机器掉电时，所有节点可能同时丢掉最近的日志，已经回复客户端成功的写入就丢了。"
));

const N13 = sec(RAFT, "Raft 日志复制与快照 > 工程实践 > ReadIndex 与 Lease Read", md(
  "### ReadIndex 与 Lease Read",
  "",
  "读请求如果直接读 leader 的本地状态机，可能读到旧数据：这个 leader 可能已经被隔离、新 leader 已经在别处提交了新的写入，它自己还不知道。最笨的办法是把读也当成一条日志走一遍复制，代价和写一样。",
  "",
  "ReadIndex 的流程：",
  "",
  "1. leader 记下当前的 `commitIndex` 作为这次读的 `readIndex`；",
  "2. 给所有 follower 发一轮心跳，收到多数派的回复，确认自己此刻仍然是 leader；",
  "3. 等状态机应用到 `readIndex`，再执行读请求。",
  "",
  "刚当选的 leader 要等自己任期的第一条日志（no-op）提交以后才能处理 ReadIndex，否则它的 `commitIndex` 可能比真实的小。follower 也能处理读：向 leader 要一个 `readIndex`，等自己应用到那里再本地读，这样能把读压力分散出去。",
  "",
  "Lease Read 省掉第 2 步的那轮心跳：leader 在一次心跳得到多数派回复后，认为自己在接下来“选举超时时间减去时钟漂移余量”内都是 leader，期间的读直接用 `commitIndex`。它依赖各节点时钟走得差不多快（不要求时间同步，要求频率漂移有上界），虚拟机暂停、时钟跳变都可能破坏这个假设。",
  "",
  "我们的服务默认用 ReadIndex，只有延迟敏感、能接受极小概率读旧值的接口才开 Lease Read。"
));

const N14 = sec(RAFT, "Raft 日志复制与快照 > 小结", md(
  "## 小结",
  "",
  "把这次梳理的结论压缩成几句话，方便以后快速回忆：",
  "",
  "- 一致性检查只比较前一条日志，靠的是日志匹配性质；follower 只在真正冲突时截断。",
  "- 只有当前任期的日志能靠数副本提交，新 leader 上任先写一条空条目。",
  "- 快照按字节数和时间触发，后台基于只读视图生成，不停写；截断日志时给落后的 follower 留余量。",
  "- 成员变更一次只动一个节点，先以 learner 身份追日志再提升。",
  "- 吞吐靠批量、流水线和组提交，安全靠“回复前已落盘”这条底线。",
  "- 读请求默认 ReadIndex，Lease Read 只在能接受时钟风险时用。",
  "",
  "下一步：把 etcd raft 的 `Progress` 状态机画成图，补到“冲突时怎么回退”那一节后面。"
));

// ---- 旧笔记里被召回的章节

const P1 = sec(PAPER, "Raft 论文精读 > 日志复制 > 一致性检查", md(
  "### 一致性检查",
  "",
  "论文 5.3 节。AppendEntries RPC 带两个参数用来做一致性检查：",
  "",
  "- `prevLogIndex`：新条目之前那一条日志的索引；",
  "- `prevLogTerm`：那一条日志的任期。",
  "",
  "follower 如果在 `prevLogIndex` 处没有任期为 `prevLogTerm` 的条目，就拒绝这次请求。",
  "",
  "为什么只比较一条就够：论文给出的“日志匹配性质”（Log Matching Property）有两条——",
  "",
  "1. 如果两个日志在某个索引上的条目任期相同，那它们存的命令相同；",
  "2. 如果两个日志在某个索引上的条目任期相同，那它们在这之前的所有条目都相同。",
  "",
  "第一条来自 leader 在一个任期内对一个索引最多只创建一条日志，而且日志位置不会变；第二条就是靠一致性检查归纳出来的。",
  "",
  "leader 为每个 follower 维护 `nextIndex`，刚当选时初始化为自己最后一条日志的索引加一。被拒绝后就把 `nextIndex` 减一再试，一直试到一致为止，然后 follower 删掉冲突的部分、追加 leader 的日志。这样 leader 不需要任何特殊的恢复流程，正常的 AppendEntries 就能让日志收敛。",
  "",
  "论文图 7 的例子值得反复看：leader 在任期 8，六个 follower 的日志各不相同，有的缺条目（a、b），有的多出没提交的条目（c、d），有的既缺又多（e、f）。一致性检查加上 `nextIndex` 回退，能把这六种情况统一处理掉——缺的补上，多的删掉。其中 f 是在任期 2、3 当过 leader 的节点，它多出来的那些条目从来没有提交过，删掉是安全的。",
  "",
  "论文里提到一个优化：follower 拒绝时可以带上冲突条目的任期和这个任期的第一条日志的索引，leader 一次跳过整个任期，而不是一条一条往回试。作者认为实际中失败很少见，这个优化不一定必要。",
  "",
  "伪代码（按图 2 写的）：",
  "",
  "    if len(log) <= prevLogIndex or log[prevLogIndex].term != prevLogTerm:",
  "        return reject",
  "    for i, entry in enumerate(entries):",
  "        idx = prevLogIndex + 1 + i",
  "        if idx < len(log) and log[idx].term != entry.term:",
  "            log = log[:idx]",
  "        if idx >= len(log):",
  "            log.append(entry)",
  "    if leaderCommit > commitIndex:",
  "        commitIndex = min(leaderCommit, prevLogIndex + len(entries))",
  "",
  "我的疑问（读的时候记的）：",
  "",
  "- 如果网络乱序，follower 先收到了后发的请求，再收到先发的请求，会不会把后面的日志截掉？——论文图 2 里写的是“如果已有条目和新条目冲突（同索引不同任期），删除这条及之后的所有条目”，没冲突就不删，所以不会。",
  "- 心跳要不要带 `prevLogIndex`？图 2 没有单独列心跳，心跳就是空的 AppendEntries，应该一样检查。",
  "",
  "TODO：对照 etcd 的 `maybeAppend` 看一下具体实现。"
));

const P2 = sec(PAPER, "Raft 论文精读 > 安全性 > 提交规则", md(
  "### 提交规则",
  "",
  "论文 5.4.2 节，“提交之前任期的条目”。",
  "",
  "结论：leader 不能仅仅因为某条之前任期的日志已经存在于多数派上，就认为它已经提交。只有当前任期的日志可以通过计数副本的方式提交；当前任期的某条日志提交后，它之前的所有日志都间接提交。",
  "",
  "图 8 的过程（自己画了一遍才看懂）：",
  "",
  "- (a) S1 是任期 2 的 leader，索引 2 的日志只复制到了 S2；",
  "- (b) S1 宕机，S5 凭 S3、S4 的票当选任期 3 的 leader，在索引 2 写了一条不同的日志；",
  "- (c) S5 宕机，S1 重新当选（任期 4），继续复制任期 2 的那条日志，它到了多数派上，但还没提交；",
  "- (d) 如果此时 S1 宕机，S5 可以再次当选并用自己任期 3 的日志覆盖索引 2——如果 (c) 里已经把那条日志当作提交了，这里就出错了。",
  "",
  "所以 (c) 里 S1 必须等自己任期 4 的日志也复制到多数派，才能把前面的一起提交。"
));

const P3 = sec(PAPER, "Raft 论文精读 > 集群成员变更 > 联合共识", md(
  "### 联合共识",
  "",
  "论文第 6 节。直接从旧配置切到新配置不安全：不同节点切换的时刻不同，可能有一段时间旧配置的多数派和新配置的多数派各自选出一个 leader。",
  "",
  "联合共识分两阶段：",
  "",
  "1. leader 收到变更请求，追加一条 `C_old,new` 配置日志。从这条日志被追加开始，选举和提交都需要**同时**得到旧配置多数派和新配置多数派的同意；",
  "2. `C_old,new` 提交后，leader 再追加 `C_new`，它提交以后旧配置里不在新配置中的节点就可以下线了。",
  "",
  "配置日志追加即生效，不等提交。",
  "",
  "三个额外的问题：新节点先以不投票的身份追日志；leader 自己不在新配置里时，`C_new` 提交后下台；被移除的节点收不到心跳会不停发起选举干扰集群——要求节点在确认当前 leader 存在时忽略投票请求。"
));

const P4 = sec(PAPER, "Raft 论文精读 > 日志压缩", md(
  "## 日志压缩",
  "",
  "论文第 7 节。日志不能无限增长，用快照压缩：每个节点独立地对已提交的日志打快照，快照里存状态机的状态，以及最后包含的日志的索引和任期（`lastIncludedIndex`、`lastIncludedTerm`，一致性检查要用）。",
  "",
  "每个节点各自打快照，而不是只由 leader 打了再发下去——这样不用占网络带宽，实现也简单。只有当 follower 落后太多、需要的日志已经被 leader 删掉时，leader 才用 InstallSnapshot 把快照发给它。",
  "",
  "论文提到的两个性能问题：多久打一次（太频繁浪费磁盘带宽，太少则日志太大、重启重放太慢，建议日志大小达到固定阈值时打），以及打快照不能阻塞正常操作（用写时复制）。"
));

const E1 = sec(ETCD, "raft 模块 > Progress 与流控", md(
  "## Progress 与流控",
  "",
  "leader 为每个 follower 维护一个 `Progress`，核心字段：",
  "",
  "- `Match`：已确认和 leader 一致的最大索引；",
  "- `Next`：下一次要发的日志索引；",
  "- `State`：`StateProbe`、`StateReplicate`、`StateSnapshot` 三种。",
  "",
  "三种状态的含义：",
  "",
  "- **Probe**：不知道 follower 的日志到哪了，一次只发一条消息，等回复再发，用来找一致点。被拒绝时用 follower 带回的 `RejectHint` 回退 `Next`。",
  "- **Replicate**：已经找到一致点，开流水线，发完就乐观地推进 `Next`。在途消息数由 `Inflights` 限制，满了就暂停发送。",
  "- **Snapshot**：follower 需要的日志已经被压缩，正在等快照发送完成，这期间不发日志。",
  "",
  "状态切换：Probe 收到成功回复 → Replicate；Replicate 被拒绝 → Probe；需要的日志不存在 → Snapshot；快照发送完成（`ReportSnapshot`）→ Probe。",
  "",
  "另外 `RecentActive` 用来做 leader 的 check quorum：一个选举超时内收不到多数派的消息，leader 主动下台。"
));

const E2 = sec(ETCD, "raft 模块 > 消息批量与 MsgApp", md(
  "## 消息批量与 MsgApp",
  "",
  "`MsgApp` 就是 AppendEntries。`raft.maybeSendAppend` 每次从 `Next` 开始取日志，取到 `MaxSizePerMsg` 字节为止，打成一条消息。",
  "",
  "几个配置的含义：",
  "",
  "- `MaxSizePerMsg`：单条 `MsgApp` 的最大字节数，太大会让单条消息的传输时间变长、影响心跳；",
  "- `MaxInflightMsgs`：Replicate 状态下最多有几条在途的 `MsgApp`；",
  "- `MaxUncommittedEntriesSize`：leader 上未提交日志的总大小上限，超过就拒绝新的提案，防止 follower 跟不上时 leader 内存无限增长。",
  "",
  "raft 模块本身不做网络 IO，消息通过 `Ready` 交给应用层发送，所以批量的另一层是应用层把同一个目标的多条消息合并发送。"
));

const E3 = sec(ETCD, "raft 模块 > ReadIndex 的实现", md(
  "## ReadIndex 的实现",
  "",
  "入口是 `Node.ReadIndex(ctx, rctx)`，`rctx` 是调用方给的唯一标识，读完成后通过 `Ready.ReadStates` 带回来，调用方靠它把结果和请求对上。",
  "",
  "leader 上的处理（`ReadOnlySafe`）：",
  "",
  "1. 如果当前任期还没提交过日志，直接把请求挂起，等提交以后再处理（新版本会暂存到 `pendingReadIndexMessages`）；",
  "2. 把请求加进 `readOnly` 队列，记下当时的 `commitIndex`；",
  "3. 广播一条带 `rctx` 的心跳，收到多数派对这个 `rctx` 的心跳回复后，这个请求以及排在它前面的请求都可以返回。",
  "",
  "follower 收到 ReadIndex 请求会转发给 leader，leader 处理完以后用 `MsgReadIndexResp` 把 `readIndex` 返回去。",
  "",
  "应用层拿到 `ReadState` 之后，还要自己等 apply 进度追上 `Index` 才能读，这一步 raft 模块不管。"
));

const L1 = sec(LINEAR, "线性一致性读 > ReadIndex", md(
  "## ReadIndex",
  "",
  "Raft 博士论文第 6.4 节。目的：不写日志也能保证线性一致性读。",
  "",
  "leader 处理只读请求的步骤：",
  "",
  "1. 如果 leader 在当前任期还没有提交过日志，先等它提交一条（当选时追加的空条目）；",
  "2. 把当前的 `commitIndex` 存为 `readIndex`；",
  "3. 发一轮心跳，得到多数派确认，证明发起读请求时自己还是 leader；",
  "4. 等 `lastApplied >= readIndex`，执行读，返回结果。",
  "",
  "和把读请求当日志写一遍相比，省掉了落盘，只多一轮网络往返；多个读请求可以共用一轮心跳。",
  "",
  "follower 读：follower 向 leader 请求 `readIndex`，leader 走完 1–3 步后把 `readIndex` 返回给 follower，follower 等自己应用到这个位置后本地执行。",
  "",
  "etcd 的实现在 `raft/read_only.go`，`ReadOnlySafe` 就是这个方式；另一个选项 `ReadOnlyLeaseBased` 是租约读。"
));

const L2 = sec(LINEAR, "线性一致性读 > Lease Read 的时钟假设", md(
  "## Lease Read 的时钟假设",
  "",
  "租约读的前提：leader 在 `start` 时刻发出心跳并得到多数派回复，那么在 `start + electionTimeout / clockDriftBound` 之前，不会有其他节点当选 leader。因为 follower 收到心跳后会重置选举计时器，至少要等一个选举超时才会发起选举。",
  "",
  "注意起点是**发出心跳的时刻**，不是收到回复的时刻。",
  "",
  "这里依赖的是时钟频率（走得快慢），不是时间同步：不要求各节点时间一致，但要求漂移有上界。会破坏假设的情况：",
  "",
  "- 虚拟机或容器被暂停、进程长时间 GC 停顿，leader 醒来以后还以为租约有效；",
  "- 系统时间被 NTP 往回调——所以计时要用单调时钟。",
  "",
  "结论：租约读能省一轮心跳，但只适合能接受这个风险的场景。"
));

const SM1 = sec(STATE_MACHINE, "状态机复制与幂等 > 去重表", md(
  "## 去重表",
  "",
  "客户端重试会导致同一个命令被执行两次。解决办法是在状态机里维护一张去重表：",
  "",
  "- 每个客户端会话有一个 ID（注册会话本身也是一条日志）；",
  "- 客户端每个请求带一个单调递增的序号；",
  "- 状态机记住每个会话最后执行的序号和响应，收到序号不大于它的请求时直接返回记下的响应，不再执行。",
  "",
  "去重表必须是状态机的一部分：所有节点按同样的日志顺序更新它，打快照时一起存进去，否则 leader 切换后新 leader 不知道哪些请求已经执行过。",
  "",
  "会话不能无限保留，要有过期机制，而且过期的判断也得是确定性的（用日志里 leader 写入的时间戳，而不是各节点本地时钟）。",
  "",
  "只读请求不用进去重表：它不改状态，重复执行没有副作用。"
));

const W1 = sec(WAL, "WAL 与 fsync > fsync 的代价", md(
  "## fsync 的代价",
  "",
  "`write()` 只是把数据交给操作系统的页缓存，返回成功不代表落盘。要保证掉电不丢，得调用 `fsync()`（或者 `fdatasync()`，不刷不必要的元数据）。",
  "",
  "测过的数字（不同机器差别很大，只看量级）：",
  "",
  "- 消费级 NVMe SSD：fsync 一次约 0.5–2 ms；",
  "- 带掉电保护的企业级 SSD：几十微秒，因为盘上的缓存本身是安全的，可以提前确认；",
  "- 云盘：几毫秒，而且抖动大。",
  "",
  "坑：",
  "",
  "- 新建文件后，除了文件本身，还要 fsync 一次所在目录，否则掉电后文件可能整个不见；",
  "- 有的文件系统在 fsync 失败后会把脏页标成干净，重试 fsync 会“成功”，但数据已经丢了（PostgreSQL 2018 年的 fsyncgate）。fsync 失败最稳妥的处理是直接崩溃、从 WAL 重放。"
));

const W2 = sec(WAL, "WAL 与 fsync > 组提交", md(
  "## 组提交",
  "",
  "group commit：多个事务的日志攒成一批，写一次、fsync 一次，平摊 fsync 的成本。",
  "",
  "常见实现是一个专门的写线程：",
  "",
  "1. 事务把日志记录放进队列，然后等待；",
  "2. 写线程取出队列里当前所有的记录，一次写入并 fsync；",
  "3. 唤醒这一批里所有等待的事务。",
  "",
  "批越大吞吐越高，但单个事务的等待时间也越长。MySQL 的 `binlog_group_commit_sync_delay` 就是故意多等一会儿、凑更大的批。负载低的时候不应该等，否则单条写入的延迟白白变高。",
  "",
  "RocksDB 的 WAL 也是同样的思路：多个写线程里第一个到达的成为这一组的 leader，代表整组写 WAL，其他线程等它完成后直接返回。"
));

const S1 = sec(SNAPSHOT_DRAFT, "快照方案草稿 > 快照触发条件", md(
  "## 快照触发条件",
  "",
  "初版方案（2024 年写玩具 KV 时定的）：",
  "",
  "- 每应用 **10000 条**日志打一次快照；",
  "- 打快照时暂停应用线程，把整个 map 序列化成一个文件，写完再恢复，保证快照和 `lastApplied` 一致；",
  "- 快照写完以后立刻把日志截断到快照索引，日志文件只保留快照之后的部分。",
  "",
  "这样实现最简单，不需要存储引擎支持只读视图。测试时 map 里只有几万个 key，停顿在几十毫秒，可以接受。",
  "",
  "待验证：key 数量上到百万级以后，停写的时间会不会太长；follower 落后一点点就得整个快照重传，带宽够不够。",
  "",
  "快照文件命名用 `snapshot-<任期>-<索引>.bin`，只保留最近两个，启动时取索引最大的那个恢复。"
));

const D1 = sec(DDIA, "第 9 章 一致性与共识 > 全序广播与共识", md(
  "## 全序广播与共识",
  "",
  "全序广播（total order broadcast）要求两条：可靠送达（一个节点收到了，所有节点都会收到）和全序（所有节点以相同的顺序收到）。书里的观点是：全序广播等价于重复多轮的共识。",
  "",
  "Raft、Zab、Multi-Paxos 实际上直接实现的就是全序广播：每条日志就是一条消息，日志的顺序就是送达的顺序。状态机复制 = 全序广播 + 确定性的状态机。",
  "",
  "几个和线性一致性的关系：",
  "",
  "- 用全序广播可以实现线性一致的写（比如唯一用户名的注册：把“占用”消息广播出去，按日志里第一条为准）；",
  "- 但读不是自动线性一致的，要么把读也放进日志，要么用类似 ReadIndex 的方法确认自己读到的是最新的。",
  "",
  "书里强调共识算法的代价：每次决策都要多数派参与，网络分区时少数派那边不可用。"
));

const D2 = sec(DDIA, "第 9 章 一致性与共识 > 线性一致性的代价", md(
  "## 线性一致性的代价",
  "",
  "线性一致性（linearizability）：让系统看起来只有一份数据，所有操作都是原子的，一旦某个读看到了新值，之后所有的读都不会再看到旧值。",
  "",
  "书里用 CAP 说明代价：网络分区时，要线性一致就得让一部分节点不可用。不过作者认为 CAP 的说法太粗，更准确的说法是：线性一致的系统，响应时间至少和网络延迟的不确定性成正比。很多系统放弃线性一致不是为了容错，而是为了性能——连单机多核 CPU 的内存模型都不是线性一致的。",
  "",
  "适合用线性一致的地方：分布式锁和选主、唯一性约束、跨通道的时序依赖（比如先写文件再发消息通知处理）。",
  "",
  "其余场景（比如社交网络的时间线）用更弱的因果一致性通常就够了。"
));

const R1 = sec(RETRO, "2025 配置中心迁移 > 踩坑：替换节点时丢了多数派", md(
  "## 踩坑：替换节点时丢了多数派",
  "",
  "迁移的第二周，按计划把三节点集群里的一台旧机器换成新机器。当时的操作顺序是：",
  "",
  "1. 先下线旧节点（`member remove`）；",
  "2. 再把新节点加进来（`member add`），新节点从空数据开始同步。",
  "",
  "第 1 步之后集群只剩两个节点，多数派是 2，任何一台出问题就不可写。偏偏第 2 步新节点开始同步时，leader 所在机器的磁盘被同步流量打满，心跳超时，触发了一次重新选举，期间配置中心有 40 秒不可写，好几个服务启动时拉不到配置。",
  "",
  "复盘结论：",
  "",
  "- 替换节点要先加后删，并且新节点先作为 learner 加入，追上以后再提升为投票成员；",
  "- 给新节点同步快照限速，避免把 leader 的磁盘和网络打满；",
  "- 变更操作写进运维手册，不允许手工临时决定顺序。"
));

const I1 = sec(INTERVIEW, "分布式八股 > Raft 和 Paxos 的区别", md(
  "## Raft 和 Paxos 的区别",
  "",
  "背的版本（面试时说三点就够）：",
  "",
  "1. **强 leader**：Raft 的日志只从 leader 流向 follower，leader 必须拥有所有已提交的日志（选举限制保证）；Multi-Paxos 理论上任何节点都能提案，leader 只是优化。",
  "2. **日志连续**：Raft 的日志不允许有空洞，按顺序提交；Multi-Paxos 每个槽位独立决议，可以乱序确认，需要额外处理空洞。",
  "3. **可理解性**：Raft 把问题拆成选主、日志复制、安全性三块，还给了成员变更和快照的具体方案；Paxos 论文只讲单值共识，工程实现要自己补很多东西。",
  "",
  "追问准备：Raft 的选举限制是什么（投票时比较最后一条日志的任期和索引）；为什么 Raft 不能提交之前任期的日志（图 8）。"
));

const BIG_PAIRS: PairSpec[] = [
  { ordinal: 0, relation: "none", newSection: N0, oldSection: P4, confidence: 0.83,
    reason: "新章节是写作动机，旧章节讲日志压缩，没有需要关联的内容。" },
  { ordinal: 1, relation: "link", newSection: N0, oldSection: D1, confidence: 0.58,
    reason: "新笔记开篇说要按“一条写请求进来到被应用”的顺序梳理，DDIA 这一节讲的正是状态机复制就是全序广播，可以互相参考。",
    evidence: [["new", "按“一条写请求从客户端进来，到被状态机应用”的顺序重新梳理一遍"], ["old", "状态机复制 = 全序广播 + 确定性的状态机"]] },
  { ordinal: 2, relation: "none", newSection: N0, oldSection: I1, confidence: 0.88,
    reason: "面试问答和这篇的写作动机无关。" },
  { ordinal: 3, relation: "link", newSection: N1, oldSection: P1, confidence: 0.72,
    reason: "新章节解释了日志匹配性质，并说一致性检查靠它只比较一条日志；旧章节给出了这条性质的出处和两条内容。",
    evidence: [["new", "(term, index) 能唯一确定一条日志"], ["old", "Log Matching Property"]] },
  { ordinal: 4, relation: "none", newSection: N1, oldSection: E2, confidence: 0.79,
    reason: "旧章节讲消息批量的配置，和日志条目的结构关系不大。" },
  { ordinal: 5, relation: "none", newSection: N1, oldSection: W2, confidence: 0.9,
    reason: "组提交讲的是落盘，和日志条目的字段无关。" },
  { ordinal: 6, relation: "merge", newSection: N2, oldSection: P1, confidence: 0.86,
    reason: "两节讲的是同一件事：AppendEntries 用 prevLogIndex/prevLogTerm 做一致性检查。新章节补上了“没冲突不截断”和“心跳也要检查”两个细节，正好回答了旧章节里记下的两个疑问，合并后旧笔记更完整。",
    evidence: [["new", "不能无条件截断"], ["new", "心跳也要做一致性检查"], ["old", "心跳要不要带 `prevLogIndex`？"]] },
  { ordinal: 7, relation: "link", newSection: N2, oldSection: E1, confidence: 0.66,
    reason: "新章节讲 nextIndex 回退找一致点，etcd 的 Progress 在 Probe 状态下就是这样实现的。",
    evidence: [["new", "leader 把这个 follower 的 `nextIndex` 往前挪"], ["old", "一次只发一条消息，等回复再发，用来找一致点"]] },
  { ordinal: 8, relation: "none", newSection: N2, oldSection: D1, confidence: 0.74,
    reason: "DDIA 这一节在抽象层面讨论全序广播，没有涉及一致性检查的细节。" },
  { ordinal: 9, relation: "link", newSection: N3, oldSection: P1, confidence: 0.74,
    reason: "新章节说的“按任期跳”就是论文里提到、旧章节记下的那个优化。",
    evidence: [["new", "按任期跳"], ["old", "leader 一次跳过整个任期"]] },
  { ordinal: 10, relation: "link", newSection: N3, oldSection: E1, confidence: 0.77,
    reason: "新章节提到 etcd 用 RejectHint 加速回退，旧章节写了 Probe 状态被拒绝时怎么用 RejectHint 回退 Next，两处可以互相补充。",
    evidence: [
      ["new", "etcd 用的是 `RejectHint` 加 `LogTerm`"],
      ["old", "被拒绝时用 follower 带回的 `RejectHint` 回退 `Next`"],
      ["old", "Probe 状态一次只发一条消息", false]
    ] },
  { ordinal: 11, relation: "none", newSection: N3, oldSection: I1, confidence: 0.81,
    reason: "面试问答只提到日志连续，不涉及冲突回退。" },
  { ordinal: 12, relation: "link", newSection: N4, oldSection: P2, confidence: 0.83,
    reason: "新章节的反例就是论文图 8，旧章节逐步画过图 8 的过程。",
    evidence: [["new", "反例就是论文图 8"], ["old", "图 8 的过程"]] },
  { ordinal: 13, relation: "link", newSection: N4, oldSection: D1, confidence: 0.52,
    reason: "新章节的提交规则保证已提交的日志不会被覆盖，这是 DDIA 里“全序广播要求可靠送达”在 Raft 里的具体体现。",
    evidence: [["new", "违反了状态机安全性"], ["old", "可靠送达（一个节点收到了，所有节点都会收到）"]] },
  { ordinal: 14, relation: "link", newSection: N4, oldSection: I1, confidence: 0.61, failed: "locate_failed:old",
    reason: "旧笔记准备了“为什么不能提交之前任期的日志”的追问，新章节正好给出解释。",
    evidence: [["old", "为什么 Raft 不能提交之前任期的日志（图 8）"]] },
  { ordinal: 15, relation: "link", newSection: N5, oldSection: SM1, confidence: 0.79,
    reason: "两节都讲客户端重试的去重：客户端 ID 加递增序号，去重表进快照。",
    evidence: [["new", "每个客户端带一个 ID，每条命令带一个递增的序号"], ["old", "去重表必须是状态机的一部分"]] },
  { ordinal: 16, relation: "none", newSection: N5, oldSection: W2, confidence: 0.85,
    reason: "组提交和状态机幂等是两个层面的问题。" },
  { ordinal: 17, relation: "none", newSection: N5, oldSection: R1, confidence: 0.92,
    reason: "复盘讲的是节点替换，和幂等无关。" },
  { ordinal: 18, relation: "supersede", newSection: N6, oldSection: S1, confidence: 0.88,
    reason: "旧章节是 2024 年的初版方案：每 10000 条打快照、打快照时停写、截断到快照索引。新章节明确说这套做法已经不用了，换成按字节数和时间触发、后台生成、截断时留余量，旧章节的内容已经过时。",
    evidence: [
      ["new", "以前按“每 10000 条打一次、打的时候停写”的做法已经不用了"],
      ["old", "每应用 **10000 条**日志打一次快照"],
      ["old", "打快照时暂停应用线程"]
    ] },
  { ordinal: 19, relation: "link", newSection: N6, oldSection: P4, confidence: 0.69,
    reason: "新章节给出了具体的快照触发阈值，旧章节记录了论文对“多久打一次”的建议。",
    evidence: [["new", "距离上次快照超过 **1 小时**"], ["old", "建议日志大小达到固定阈值时打"]] },
  { ordinal: 20, relation: "none", newSection: N6, oldSection: W1, confidence: 0.71,
    reason: "旧章节讲 fsync 的代价，新章节只是顺带提到快照文件要 fsync，不需要关联。" },
  { ordinal: 21, relation: "link", newSection: N7, oldSection: P4, confidence: 0.75,
    reason: "旧章节提到 follower 落后太多时用 InstallSnapshot，新章节写了它的完整流程。",
    evidence: [["new", "就只能把快照整个发过去"], ["old", "leader 才用 InstallSnapshot 把快照发给它"]] },
  { ordinal: 22, relation: "link", newSection: N7, oldSection: E1, confidence: 0.71,
    reason: "新章节说 etcd 发完快照后调用 ReportSnapshot，旧章节写了 Snapshot 状态在 ReportSnapshot 之后切回 Probe。",
    evidence: [["new", "应用层再调用 `ReportSnapshot` 告诉 raft 结果"], ["old", "快照发送完成（`ReportSnapshot`）→ Probe"]] },
  { ordinal: 23, relation: "link", newSection: N7, oldSection: S1, confidence: 0.55,
    reason: "旧方案里 follower 落后一点就要整个快照重传，新章节讲的正是快照怎么发给落后的节点。",
    evidence: [["new", "当 leader 要发给某个 follower 的日志已经被快照截断了"], ["old", "follower 落后一点点就得整个快照重传"]] },
  { ordinal: 24, relation: "link", newSection: N8, oldSection: S1, confidence: 0.73,
    reason: "旧方案打快照时暂停应用线程，新章节解释了为什么不该停写以及怎么做到不停写。",
    evidence: [["new", "停写打快照的问题在数据量上来以后非常明显"], ["old", "打快照时暂停应用线程"]] },
  { ordinal: 25, relation: "link", newSection: N8, oldSection: W1, confidence: 0.57,
    reason: "新章节说快照完成前不能动日志、快照失败时日志一条都不能少；旧章节讲了怎样才算真正落盘（fsync 文件和所在目录）。",
    evidence: [["new", "如果快照失败，日志一条都不能少"], ["old", "还要 fsync 一次所在目录"]] },
  { ordinal: 26, relation: "none", newSection: N8, oldSection: D1, confidence: 0.86,
    reason: "全序广播和快照期间能否写入没有直接关系。" },
  { ordinal: 27, relation: "link", newSection: N9, oldSection: P3, confidence: 0.8,
    reason: "新章节的单步变更是联合共识的简化版本，旧章节记录了联合共识的两阶段过程。",
    evidence: [["new", "论文最初给的成员变更方法是联合共识"], ["old", "联合共识分两阶段"]] },
  { ordinal: 28, relation: "link", newSection: N9, oldSection: R1, confidence: 0.84,
    reason: "复盘里先删后加导致集群只剩两个节点，正是新章节说的“替换节点要先加后删”。",
    evidence: [["new", "替换一个节点要拆成两步"], ["old", "先下线旧节点（`member remove`）"]] },
  { ordinal: 29, relation: "none", newSection: N9, oldSection: D2, confidence: 0.89,
    reason: "线性一致性的代价和成员变更无关。" },
  { ordinal: 30, relation: "link", newSection: N10, oldSection: P3, confidence: 0.7,
    reason: "旧章节提到新节点先以不投票的身份追日志，新章节讲的 learner 就是这个做法。",
    evidence: [["new", "先把新节点作为 learner"], ["old", "新节点先以不投票的身份追日志"]] },
  { ordinal: 31, relation: "link", newSection: N10, oldSection: R1, confidence: 0.82,
    reason: "复盘结论要求新节点先作为 learner 加入，和新章节的做法一致。",
    evidence: [["new", "不参与投票、也不算进提交的多数派"], ["old", "新节点先作为 learner 加入"]] },
  { ordinal: 32, relation: "link", newSection: N10, oldSection: E1, confidence: 0.63, failed: "no_safe_position",
    reason: "新章节提到 etcd 判断 learner 追上的方式，旧章节的 Progress 记录了 Match 进度。",
    evidence: [["new", "match 进度达到 leader 的 90%"]] },
  { ordinal: 33, relation: "link", newSection: N11, oldSection: E2, confidence: 0.8,
    reason: "新章节提到 etcd 用 MaxSizePerMsg 和 MaxInflightMsgs，旧章节解释了这两个配置。",
    evidence: [["new", "etcd 用 `MaxSizePerMsg` 控制单条消息大小"], ["old", "`MaxInflightMsgs`：Replicate 状态下最多有几条在途的 `MsgApp`"]] },
  { ordinal: 34, relation: "link", newSection: N11, oldSection: W2, confidence: 0.6,
    reason: "批量发送和组提交是同一个思路：攒一批，平摊固定成本。",
    evidence: [["new", "合成一次 AppendEntries 发出去"], ["old", "多个事务的日志攒成一批"]] },
  { ordinal: 35, relation: "link", newSection: N11, oldSection: E1, confidence: 0.78,
    reason: "新章节说 etcd 用 Progress 的 probe 和 replicate 状态控制流水线，旧章节详细写了这几种状态。",
    evidence: [["new", "etcd 用 `Progress` 的 probe 状态先一条一条探到一致点"], ["old", "在途消息数由 `Inflights` 限制"]] },
  { ordinal: 36, relation: "link", newSection: N12, oldSection: W1, confidence: 0.76,
    reason: "新章节说 fsync 很贵、不能关，旧章节有具体的耗时数字和 fsync 失败的坑。",
    evidence: [["new", "fsync 很贵"], ["old", "消费级 NVMe SSD：fsync 一次约 0.5–2 ms"]] },
  { ordinal: 37, relation: "link", newSection: N12, oldSection: W2, confidence: 0.79,
    reason: "新章节列的第一个手段就是组提交，旧章节写了组提交的实现。",
    evidence: [["new", "多条日志攒在一起写一次、fsync 一次"], ["old", "写一次、fsync 一次，平摊 fsync 的成本"]] },
  { ordinal: 38, relation: "none", newSection: N12, oldSection: P1, confidence: 0.9,
    reason: "一致性检查和落盘是两个话题。" },
  { ordinal: 39, relation: "merge", newSection: N13, oldSection: L1, confidence: 0.81,
    reason: "两节都在讲 ReadIndex 的流程，步骤基本一致；新章节多了 Lease Read 和团队的选用策略。合并到旧笔记里，线性一致性读的内容就集中在一处。",
    evidence: [["new", "Lease Read 省掉第 2 步的那轮心跳"], ["old", "多个读请求可以共用一轮心跳"]] },
  { ordinal: 40, relation: "link", newSection: N13, oldSection: E3, confidence: 0.81,
    reason: "新章节讲 ReadIndex 的流程，旧章节是 etcd 里 ReadIndex 的实现。",
    evidence: [["new", "follower 也能处理读"], ["old", "follower 收到 ReadIndex 请求会转发给 leader"]] },
  { ordinal: 41, relation: "link", newSection: N13, oldSection: L2, confidence: 0.78,
    reason: "新章节说 Lease Read 依赖时钟漂移有上界，旧章节详细分析了这个时钟假设。",
    evidence: [["new", "它依赖各节点时钟走得差不多快"], ["old", "这里依赖的是时钟频率（走得快慢），不是时间同步"]] },
  { ordinal: 42, relation: "link", newSection: N14, oldSection: I1, confidence: 0.51,
    reason: "小结里的提交规则和成员变更结论，可以直接用来回答旧笔记里准备的追问。",
    evidence: [["new", "只有当前任期的日志能靠数副本提交"], ["old", "为什么 Raft 不能提交之前任期的日志（图 8）"]] },
  { ordinal: 43, relation: "none", newSection: N14, oldSection: D2, confidence: 0.87,
    reason: "小结里没有讨论线性一致性的代价。" },
  { ordinal: 44, relation: "none", newSection: N14, oldSection: D1, confidence: 0.84,
    reason: "小结和全序广播的抽象讨论没有对应关系。" }
];

const BIG_SECTIONS = [N0, N1, N2, N3, N4, N5, N6, N7, N8, N9, N10, N11, N12, N13, N14,
  P1, P2, P3, P4, E1, E2, E3, L1, L2, SM1, W1, W2, S1, D1, D2, R1, I1];

const BIG_PROPOSAL = buildProposal({
  proposalId: "prop_3f9a1c27d0b4",
  newNotePath: RAFT,
  createdAt: "2026-12-02T03:41:17.204518+00:00",
  analysisRunId: "run_8c41e2a95f30",
  sections: BIG_SECTIONS,
  pairs: BIG_PAIRS
});

/** 旧数据（加互链规则之前）：任务计数里没有 links_* 这几个键，用户库里那份 29 条的提案就是这样。 */
const BIG: PreviewScenario = {
  id: "big",
  proposal: BIG_PROPOSAL,
  job: analysisJob(BIG_PROPOSAL, {
    sections_eligible: 15,
    sections_over_limit: 0,
    sections_recalled: 15,
    sections_without_candidates: 0,
    sections_judged: 15,
    judge_failed_sections: 0,
    judge_failed_pairs: 0,
    ...itemCounts(BIG_PROPOSAL)
  }),
  open: { link: 10, merge: 6, supersede: 18 },
  decisions: {
    6: { decision: "approve", edit: "补充：etcd 里对应的是 `raftLog.maybeAppend`，冲突位置由 `findConflict` 找出来。" },
    18: { decision: "approve" },
    39: { decision: "approve" }
  },
  checkedLinks: [
    { ordinal: 3 },
    { ordinal: 10, note: "回退时用到的 RejectHint 在 Probe 状态里" },
    { ordinal: 12 },
    { ordinal: 28 },
    { ordinal: 36 }
  ],
  staleOnDecision: { 28: "old_note_changed" },
  writeOutcomes: {
    36: { status: "stale", status_detail: "step_stale" },
    39: { status: "failed", status_detail: "step_failed:anchor_mismatch" }
  }
};

// ================================================================ 场景 ruled：同一篇笔记，加了互链规则之后

/**
 * 同样 15 节、每节 3 个候选 = 45 对，加了规则之后：要决定 3（合并 2、取代 1）+ 互链 3 + 不动 19 + 没法自动改 2
 * = 27 条进提案，另外 18 对建议过互链、按规则没有提（任务计数里的 links_*，2 + 9 + 1 + 6）。
 * 从 big 的 45 对里挑：不动的 14 对、编译失败的 2 对、合并 2 对、取代 1 对、互链 3 对，再把 big 里 5 对把握低的互链
 * 改判成不动（RULED_AS_NONE）；序号重新从 0 排。
 */
const RULED_AS_NONE: Record<number, string> = {
  13: "新章节讲 Raft 只提交当前任期的条目，DDIA 这一节在抽象层面讨论全序广播，两节之间没有要处理的关系。",
  23: "旧方案草稿讲快照什么时候触发，新章节讲快照怎么发给落后的节点，话题不同。",
  25: "新章节讲打快照期间还能不能写，旧章节讲 fsync 的代价，内容没有重叠。",
  34: "批量发送和组提交只是思路相近，具体内容没有重叠，不需要关联。",
  42: "小结和面试问答只是话题相近，旧笔记的追问已经有别的章节回答，不需要处理。"
};
const RULED_KEEP = new Set([
  0, 2, 4, 5, 6, 8, 10, 11, 14, 16, 17, 18, 20, 26, 28, 29, 32, 38, 39, 40, 43, 44,
  ...Object.keys(RULED_AS_NONE).map(Number)
]);
const RULED_ORDINAL = new Map<number, number>();
const RULED_PAIRS: PairSpec[] = BIG_PAIRS
  .filter((pair) => RULED_KEEP.has(pair.ordinal))
  .map((pair, index) => {
    RULED_ORDINAL.set(pair.ordinal, index);
    const asNone = RULED_AS_NONE[pair.ordinal];
    return asNone === undefined
      ? { ...pair, ordinal: index }
      : { ...pair, ordinal: index, relation: "none", reason: asNone, evidence: [] };
  });

function ruled(bigOrdinal: number): number {
  const ordinal = RULED_ORDINAL.get(bigOrdinal);
  if (ordinal === undefined) {
    throw new Error(`夹具错误：ruled 里没有 big 的序号 ${bigOrdinal}`);
  }
  return ordinal;
}

const RULED_PROPOSAL = buildProposal({
  proposalId: "prop_51d0e8a3b6c2",
  newNotePath: RAFT,
  createdAt: "2026-12-02T09:12:44.681220+00:00",
  analysisRunId: "run_e27b9c04d1a8",
  sections: BIG_SECTIONS,
  pairs: RULED_PAIRS
});

{
  const count = (relation: string, status: ItemStatus): number => RULED_PROPOSAL.items
    .filter((item) => item.status === status && (relation === "*" || item.relation === relation)).length;
  const decide = count("merge", "pending") + count("supersede", "pending");
  const sum = decide + count("link", "pending") + count("*", "recorded") + count("*", "failed") + 18;
  if (decide !== 3 || count("link", "pending") !== 3 || count("*", "recorded") !== 19 || count("*", "failed") !== 2 || sum !== 45) {
    throw new Error(`夹具错误：ruled 的数对不上（要决定 ${decide}、互链 ${count("link", "pending")}、不动 ${count("*", "recorded")}、没法自动改 ${count("*", "failed")}，合计 ${sum}）`);
  }
}

const RULED: PreviewScenario = {
  id: "ruled",
  proposal: RULED_PROPOSAL,
  job: analysisJob(RULED_PROPOSAL, {
    sections_eligible: 15,
    sections_over_limit: 0,
    sections_recalled: 15,
    sections_without_candidates: 0,
    sections_judged: 15,
    judge_failed_sections: 0,
    judge_failed_pairs: 0,
    links_already_linked: 2,
    links_low_confidence: 9,
    links_diary: 1,
    links_same_old_note: 6,
    links_min_confidence_pct: 60,
    ...itemCounts(RULED_PROPOSAL)
  }),
  open: { link: ruled(10), merge: ruled(6), supersede: ruled(18) },
  decisions: {
    [ruled(6)]: { decision: "approve", edit: "补充：etcd 里对应的是 `raftLog.maybeAppend`，冲突位置由 `findConflict` 找出来。" },
    [ruled(18)]: { decision: "skip" },
    [ruled(39)]: { decision: "reject" }
  },
  checkedLinks: [{ ordinal: ruled(10) }, { ordinal: ruled(28) }],
  staleOnDecision: { [ruled(28)]: "old_note_changed" },
  writeOutcomes: {}
};

// ================================================================ 场景 selected、select-failed：规则之后整篇再挑一遍（W13）

/**
 * 互链条目的理由换成“固定前缀 + 一句话”（前缀由方向定：读这一节时 / 读旧笔记那一节时）。
 * ruled 里留下的 3 条互链两个方向都有；没在表里的互链保持原样（它们不在清单里，是编译失败的）。
 */
const SELECT_GAINS: Record<number, string> = {
  [ruled(10)]: "读这一节时：回退找一致点用到的 RejectHint，点过去能看到 Probe 状态下 etcd 是怎么用它的。",
  [ruled(28)]: "读旧笔记那一节时：这条复盘里先删后加的坑，点过去能看到新章节讲的“替换节点要先加后删”。",
  [ruled(40)]: "读这一节时：点过去能看到 etcd 里 ReadIndex 请求在 follower 上是怎么转发给 leader 的。"
};
const SELECTED_PAIRS: PairSpec[] = RULED_PAIRS.map((pair) => (
  SELECT_GAINS[pair.ordinal] === undefined ? pair : { ...pair, reason: SELECT_GAINS[pair.ordinal] }
));
const SELECTED_PROPOSAL = buildProposal({
  proposalId: "prop_7be2c91d4a30",
  newNotePath: RAFT,
  createdAt: "2026-12-07T02:20:31.402715+00:00",
  analysisRunId: "run_4d18a6f9e072",
  sections: BIG_SECTIONS,
  pairs: SELECTED_PAIRS
});
const SELECT_BASE_COUNTS = {
  sections_eligible: 15,
  sections_over_limit: 0,
  sections_recalled: 15,
  sections_without_candidates: 0,
  sections_judged: 15,
  judge_failed_sections: 0,
  judge_failed_pairs: 0,
  links_already_linked: 2,
  links_low_confidence: 9,
  links_diary: 1,
  links_same_old_note: 6,
  links_min_confidence_pct: 60
};

/** 取舍做成了：过了规则的互链 5 对，留 3 对、没留 2 对（总数 = 45 条 + 2）。 */
const SELECTED: PreviewScenario = {
  ...RULED,
  id: "selected",
  proposal: SELECTED_PROPOSAL,
  job: analysisJob(SELECTED_PROPOSAL, {
    ...SELECT_BASE_COUNTS,
    links_select_on: 1,
    links_select_input: 5,
    links_not_selected: 2,
    links_select_failed: 0,
    ...itemCounts(SELECTED_PROPOSAL)
  })
};

/** 取舍失败、退回按规则留下的清单：面板说一句，互链条目的理由是判断器原来的话（没有前缀）。 */
const SELECT_FAILED: PreviewScenario = {
  ...RULED,
  id: "select-failed",
  proposal: RULED_PROPOSAL,
  job: analysisJob(RULED_PROPOSAL, {
    ...SELECT_BASE_COUNTS,
    links_select_on: 1,
    links_select_input: 5,
    links_not_selected: 0,
    links_select_failed: 1,
    ...itemCounts(RULED_PROPOSAL)
  })
};

// ================================================================ 场景 small：一篇短笔记，3 条待审

const GIT_CHOICE = "工具链/Git/变基与合并的选择.md";
const GIT_BASICS = "工具链/Git/Git 常用操作.md";
const GIT_COMMITS = "工具链/Git/提交信息规范.md";
const REVIEW_FLOW = "团队规范/代码评审流程.md";

const G1 = sec(GIT_CHOICE, "变基与合并的选择 > 什么时候用 rebase", md(
  "## 什么时候用 rebase",
  "",
  "团队里约定的规则，记下来免得每次都重新争论：",
  "",
  "- **自己的、还没推送的分支**：随便 rebase，保持提交历史是一条直线，评审的人看起来清楚。",
  "- **已经推送、但只有自己在用的分支**：可以 rebase，推送时用 `git push --force-with-lease`，不要用 `--force`。前者会检查远端分支是不是还停在你上次拉取的位置，别人推过新提交就会拒绝，避免把别人的提交覆盖掉。",
  "- **多人共用的分支（main、release/*）**：只 merge，不 rebase。改写公共历史会让所有人本地的分支和远端对不上。",
  "",
  "从 main 同步最新代码到自己的功能分支时，用 `git pull --rebase` 而不是默认的 merge，避免功能分支上出现一堆 “Merge branch 'main'” 的提交。可以设成默认：`git config --global pull.rebase true`。",
  "",
  "rebase 过程中遇到冲突，解决后 `git add` 再 `git rebase --continue`；搞乱了就 `git rebase --abort` 回到开始之前的状态。"
));

const G2 = sec(GIT_CHOICE, "变基与合并的选择 > 交互式变基整理提交", md(
  "## 交互式变基整理提交",
  "",
  "提 PR 之前用 `git rebase -i main` 把本地零碎的提交整理一下。编辑器里每行一个提交，常用的几个指令：",
  "",
  "- `pick`：保留；",
  "- `reword`：保留，但改提交信息；",
  "- `squash` / `fixup`：并到上一个提交里，前者合并提交信息，后者丢掉自己的提交信息；",
  "- `drop`：删掉这个提交。",
  "",
  "配合 `git commit --fixup <提交>` 更方便：开发中发现前面某个提交有问题，修好后用 `--fixup` 提交，最后 `git rebase -i --autosquash main` 会自动把它排到目标提交后面并标成 fixup。",
  "",
  "整理的目标是每个提交都能独立编译、通过测试，并且只做一件事，这样评审可以逐个提交看，出问题时 `git bisect` 也能准确定位。"
));

const GO1 = sec(GIT_BASICS, "Git 常用操作 > 变基", md(
  "## 变基",
  "",
  "`git rebase main`：把当前分支的提交“摘下来”，在 main 的最新提交上重新应用一遍。效果是历史变成一条直线，但每个提交的哈希都会变。",
  "",
  "常用命令：",
  "",
  "- `git rebase main`：基于 main 变基；",
  "- `git rebase --continue`：解决冲突并 `git add` 之后继续；",
  "- `git rebase --abort`：放弃，回到变基之前；",
  "- `git pull --rebase`：拉取时用变基代替合并。",
  "",
  "黄金法则：不要对已经推送到公共分支的提交做变基。",
  "",
  "推送变基后的分支需要强制推送。如果只想改最近一个提交，用 `git commit --amend` 更简单。"
));

const GO2 = sec(REVIEW_FLOW, "代码评审流程 > 合并前的检查", md(
  "## 合并前的检查",
  "",
  "PR 合并到 main 之前必须满足：",
  "",
  "1. 至少一位评审人批准，涉及数据库变更的需要 DBA 批准；",
  "2. CI 全部通过（单元测试、lint、构建）；",
  "3. 分支已经基于最新的 main（落后时先同步，由作者负责解决冲突）；",
  "4. 提交历史整理过：没有 “fix typo”“wip” 这类提交，每个提交信息符合规范。",
  "",
  "合并方式统一用 “Rebase and merge”，保持 main 的线性历史；不允许 “Create a merge commit”。",
  "",
  "紧急修复可以先合并后补评审，但要在 PR 描述里写明原因，并在 24 小时内补齐。",
  "",
  "评审人看到提交历史太乱，可以直接要求作者整理后再看。"
));

const GO3 = sec(GIT_COMMITS, "提交信息规范 > 一个提交只做一件事", md(
  "## 一个提交只做一件事",
  "",
  "原子提交：每个提交只包含一个逻辑上的改动。重构和功能改动分开提交，格式化和逻辑修改分开提交，依赖升级也单独成一个提交。",
  "",
  "好处：",
  "",
  "- 评审的时候每个提交都容易看懂；",
  "- 回滚时可以只撤销有问题的那一个改动，`git revert` 不会顺带撤掉无关的修改；",
  "- `git bisect` 定位问题时，找到的提交范围小，一眼就能看出原因；",
  "- 挑选提交到其他分支（`git cherry-pick`）时，不会带上不想要的改动。",
  "",
  "判断标准：如果提交信息里需要用“和”“顺便”连接两件事，通常就应该拆成两个提交。开发过程中不必太讲究，提交 PR 之前再用交互式变基整理，让每个提交都能单独通过测试。"
));

const SMALL_PROPOSAL = buildProposal({
    proposalId: "prop_a07d52e1c9f8",
    newNotePath: GIT_CHOICE,
    createdAt: "2026-12-01T13:05:52.871003+00:00",
    analysisRunId: "run_1d93b07ac2e4",
    sections: [G1, G2, GO1, GO2, GO3],
    pairs: [
      { ordinal: 0, relation: "merge", newSection: G1, oldSection: GO1, confidence: 0.84,
        reason: "两节都在讲 rebase 的用法，新章节按分支类型给出了什么时候能 rebase、怎么安全地强制推送，比旧章节的命令清单更完整，适合并进旧笔记。",
        evidence: [["new", "推送时用 `git push --force-with-lease`，不要用 `--force`"], ["old", "推送变基后的分支需要强制推送"]] },
      { ordinal: 1, relation: "link", newSection: G1, oldSection: GO2, confidence: 0.67,
        reason: "评审流程要求分支基于最新 main、统一用 Rebase and merge，和新章节约定的同步方式相关。",
        evidence: [["new", "用 `git pull --rebase` 而不是默认的 merge"], ["old", "合并方式统一用 “Rebase and merge”"]] },
      { ordinal: 2, relation: "link", newSection: G2, oldSection: GO3, confidence: 0.79,
        reason: "旧章节说提交 PR 之前再用交互式变基整理，新章节讲的正是交互式变基怎么用。",
        evidence: [["new", "整理的目标是每个提交都能独立编译、通过测试，并且只做一件事"], ["old", "提交 PR 之前再用交互式变基整理"]] }
    ]
});

/** 任务取不到（假后端回 404）：面板照常审阅，不显示任务的计数。 */
const SMALL: PreviewScenario = {
  id: "small",
  proposal: SMALL_PROPOSAL,
  job: null,
  open: { link: 1, merge: 0 },
  decisions: {
    0: { decision: "approve" }
  },
  checkedLinks: [{ ordinal: 1 }],
  staleOnDecision: {},
  writeOutcomes: {}
};

// ================================================================ 场景 links-only：只有互链 4 条，没有要决定的

const LINKS_ONLY_PROPOSAL = buildProposal({
  proposalId: "prop_c4e19a7b2d05",
  newNotePath: GIT_CHOICE,
  createdAt: "2026-12-02T10:26:03.118540+00:00",
  analysisRunId: "run_7a0f3e61c9b2",
  sections: [G1, G2, GO1, GO2, GO3],
  pairs: [
    { ordinal: 0, relation: "link", newSection: G1, oldSection: GO1, confidence: 0.71,
      reason: "旧章节列了变基的常用命令和黄金法则，新章节按分支类型说清什么时候能变基，两边可以互相参考。",
      evidence: [["new", "只 merge，不 rebase"], ["old", "黄金法则：不要对已经推送到公共分支的提交做变基。"]] },
    { ordinal: 1, relation: "link", newSection: G1, oldSection: GO2, confidence: 0.67,
      reason: "评审流程要求分支基于最新 main、统一用 Rebase and merge，和新章节约定的同步方式相关。",
      evidence: [["new", "用 `git pull --rebase` 而不是默认的 merge"], ["old", "合并方式统一用 “Rebase and merge”"]] },
    { ordinal: 2, relation: "link", newSection: G2, oldSection: GO2, confidence: 0.69,
      reason: "评审流程要求合并前整理好提交历史，新章节讲的正是怎么用交互式变基整理提交。",
      evidence: [["new", "提 PR 之前用 `git rebase -i main` 把本地零碎的提交整理一下"], ["old", "提交历史整理过：没有 “fix typo”“wip” 这类提交"]] },
    { ordinal: 3, relation: "link", newSection: G2, oldSection: GO3, confidence: 0.79,
      reason: "旧章节说提交 PR 之前再用交互式变基整理，新章节讲的正是交互式变基怎么用。",
      evidence: [["new", "整理的目标是每个提交都能独立编译、通过测试，并且只做一件事"], ["old", "提交 PR 之前再用交互式变基整理"]] }
  ]
});

const LINKS_ONLY: PreviewScenario = {
  id: "links-only",
  proposal: LINKS_ONLY_PROPOSAL,
  job: analysisJob(LINKS_ONLY_PROPOSAL, {
    sections_eligible: 2,
    sections_over_limit: 0,
    sections_recalled: 2,
    sections_without_candidates: 0,
    sections_judged: 2,
    judge_failed_sections: 0,
    judge_failed_pairs: 0,
    ...itemCounts(LINKS_ONLY_PROPOSAL)
  }),
  open: { link: 2 },
  decisions: {},
  checkedLinks: [{ ordinal: 0 }, { ordinal: 3, note: "一个讲团队约定，一个讲具体操作" }],
  staleOnDecision: {},
  writeOutcomes: {}
};

export const SCENARIOS: Record<ScenarioId, PreviewScenario> = {
  big: BIG,
  ruled: RULED,
  selected: SELECTED,
  "select-failed": SELECT_FAILED,
  small: SMALL,
  "links-only": LINKS_ONLY
};
