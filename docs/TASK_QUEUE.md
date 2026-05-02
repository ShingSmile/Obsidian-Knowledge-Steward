# TASK_QUEUE

本文件是会话级任务的唯一队列来源。
所有新会话必须先绑定本文件中的一个任务项，再开始执行。

## Queue Rules

- 一个会话只能绑定一个 `scope=medium` 的任务项。
- `small` 任务只能作为当前任务的伴随改动或 `derived_tasks` 存在，不能单独开启一个新会话。
- `large` 任务必须先拆分为多个 `medium` 任务后才能开工。
- 会话结束后必须同步更新本文件与 [docs/SESSION_LOG.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/SESSION_LOG.md)。
- 新会话默认读取顺序为：
  1. [docs/TASK_QUEUE.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/TASK_QUEUE.md)
  2. [docs/CURRENT_STATE.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/CURRENT_STATE.md)
  3. [docs/SESSION_LOG.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/SESSION_LOG.md) 中最近相关记录
  4. 相关代码入口文件

## Archive

- 2026-03-23 拆分前的完整任务队列快照已归档到：
  [docs/archive/task_queue/TASK_QUEUE_20260323_pre_split.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/archive/task_queue/TASK_QUEUE_20260323_pre_split.md)
- 2026-04-24 从主文件移出的旧完成 / 吸收任务块归档到：
  [docs/archive/task_queue/TASK_QUEUE_20260424_pruned_from_active.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/archive/task_queue/TASK_QUEUE_20260424_pruned_from_active.md)
- 2026-05-01 从主文件移出的已完成 ask benchmark / benchmark governance 任务归档到：
  [docs/archive/task_queue/TASK_QUEUE_20260501_completed_ask_benchmark.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/archive/task_queue/TASK_QUEUE_20260501_completed_ask_benchmark.md)
- 主文件从本次起只保留活跃 / 最近内容；更早的完成任务统一去 archive 查。

## Active Backlog

### TASK-074

- `task_id`: `TASK-074`
- `session_id`: `SES-20260502-02`
- `title`: 修正 v2 section/chunk sizing、pseudo-section、overlap 与 local heading metadata
- `category`: `Retrieval`
- `priority`: `P1`
- `status`: `completed`
- `scope`: `medium`
- `goal`: 在原 `local_heading_path` 修复基础上，同步调整 v2 Section / Chunk 默认 sizing，支持大 Section 无子标题时按段落生成 pseudo-section、超大 chunk block 切分与 Section-local overlap，并让 retrieval / metric / assembly / render / tools 全部通过 `local_heading_path or heading_path` 兜底；v1 完全不变。
- `out_of_scope`:
  - 不动 v1 chunking / schema / FTS / retrieval
  - 不引入新的 `LocalLocatorExact*` metric，直接切换现有 `LocatorExact*` 口径
  - 不修改 `ask_benchmark_dataset` 的 locator schema
  - 不在 grounded-answer prompt 中同时暴露 section heading 与 local heading
  - 不做 plugin / UI 改造（插件读到的 `heading_path` 字段值变得更精确，schema 不变）
  - 不在迁移钩子里 auto-fill 旧 v2 行；强制要求 `--build-v2-index` 重建
  - 不重跑 answer benchmark（属于 `TASK-073` 范围）
  - 不引入真实 token tokenizer，阈值继续按字符近似
  - 不做句子级切分或完整 Markdown AST 级代码块 / 表格保护
- `acceptance_criteria`:
  - `SectionChunkingConfig` 默认值改为 `section_min_chars=300 / section_max_chars=1500 / chunk_min_chars=150 / chunk_max_chars=750 / chunk_overlap_chars=40`
  - 大 Section 无可用子标题时生成 `is_pseudo=True` 的 paragraph/list pseudo-section，不跨 heading boundary
  - 超大 chunk block 会继续切分，chunk overlap 为 `40` chars 且不跨 Section；overlap 不影响 `local_heading_path`
  - `SectionV2.member_heading_paths / is_pseudo / pseudo_ordinal / source_heading_path` 与 `SectionChunkV2.local_heading_path / overlap_prefix_chars` 落地，schema 升至 `v10`
  - parser 在合并触发时 `chunk.local_heading_path` 指向 anchor 所在 sibling；未合并 / preamble 情况符合 spec §1 的派生规则
  - v2 retrieval (FTS / vector / hybrid) 返回的 `RetrievedChunkCandidate.local_heading_path` 与库内一致；v1 返回 `None`
  - `candidate_matches_locator` 改为 `local_heading_path or heading_path` 兜底，三条新增 metric case 全部通过
  - grounded-answer prompt 与 `ask_tools.py` / `backlinks.py` 全部通过 local heading 兜底
  - retrieval benchmark `bge-m3:latest` 38-case 重跑：v2 `hybrid_rrf evidence Recall@10 ≥ 0.9737`、`LocatorExact@10 ≥ 0.95`、差值 `≤ 0.03`；v1 三项指标变动 `≤ 0.005`
  - backend 全量 `../.conda/knowledge-steward/bin/python -m unittest discover -s tests` 通过；新增 parser / store / retrieval / render / tools / metric 覆盖
  - 默认 `chunking_strategy` 仍为 `v1_heading`
- `depends_on`:
  - `TASK-069`
  - `TASK-070`
  - `TASK-071`
- `related_files`:
  - `backend/app/indexing/parser.py`
  - `backend/app/indexing/models.py`
  - `backend/app/indexing/store.py`
  - `backend/app/contracts/workflow.py`
  - `backend/app/retrieval/sqlite_fts.py`
  - `backend/app/benchmark/ask_retrieval_metrics.py`
  - `backend/app/context/assembly.py`
  - `backend/app/context/render.py`
  - `backend/app/tools/ask_tools.py`
  - `backend/app/tools/backlinks.py`
- `derived_tasks`:
  - `small`: 在 `assembly_metadata.expansion_trace` 增加 `selected_local_heading_path` 字段，方便 debug 与 artifact 解读
- `notes`: 由 `TASK-072` 收尾时在 `bge-m3:latest` artifact 中暴露的 v2 `LocatorExact@10=0.8158` 触发；`SES-20260501-03` 已完成第一版 local-heading spec ([docs/superpowers/specs/2026-05-01-task-074-v2-local-heading-path-design.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/superpowers/specs/2026-05-01-task-074-v2-local-heading-path-design.md)，commit `48073f4`) 与 implementation plan ([docs/superpowers/plans/2026-05-01-task-074-v2-local-heading-path.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/superpowers/plans/2026-05-01-task-074-v2-local-heading-path.md)，commit `ce8b2c0`，13 个 TDD task)，并在 `.worktrees/task-074-local-heading-path/`（分支 `feature/task-074-local-heading-path`，从 `ce8b2c0` 派出）建立隔离工作区。2026-05-02 用户确认把 sizing / pseudo-section / chunk split / overlap 与 local-heading metadata 合并进同一实现范围，新修订 spec 为 [docs/superpowers/specs/2026-05-02-task-074-v2-sizing-pseudo-overlap-local-heading-design.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/superpowers/specs/2026-05-02-task-074-v2-sizing-pseudo-overlap-local-heading-design.md)，新 implementation plan 为 [docs/superpowers/plans/2026-05-02-task-074-v2-sizing-pseudo-overlap-local-heading.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/superpowers/plans/2026-05-02-task-074-v2-sizing-pseudo-overlap-local-heading.md)。`SES-20260502-02` 已完成 implementation：schema 升至 `v10`，v2 Section/Chunk 默认阈值改为 `300/1500` 与 `150/750` chars，支持 pseudo-section、chunk split、40 chars Section-local overlap、`member_heading_paths / local_heading_path / selected_local_heading_path` 与 downstream `local_heading_path or heading_path` 兜底；backend 全量 `447` tests 与 `git diff --check` 通过。retrieval benchmark smoke 已用 `/private/tmp/task074-knowledge_steward.sqlite3` 临时 DB 完成 v2 index ingest，但 sandbox 与非 sandbox 下 `ollama/bge-m3:latest` 均返回 `all_embedding_providers_failed`，因此未产出 TASK-074 retrieval A/B artifact；默认策略仍为 `v1_heading`，默认切换需另开决策并先补跑 benchmark。

### TASK-031

- `task_id`: `TASK-031`
- `session_id`:
- `title`: 为本地写回成功但 `/workflows/resume` 失败补跨会话恢复入口
- `category`: `Plugin`
- `priority`: `P2`
- `status`: `planned`
- `scope`: `medium`
- `goal`: 在插件已经能保留 `pendingWritebackResult` 的前提下，把“本地写回已成功但后端审计 / checkpoint 记账失败”的恢复入口从面板内存态提升为跨会话可恢复控制面。
- `out_of_scope`:
  - 不做后台自动重试或常驻同步守护进程
  - 不做自动回滚本地写回
  - 不处理多设备或多 Vault 间的冲突合并
- `acceptance_criteria`:
  - 本地写回成功但 resume 失败后，插件能持久化一条可恢复的待同步记录
  - 重启插件或重新打开面板后，用户仍可对这条记录执行“只同步后端审计 / checkpoint，不重复写回”
  - 后端会对 stale / mismatched proposal 做安全拒绝，避免错误补记
  - 有最小测试或构建验证覆盖持久化恢复与重复写回防护分支
- `depends_on`:
  - `TASK-019`
  - `TASK-030`
- `related_files`:
  - `plugin/src/views/KnowledgeStewardView.ts`
  - `plugin/src/main.ts`
  - `plugin/src/contracts.ts`
  - `plugin/src/writeback/applyProposalWriteback.ts`
  - `backend/app/services/resume_workflow.py`
  - `backend/app/main.py`
  - `backend/tests/test_resume_workflow.py`
- `derived_tasks`:
  - `small: 为跨会话待同步记录增加过期清理或“已同步”自动收口，避免本地恢复列表长期堆积`
- `notes`: 当前实现只在面板内存里保留 `pendingWritebackResult`；一旦插件重启或上下文丢失，用户就失去“只补后端记账、不重复执行 patch”的恢复入口。这个问题直接关系到审计可信度和副作用幂等，已经不适合继续放在 `small` 里。2026-03-17 在 `TASK-034` 中重新对齐《初步实现指南》后，本任务被明确后移：它不属于当前要先补齐的剩余 P0，也不属于当前只保留的前三个 P1，因此优先级降到 `P2`，待 guide-first MVP 首版收口后再推进。

### TASK-032

- `task_id`: `TASK-032`
- `session_id`:
- `title`: 为 scoped ingest 落地增量 FTS 同步策略
- `category`: `Retrieval`
- `priority`: `P2`
- `status`: `planned`
- `scope`: `medium`
- `goal`: 让 scoped ingest 不再每次都整库重建 `chunk_fts`，把 note 级同步真正收敛为“局部写库 + 局部 FTS 刷新”的可持续路径。
- `out_of_scope`:
  - 不接入向量索引或 hybrid retrieval
  - 不做完整性能 dashboard
  - 不顺手实现写回后自动触发 scoped ingest
- `acceptance_criteria`:
  - scoped ingest 只重建或刷新受影响 note / chunk 的 FTS 文档，而不是整库重建
  - 全量 ingest 入口仍保持可用，且不会因增量策略回退
  - FTS 查询在新增、替换和删除 chunk 后仍保持一致
  - 有最小测试覆盖 scoped ingest 下的 FTS 命中与旧文档清理
- `depends_on`:
  - `TASK-026`
- `related_files`:
  - `backend/app/indexing/store.py`
  - `backend/app/indexing/ingest.py`
  - `backend/app/retrieval/sqlite_fts.py`
  - `backend/tests/test_indexing_ingest.py`
  - `backend/tests/test_retrieval_fts.py`
- `derived_tasks`:
  - `small: 为 \`python -m app.indexing.ingest\` 增加 scoped 参数，便于脱离 API 复现增量 ingest`
  - `small: 为 scoped ingest 记录最小 FTS 刷新耗时，便于后续判断是否还需更细粒度优化`
- `notes`: `TASK-026` 虽然让 scoped ingest 真正可用了，但当前 `backend/app/indexing/ingest.py` 仍在任何 scoped note 更新后整库执行 `rebuild_chunk_fts_index(connection)`。在 scoped ingest 即将被写回链路复用的前提下，这已经不是单纯的“成本评估”问题，而是决定 scoped ingest 是否值得持续作为主路径使用的结构性问题。2026-03-17 在 `TASK-034` 中重新审视《初步实现指南》后，本任务被后移：当前 interview-first P0 先补向量检索、hybrid retrieval 和 eval baseline，更细的 FTS 增量同步留到之后处理。

### TASK-063

- `task_id`: `TASK-063`
- `session_id`:
- `title`: 抽取 `LLMWithToolsRunner` 通用 ReAct 层并切换 ask 链路使用 runner
- `category`: `Backend`
- `priority`: `P1`
- `status`: `planned`
- `scope`: `medium`
- `goal`: 把 [backend/app/graphs/ask_graph.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/graphs/ask_graph.py) 与 [backend/app/services/ask.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/services/ask.py) 中既有的 ReAct 循环代码等价迁移为独立的 `LLMWithToolsRunner` 通用层，作为后续 skill 机制（`TASK-064` ~ `TASK-067`）的执行底座。本任务不改 ask 对外行为，不改 prompt，不改 contract；只把执行机制抽出来，让 skill_apply 和 ask 可以共享一份 ReAct 实现。
- `out_of_scope`:
  - 不引入 skill 概念或 skill 数据结构
  - 不修改 ask 对外 schema 或 prompt
  - 不引入 streaming
  - 不顺手重构既有 guardrail / faithfulness 链路
- `acceptance_criteria`:
  - 新增 `backend/app/runtime/llm_with_tools_runner.py`（或等价位置），承载 `LLMWithToolsRunner`
  - ask 链路切回到使用 runner 的实现，`tests.test_ask_workflow` 全套不回归
  - runner 提供独立单元测试，覆盖至少 4 个分支：normal exit、no tool call、tool error fallback、max rounds reached
  - runner 暴露的 trace hook 必须支持 caller 注入额外元数据（为下游 skill_apply 的 `skill_name / skill_version / decisions` 字段预留入口）
- `depends_on`:
  - `TASK-049`
  - `TASK-046`
- `related_files`:
  - `backend/app/graphs/ask_graph.py`
  - `backend/app/services/ask.py`
  - `backend/app/runtime/llm_with_tools_runner.py`
  - `backend/tests/test_ask_workflow.py`
  - `docs/superpowers/specs/2026-04-26-skill-mechanism-design.md`
- `derived_tasks`:
- `notes`: 这是 `2026-04-26 skill mechanism design` 的第 1 步，不抽 runner 后续 4 个任务都得自己复制一份 ReAct 代码，迁移阻力会扩散。spec 完整说明见 [docs/superpowers/specs/2026-04-26-skill-mechanism-design.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/superpowers/specs/2026-04-26-skill-mechanism-design.md) §5.3 与 §6.TASK-063；新会话先按 `project-session-governor` 流程读 governance 文档，再读 spec 中本 task 的 section。

### TASK-064

- `task_id`: `TASK-064`
- `session_id`:
- `title`: 引入 skill 数据结构、内置 demo skill 与 ingest `skill_apply` 节点骨架
- `category`: `Backend`
- `priority`: `P1`
- `status`: `planned`
- `scope`: `medium`
- `goal`: 在 `TASK-063` 抽出的 runner 之上，建立 skill 机制最小骨架：定义 `SkillSpec` 数据结构与 builtin skill loader / registry，新增 1 条无工具的 demo skill `frontmatter_completeness`，并在 [backend/app/graphs/ingest_graph.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/graphs/ingest_graph.py) 增加 `skill_apply` 节点把 demo skill 跑通，同时让 runner trace 输出 `skill_name / skill_version / selected_skills / per_skill_status`。本任务只做最小闭环，不放开工具调用，不迁移既有 governance 规则。
- `out_of_scope`:
  - 不引入 governance summary / dedup / LLM 二次筛
  - 不迁移既有 INGEST_STEWARD 硬编码 finding（在 `TASK-067` 完成）
  - 不放开 skill 的 tool 调用（`SkillSpec.allowed_tools` 在本任务内强制为空，runner 拒绝任何 tool 调用并落 trace）
  - 不实现 skill selector LLM；调用方显式传入 skill name 列表
  - 不实现用户自定义 skill 加载入口
- `acceptance_criteria`:
  - 新增 `backend/app/skills/` 模块，至少包含 `skill_spec.py` / `loader.py` / `registry.py`
  - `backend/app/skills/builtin/frontmatter_completeness/skill.md` 含完整 frontmatter（按 spec §5.1 字段）与 instruction body
  - 在 ingest 链路新增 `skill_apply` 节点，调用 runner 执行 demo skill，并写入 `frontmatter_missing` 类型 `GovernanceFinding`
  - runner 的 trace 必须包含 `skill_name / skill_version / selected_skills / per_skill_status`
  - 单元测试覆盖：skill loader、registry lookup、skill_apply 节点的成功 / 失败 / fail-soft 分支
  - ingest 链路既有测试不回归
- `depends_on`:
  - `TASK-063`
- `related_files`:
  - `backend/app/skills/skill_spec.py`
  - `backend/app/skills/loader.py`
  - `backend/app/skills/registry.py`
  - `backend/app/skills/builtin/frontmatter_completeness/skill.md`
  - `backend/app/graphs/ingest_graph.py`
  - `backend/app/contracts/workflow.py`
  - `backend/app/services/ingest_proposal.py`
  - `backend/tests/test_ingest_workflow.py`
  - `docs/superpowers/specs/2026-04-26-skill-mechanism-design.md`
- `derived_tasks`:
- `notes`: 这是 `2026-04-26 skill mechanism design` 的第 2 步。trace 字段（来自原拟 `TASK-068` 的 trace 部分）已并入本任务，避免单独留 small。spec 完整说明见 [docs/superpowers/specs/2026-04-26-skill-mechanism-design.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/superpowers/specs/2026-04-26-skill-mechanism-design.md) §5.1 / §5.3 与 §6.TASK-064。

### TASK-065

- `task_id`: `TASK-065`
- `session_id`:
- `title`: 落地 v1 全量：3 条无工具 governance / review skill + governance_summary / digest_summary 节点
- `category`: `Backend`
- `priority`: `P1`
- `status`: `planned`
- `scope`: `medium`
- `goal`: 在 `TASK-064` 的骨架之上完成 v1 完整闭环：新增 3 条无工具内置 skill（`structural_governance` / `content_leftover_tasks` / `weekly_review_summary`），在 ingest 链路加 `governance_summary` 节点、digest 链路加 `digest_summary` 节点，按 spec §5.4 实现「dedup → LLM 二次筛 → raw_findings + governance_report_markdown 双产出」，并保证 LLM summary 失败时 fail-soft 不阻塞 proposal 流程。
- `out_of_scope`:
  - 不放开 skill 的 tool 调用（`TASK-066` 完成）
  - 不迁移既有 INGEST_STEWARD 硬编码 finding（`TASK-067` 完成）
  - 不重构 digest 整体形态；本任务只插入 summary 节点
  - 不在插件层做 UI 集成
  - 不引入外部 LLM judge / scorer
- `acceptance_criteria`:
  - 新增 `backend/app/skills/builtin/structural_governance/skill.md`、`content_leftover_tasks/skill.md`、`weekly_review_summary/skill.md`，每条 skill 都有最小快照测试
  - ingest 链路新增 `governance_summary` 节点，输出 `raw_findings: list[GovernanceFinding]`、`governance_report_markdown: str`、`summary_status: ok|failed|skipped`
  - digest 链路新增 `digest_summary` 节点，复用 governance summary 实现（仅工作流标签不同）
  - LLM summary 失败、超时或 JSON 解析失败时 fail-soft，保留 raw findings 并标 `summary_status=failed`
  - `structural_governance` 仅基于显式存在 link 字段判断出入链缺失，不做相关性推断
  - proposal builder 仍只消费 raw findings 的 keep 集合，HITL 链路不被绕过
  - 单元测试覆盖：3 条 skill 的最小快照 + summary 节点的 ok / failed / skipped 三个分支
  - ingest / digest 链路既有测试不回归
- `depends_on`:
  - `TASK-064`
- `related_files`:
  - `backend/app/skills/builtin/structural_governance/skill.md`
  - `backend/app/skills/builtin/content_leftover_tasks/skill.md`
  - `backend/app/skills/builtin/weekly_review_summary/skill.md`
  - `backend/app/graphs/ingest_graph.py`
  - `backend/app/graphs/digest_graph.py`
  - `backend/app/services/ingest_proposal.py`
  - `backend/app/services/digest.py`
  - `backend/app/contracts/workflow.py`
  - `backend/tests/test_ingest_workflow.py`
  - `backend/tests/test_digest_workflow.py`
  - `docs/superpowers/specs/2026-04-26-skill-mechanism-design.md`
- `derived_tasks`:
- `notes`: 这是 `2026-04-26 skill mechanism design` 的第 3 步，本任务结束后 v1 闭环完成。spec 完整说明见 [docs/superpowers/specs/2026-04-26-skill-mechanism-design.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/superpowers/specs/2026-04-26-skill-mechanism-design.md) §5.4 与 §6.TASK-065。

### TASK-066

- `task_id`: `TASK-066`
- `session_id`:
- `title`: 放开 skill 的工具调用，落地 1 条 tool-using skill `related_notes_linker`
- `category`: `Backend`
- `priority`: `P1`
- `status`: `planned`
- `scope`: `medium`
- `goal`: 把 skill 从「LLM-only」升级为「LLM + 受限工具」，按 `SkillSpec.allowed_tools` 落地工具白名单，复用 ask 既有的 `search_notes` / `load_note_excerpt`，并新增一个 `search_related_notes` 工具（基于 hybrid retrieval，输入是笔记内容片段），让 `related_notes_linker` 能基于检索结果产出带 evidence 的 `missing_inbound_link` finding。
- `out_of_scope`:
  - 不引入用户自定义 skill 加载入口
  - 不引入 skill selector LLM；调用方仍显式传入 skill name 列表
  - 不修改既有 ask 工具的 schema
  - 不重构 hybrid retrieval 的对外接口
- `acceptance_criteria`:
  - `SkillSpec.allowed_tools` 在 runner 调用前被解析为 scoped tool registry view，**不**修改全局 `TOOL_REGISTRY`
  - 越权工具调用被 runner 拒绝并落 trace
  - 新增 `search_related_notes` 工具按 ask 既有 ToolSpec 风格定义，read_only 为 True
  - 新增 `backend/app/skills/builtin/related_notes_linker/skill.md`，allowed_tools 至少包含 `search_notes` / `load_note_excerpt` / `search_related_notes`
  - `related_notes_linker` 在 sample_vault 上能产出至少 1 条 `missing_inbound_link` finding，并附带 evidence chunk 引用
  - `governance_summary` 增加对带 evidence_chunk 的 finding 的 markdown 锚点展示规范
  - 单元测试覆盖：scoped registry 拒绝越权工具、tool-using skill 在 max_rounds 内正常收敛、finding payload 结构、`search_related_notes` 工具
  - backend 测试不回归
- `depends_on`:
  - `TASK-065`
- `related_files`:
  - `backend/app/skills/registry.py`
  - `backend/app/skills/builtin/related_notes_linker/skill.md`
  - `backend/app/tools/registry.py`
  - `backend/app/tools/ask_tools.py`
  - `backend/app/retrieval/hybrid.py`
  - `backend/app/runtime/llm_with_tools_runner.py`
  - `backend/app/graphs/ingest_graph.py`
  - `backend/tests/test_ingest_workflow.py`
  - `backend/tests/test_ask_tools.py`
  - `docs/superpowers/specs/2026-04-26-skill-mechanism-design.md`
- `derived_tasks`:
- `notes`: 这是 `2026-04-26 skill mechanism design` 的第 4 步。spec 完整说明见 [docs/superpowers/specs/2026-04-26-skill-mechanism-design.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/superpowers/specs/2026-04-26-skill-mechanism-design.md) §5.3 与 §6.TASK-066。

### TASK-067

- `task_id`: `TASK-067`
- `session_id`:
- `title`: 迁移 INGEST_STEWARD 现有硬编码 governance 到 skill 体系并补 governance skill benchmark
- `category`: `Backend`
- `priority`: `P1`
- `status`: `planned`
- `scope`: `medium`
- `goal`: 把 [backend/app/services/ingest_proposal.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/services/ingest_proposal.py) 中现有的硬编码 governance finding（缺 frontmatter / 缺标题 / 缺出入链 / 遗留任务等）等价迁移到 `structural_governance` + `content_leftover_tasks` + `related_notes_linker` 三条 skill；同时新增 `governance_skill_benchmark_cases.json`（5 ~ 10 条 case）作为 governance skill 的最小回归数据集，确保 skill 化之后行为不退化。
- `out_of_scope`:
  - 不顺手重写 proposal validator
  - 不顺手扩 benchmark runner 的指标维度（仅落 dataset，不强制接 CI）
  - 不删除旧函数对外签名（保留为薄壳委托给 skill，待回归稳定后再做单独 deprecation 任务）
- `acceptance_criteria`:
  - 旧硬编码 governance 路径的所有既有 backend 测试通过（行为等价）
  - 新增 `eval/benchmark/governance_skill_benchmark_cases.json`，含 5 ~ 10 条 case，覆盖每条 skill 至少一条正例 + 一条反例
  - 新增 schema 校验测试，确保 benchmark dataset 结构稳定
  - ingest / digest 端到端冒烟在 sample_vault 上稳定输出 `raw_findings` + `governance_report_markdown`
  - `docs/PROJECT_MASTER_PLAN.md` 中关于 INGEST_STEWARD governance 来源的描述被更新
- `depends_on`:
  - `TASK-066`
- `related_files`:
  - `backend/app/services/ingest_proposal.py`
  - `backend/app/skills/builtin/structural_governance/skill.md`
  - `backend/app/skills/builtin/content_leftover_tasks/skill.md`
  - `backend/app/skills/builtin/related_notes_linker/skill.md`
  - `backend/app/graphs/ingest_graph.py`
  - `eval/benchmark/governance_skill_benchmark_cases.json`
  - `backend/tests/test_ingest_proposal.py`
  - `backend/tests/test_governance_skill_benchmark.py`
  - `docs/PROJECT_MASTER_PLAN.md`
  - `docs/superpowers/specs/2026-04-26-skill-mechanism-design.md`
- `derived_tasks`:
  - `small: 待 governance skill 在真实 vault 上稳定运行后，单独开任务做旧 ingest_proposal 函数的 deprecation 与签名清理`
- `notes`: 这是 `2026-04-26 skill mechanism design` 的第 5 步，也是 v2 完成后的收口任务。benchmark dataset 字段（来自原拟 `TASK-068` 的 eval 部分）已并入本任务。spec 完整说明见 [docs/superpowers/specs/2026-04-26-skill-mechanism-design.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/superpowers/specs/2026-04-26-skill-mechanism-design.md) §6.TASK-067。

### TASK-068

- `task_id`: `TASK-068`
- `session_id`: `SES-20260430-02`
- `title`: 登记 v2 section-aware chunking 主线并拆分实现任务
- `category`: `Docs / Retrieval Governance`
- `priority`: `P1`
- `status`: `completed`
- `scope`: `medium`
- `goal`: 基于已确认的 v2 section-aware chunking 设计，把 Note / Section / Chunk 三层结构、自适应阈值、统一 retrieval adapter、section-aware context assembly、retrieval / answer benchmark A/B 验证拆分为可分会话推进的 `medium` 任务，并把动态控制面更新到后续实现入口。
- `out_of_scope`:
  - 不实现 v2 schema、parser、store、retrieval adapter 或 benchmark runner
  - 不修改后端 / 插件运行时代码
  - 不改变 v1 heading chunking baseline 或默认运行策略
  - 不新增第二套 benchmark 数据集
  - 不把 v2 设计结论写成已验证性能收益
- `acceptance_criteria`:
  - `TASK-069` 到 `TASK-073` 以标准 queue 格式登记，且每个任务都是可单会话处理的 `medium`
  - 每个后续任务都明确 goal、out_of_scope、acceptance criteria、依赖和相关文件
  - `CURRENT_STATE` 明确 v2 chunking 主线入口、与旧默认任务 / skill mechanism 主线的关系，以及 v1/v2 benchmark 一致性风险
  - `SESSION_LOG` 记录本次纯治理拆分会话、关键决策和下一会话读取清单
  - v2 设计 spec 顶部不再显示 `not yet registered`
- `depends_on`:
  - `TASK-058`
  - `TASK-059`
  - `TASK-062`
- `related_files`:
  - `docs/TASK_QUEUE.md`
  - `docs/CURRENT_STATE.md`
  - `docs/SESSION_LOG.md`
  - `docs/superpowers/specs/2026-04-30-v2-section-chunking-design.md`
- `derived_tasks`:
- `notes`: 本任务只登记与拆分，不进入实现。用户明确要求不要直接实施，而是把 v2 chunking 设计拆成合适大小的子任务，后续分会话完成。后续比较必须遵守 spec 的硬约束：retrieval 对比使用同一 50-case 来源数据与同一 `TASK-058` headline 选择规则（当前为 `38` 条），answer 对比使用同一 case ID 集合，不能用 v2-only locator 作为 headline metric。注意：`2026-04-26 skill mechanism` 曾在日志里提过“原拟 TASK-068”作为未登记的 trace / eval 概念；它已并入 `TASK-064 / TASK-067`，本任务是 `TASK_QUEUE` 中首次正式登记的 `TASK-068`。

### TASK-069

- `task_id`: `TASK-069`
- `session_id`: `SES-20260430-03`
- `title`: 落地 v2 Note / Section / Chunk 数据模型、parser 与 parallel ingest/store
- `category`: `Retrieval / Indexing`
- `priority`: `P1`
- `status`: `completed`
- `scope`: `medium`
- `goal`: 在保留 v1 baseline 的前提下，为 `v2_section_chunk` 建立 parallel index：复用现有 `note` 作为知识资产单位，新增 v2 section / chunk / FTS / embedding 存储，按设计实现 heading-tree 下的 Section 生成、Section / Chunk 各自字符数阈值、自适应相邻合并与过长拆分，并让 full / scoped ingest 能构建 v2 index。
- `out_of_scope`:
  - 不把 ask、tools、benchmark 默认切到 v2
  - 不实现统一 retrieval adapter 或 v2 检索排序
  - 不实现 section-aware context assembly
  - 不改 formal 50-case benchmark 数据集
  - 不替换或迁移 v1 `chunk / chunk_fts / chunk_embedding` 表
- `acceptance_criteria`:
  - 新增 v2 section / chunk / FTS / embedding 存储结构，`note` 仍是共享父实体
  - parser 输出稳定的 `section_id / chunk_id / heading_path / parent_section_id / char_count / start_line / end_line`
  - Section 与 Chunk 分别使用独立的 `min_chars / max_chars` 配置，第一版只按字符数计量
  - 低于阈值时仅在同一父层级内做相邻合并；高于阈值时优先按标题 / 段落层级下钻或拆分
  - note-level replace 能完整清理旧 v2 section / chunk / FTS / embedding 行，不影响 v1 表
  - full ingest 与 scoped ingest 都能显式构建 v2 index，默认 v1 行为不变
  - 单元测试覆盖 parser 阈值、不可跨父层级合并、过长拆分、store replace、v1/v2 coexistence
- `depends_on`:
  - `TASK-068`
  - `TASK-055`
- `related_files`:
  - `docs/superpowers/specs/2026-04-30-v2-section-chunking-design.md`
  - `backend/app/indexing/parser.py`
  - `backend/app/indexing/store.py`
  - `backend/app/indexing/ingest.py`
  - `backend/app/guardrails/ask.py`
  - `backend/app/quality/faithfulness.py`
  - `backend/app/services/ask.py`
  - `backend/app/retrieval/sqlite_fts.py`
  - `backend/app/retrieval/sqlite_vector.py`
  - `backend/tests/test_ask_answer_benchmark.py`
  - `backend/tests/test_ask_workflow.py`
  - `backend/tests/test_indexing_parser.py`
  - `backend/tests/test_indexing_store.py`
  - `backend/tests/test_indexing_ingest.py`
- `derived_tasks`:
- `notes`: 已完成并提交 `75f6838`。本任务新增 `SectionChunkingConfig`、v2 `Section / Chunk` parser 输出、SQLite schema `v9` 的 `section_v2 / chunk_v2 / chunk_fts_v2 / chunk_embedding_v2` parallel index、note-level v2 replace / FTS / embedding sync，以及 full / scoped ingest 的显式 `build_v2_index` / CLI `--build-v2-index`。v1 `chunk / chunk_fts / chunk_embedding` 默认行为保持不变。验收期同时处理 full backend suite 暴露的 4 个失败：同步 answer benchmark prompt version，并让 ask runtime faithfulness 对 `LOW_CONFIDENCE` 也保守降级，同时把 prompt-visible tool result 纳入 runtime faithfulness evidence，避免工具支持答案被误判低置信。验证：`backend` 下 `../.conda/knowledge-steward/bin/python -m unittest discover -s tests` 通过 `393` tests，`git diff --check` 通过。本任务只证明 v2 index 可稳定构建和更新，不证明 v2 检索或答案质量优于 v1。

### TASK-070

- `task_id`: `TASK-070`
- `session_id`: `SES-20260430-04`
- `title`: 建立 chunking strategy resolver、v2 retrieval primitives 与统一 retrieval adapter
- `category`: `Retrieval`
- `priority`: `P1`
- `status`: `completed`
- `scope`: `medium`
- `goal`: 在 `TASK-069` 的 parallel v2 index 之上，新增 `v1_heading / v2_section_chunk` 策略解析层和统一 retrieval adapter，使 FTS、vector、hybrid 检索都能按全局默认或 request override 选择策略，并把 ask、ingest related retrieval、tools 与 benchmark 的检索入口收敛到同一个策略表面。
- `out_of_scope`:
  - 不实现 section-aware context assembly 的高 / 中 / 低分上下文扩展
  - 不改 answer generation prompt 或 faithfulness gate
  - 不改变生产默认策略，除非调用方显式 override
  - 不引入 rerank、ANN 存储或新向量数据库
  - 不改变 benchmark case selection 规则
- `acceptance_criteria`:
  - 新增 strategy resolver，支持全局默认与 request-level override，非法策略 fail-closed
  - v2 FTS / vector / hybrid retrieval 能返回统一 candidate contract，包含 `note_path / heading_path / section_id / chunk_id / score / rank / snippet / char_count`
  - v1 adapter 输出保持向后兼容，既有 ask / benchmark 测试不回归
  - ask 主链路、ingest 相关笔记检索、read-only ask tools、retrieval benchmark 均通过统一 adapter 取候选
  - adapter 层记录 effective `chunking_strategy`，便于 trace 和 benchmark artifact 落盘
  - 单元测试覆盖 strategy routing、v1 默认不变、v2 FTS / vector / hybrid 分支、非法 override、各 consumer 的最小接线
- `depends_on`:
  - `TASK-069`
  - `TASK-058`
  - `TASK-049`
- `related_files`:
  - `backend/app/retrieval/strategy.py`
  - `backend/app/contracts/workflow.py`
  - `backend/app/config.py`
  - `backend/app/retrieval/sqlite_fts.py`
  - `backend/app/retrieval/sqlite_vector.py`
  - `backend/app/retrieval/hybrid.py`
  - `backend/app/services/ask.py`
  - `backend/app/tools/ask_tools.py`
  - `backend/app/services/ingest_proposal.py`
  - `backend/app/benchmark/ask_retrieval_benchmark.py`
  - `backend/app/benchmark/ask_retrieval_modes.py`
  - `eval/benchmark/run_retrieval_benchmark.py`
  - `backend/tests/test_retrieval_strategy_adapter.py`
  - `backend/tests/test_retrieval_fts.py`
  - `backend/tests/test_retrieval_vector.py`
  - `backend/tests/test_ask_retrieval_benchmark.py`
  - `backend/tests/test_ask_retrieval_modes.py`
  - `backend/tests/test_tool_registry.py`
- `derived_tasks`:
- `notes`: `SES-20260430-04` 已完成本任务：新增 `backend/app/retrieval/strategy.py` 作为统一 retrieval adapter，提供 `v1_heading / v2_section_chunk` resolver、`KS_RETRIEVAL_CHUNKING_STRATEGY` 全局默认、request metadata `chunking_strategy` override 与非法策略 fail-closed；`RetrievedChunkCandidate / RetrievalSearchResponse` 已记录 effective `chunking_strategy`、rank 与 v2 section/chunk 诊断字段。v2 FTS / vector / hybrid retrieval 可消费 `chunk_fts_v2 / chunk_embedding_v2` 并保留 section metadata；ask 主链路、ingest related retrieval、read-only ask `search_notes` tool 与 retrieval benchmark 均改为通过 adapter 取候选。生产默认仍为 `v1_heading`，不改变 benchmark case selection，不实现 section-aware context assembly。验证：新增 `backend/tests/test_retrieval_strategy_adapter.py`，更新相关 benchmark / ask workflow 测试，`backend` 下 `../.conda/knowledge-steward/bin/python -m unittest discover -s tests` 通过 `401` tests，`git diff --check` 通过。

### TASK-071

- `task_id`: `TASK-071`
- `session_id`: `SES-20260501-01`
- `title`: 为 v2 候选落地 section-aware context assembly 与装配 trace
- `category`: `Ask Runtime`
- `priority`: `P1`
- `status`: `completed`
- `scope`: `medium`
- `goal`: 在统一 retrieval adapter 返回 v2 candidate 后，实现按分数层级装配上下文：高分候选在预算允许时扩展为完整 Section，中分候选保留 Chunk，低分候选过滤，同时保持来源多样性限制，减少同一笔记过度占用上下文预算。
- `out_of_scope`:
  - 不改变 v2 indexing 或 retrieval scoring
  - 不实现新的 LLM judge 或 benchmark 数据集
  - 不改工具调用机制
  - 不把 section expansion 应用于 v1 candidate，除非有清晰兼容路径且不改变 v1 默认行为
- `acceptance_criteria`:
  - context assembly 支持 `v2_section_chunk` candidate 的 `section` 扩展与 `chunk` 保留两种 evidence mode
  - 高 / 中 / 低分分层采用 rank + relative score 规则，并可配置阈值
  - 完整 Section 扩展必须受总预算、单 section 上限、单 note 多样性上限约束
  - `ContextBundle.assembly_metadata` 记录 `chunking_strategy / expansion_mode / selected_section_id / selected_chunk_id / filtered_reason / diversity_limited`
  - prompt-visible citations 不丢失原始 `note_path + heading_path + excerpt_anchor` 兼容定位信息
  - 单元测试覆盖高分扩 section、中分保 chunk、低分过滤、预算不足回退、同一笔记多样性限制、v1 行为不回归
- `depends_on`:
  - `TASK-070`
  - `TASK-047`
- `related_files`:
  - `backend/app/context/assembly.py`
  - `backend/app/context/render.py`
  - `backend/app/services/ask.py`
  - `backend/app/contracts/workflow.py`
  - `backend/app/retrieval/strategy.py`
  - `backend/tests/test_context_assembly.py`
  - `backend/tests/test_ask_workflow.py`
  - `backend/tests/test_retrieval_strategy_adapter.py`
  - `docs/superpowers/specs/2026-04-30-v2-section-chunking-design.md`
- `derived_tasks`:
- `notes`: `SES-20260501-01` 已完成本任务并提交 `3829438`。本任务在 `backend/app/context/assembly.py` 中新增 `SectionAwareAssemblyConfig` 与 v2 section-aware assembly：高分 `v2_section_chunk` candidate 在 rank / relative score / section char 上限 / prompt budget 允许时扩展为完整 Section，中分保留 Chunk，低分按 relevance threshold 过滤；当 Section 超出剩余预算时回退到 chunk 可见文本，并继续保留同一 note 多样性限制。`backend/app/contracts/workflow.py` 扩展 `ContextEvidenceItem / ContextAssemblyMetadata / RetrievedChunkCandidate`，记录 `chunking_strategy / expansion_mode / selected_section_id / selected_chunk_id / filtered_reason / diversity_limited / section_text`；`backend/app/retrieval/strategy.py` 的 v2 FTS / hint / vector candidate select 带出 `section_v2.text` 供装配层使用。验证：`backend.tests.test_context_assembly` 31 tests、`backend.tests.test_retrieval_strategy_adapter` 8 tests、`backend.tests.test_ask_workflow` 48 tests、backend 全量 `../.conda/knowledge-steward/bin/python -m unittest discover -s tests` 共 `407` tests 与 `git diff --check` 均通过。未做 v1/v2 retrieval A/B 或 answer A/B，分别留给 `TASK-072 / TASK-073`。

### TASK-072

- `task_id`: `TASK-072`
- `session_id`: `SES-20260501-02`
- `title`: 为 retrieval benchmark 增加 v1/v2 同集 A/B 对比与 v2 artifact 字段
- `category`: `Eval / Retrieval`
- `priority`: `P1`
- `status`: `completed`
- `scope`: `medium`
- `goal`: 在 `TASK-058` retrieval benchmark baseline 上加入 `v1_heading` 与 `v2_section_chunk` 的同集 A/B 比较能力，严格复用正式 50-case 来源数据和现有 38-case headline 子集，输出面向 answer 层证据可用性的 Recall / NDCG，并保留 locator exact 与 v2 section / chunk 诊断字段。
- `out_of_scope`:
  - 不把 retrieval headline 扩成 full 50
  - 不修改 `eval/benchmark/ask_benchmark_cases.json` 的 relevance 标注
  - 不使用 v2-only `section_id / chunk_id` 作为 headline 命中规则
  - 不评测 answer generation 质量
  - 不默认改变 product runtime strategy
- `acceptance_criteria`:
  - retrieval benchmark CLI 支持显式选择 `chunking_strategy=v1_heading|v2_section_chunk` 或一次跑 A/B
  - v1 与 v2 使用同一 formal 50-case 来源数据、同一 `TASK-058` headline 子集规则：`bucket in {single_hop, multi_hop, metadata_filter}` 且 `allow_tool=false`
  - artifact 记录 `dataset_version / selected_case_ids / selected_case_count / chunking_strategy / effective_strategy_config`
  - headline 命中按 `note_path + excerpt_anchor`，回答“正确证据是否召回给 answer 层”；严格 `note_path + heading_path + excerpt_anchor` 保留为 locator exact 诊断指标，v2 `section_id / chunk_id` 只作为诊断字段
  - aggregate 输出 v1/v2 的 `Recall@5 / Recall@10 / NDCG@10`、`LocatorExact@5 / LocatorExact@10 / LocatorNDCG@10` 与 delta
  - 测试覆盖 case selection 一致性、artifact 字段、v2 locator 诊断字段、不同 case membership 时 fail-closed
- `depends_on`:
  - `TASK-070`
  - `TASK-058`
- `related_files`:
  - `eval/benchmark/run_retrieval_benchmark.py`
  - `backend/app/benchmark/ask_retrieval_benchmark.py`
  - `backend/app/benchmark/ask_retrieval_modes.py`
  - `backend/app/benchmark/ask_retrieval_metrics.py`
  - `backend/app/benchmark/ask_retrieval_preflight.py`
  - `eval/benchmark/ask_benchmark_cases.json`
  - `backend/tests/test_ask_retrieval_benchmark.py`
  - `backend/tests/test_ask_retrieval_cli.py`
  - `backend/tests/test_ask_retrieval_preflight.py`
  - `docs/superpowers/specs/2026-04-30-v2-section-chunking-design.md`
- `derived_tasks`:
- `notes`: `SES-20260501-02` 已完成本任务并提交 `1a204f3`。`eval/benchmark/run_retrieval_benchmark.py` 新增 `--compare-strategies`，可一次跑 `v1_heading` 与 `v2_section_chunk`；`backend/app/benchmark/ask_retrieval_benchmark.py` 抽出共享 runner，保留 `TASK-058` 的 38-case headline selection rule，artifact 记录 `dataset_version / selected_case_ids / selected_case_count / chunking_strategy / effective_strategy_config / metric_contract`，并为 A/B 输出 `strategy_results / aggregate_deltas`。2026-05-01 后续根据 answer 层目标修正 metric contract：headline `Recall@5 / Recall@10 / NDCG@10` 改为 `note_path + excerpt_anchor`，严格 `note_path + heading_path + excerpt_anchor` 改为 `LocatorExact@5 / LocatorExact@10 / LocatorNDCG@10` 诊断；v2 candidate 的 `section_id / chunk_id / section_char_count / chunk_char_count` 继续只作为诊断字段落盘；不同 selected case IDs 会 fail-closed。最新本地 Ollama `bge-m3:latest` artifact 为 `eval/results/task-072-retrieval-ab-20260501-bge-m3-evidence.json`，38-case `run_status=passed`；`hybrid_rrf` evidence `Recall@10` v1/v2 均为 `0.9737`，v2 `LocatorExact@10=0.8158`。这说明 v2 当前没有在 answer 层证据召回上低于 v1，但暴露了合并 section 后 heading locator metadata 精度下降；answer A/B 留给 `TASK-073`。

### TASK-073

- `task_id`: `TASK-073`
- `session_id`: `SES-20260502-01`
- `title`: 为 answer benchmark 增加 v1/v2 同 case A/B 与 section expansion 质量分析
- `category`: `Eval / Ask Runtime`
- `priority`: `P1`
- `status`: `completed`
- `scope`: `medium`
- `goal`: 在真实 provider answer benchmark 与 LLM-as-judge 语义评分已有基础上，增加 `v1_heading` 与 `v2_section_chunk` 的同 case A/B 支持，使 smoke / full 模式都能用相同 case ID、相同 expected facts / forbidden claims 比较 v2 检索与 section-aware assembly 对答案质量、unsupported claims、生成率和延迟的影响。
- `out_of_scope`:
  - 不新增 benchmark 数据集或改写既有 50 条 case
  - 不把 judge 接入 ask runtime 主路径
  - 不做多 provider / 多 model 横向评测
  - 不把单次 provider 结果写成最终默认策略切换结论
  - 不优化剩余 low-score case 的具体 prompt 或 query rewrite
- `acceptance_criteria`:
  - answer benchmark CLI 支持显式 `chunking_strategy`，并在 A/B 模式下保证 v1/v2 selected case IDs 完全一致
  - artifact 记录 `chunking_strategy / selected_case_ids / dataset_version / retrieval_strategy / context_expansion_modes`
  - aggregate 同时输出 judge score、rule score、unsupported claim rate、generated answer rate、retrieval_only rate、latency，并按 `expansion_mode=section|chunk|filtered` 做诊断分布
  - smoke 与 full 模式都复用同一 case selection 输入，不允许 v2 自动扩样或换样
  - 当 retrieval A/B artifact 可用时，answer benchmark 能记录所用 retrieval artifact 或 git commit / index config 以便追溯
  - 测试覆盖 case ID 一致性、artifact 字段、strategy override plumbing、judge disabled / enabled 分支不回归
- `depends_on`:
  - `TASK-071`
  - `TASK-072`
  - `TASK-059`
  - `TASK-062`
- `related_files`:
  - `eval/benchmark/run_answer_benchmark.py`
  - `backend/app/benchmark/ask_answer_benchmark.py`
  - `backend/app/benchmark/ask_answer_benchmark_variants.py`
  - `backend/app/benchmark/ask_answer_benchmark_preflight.py`
  - `backend/app/benchmark/ask_answer_benchmark_scoring.py`
  - `backend/app/benchmark/ask_answer_benchmark_judge.py`
  - `backend/app/services/ask.py`
  - `backend/app/context/assembly.py`
  - `backend/tests/test_ask_answer_benchmark.py`
  - `backend/tests/test_ask_answer_benchmark_cli.py`
  - `backend/tests/test_ask_answer_benchmark_judge.py`
  - `eval/benchmark/ask_benchmark_cases.json`
  - `docs/superpowers/specs/2026-04-30-v2-section-chunking-design.md`
- `derived_tasks`:
  - `small: v1/v2 A/B 跑出稳定 artifact 后，整理 residual miss taxonomy，判断后续优先做 query rewrite、rerank、chunk 参数调优还是 generation grounding`
- `notes`: `SES-20260502-01` 已完成本任务的工程与评测收口。answer benchmark CLI 现支持 `--chunking-strategy v1_heading|v2_section_chunk`、`--compare-strategies`、`--variant` 与 `--case-limit`，A/B artifact 记录 `comparison_kind=chunking_strategy_ab`、selected case IDs、strategy child results、context expansion mode 分布和 judge aggregate；replay judge 也能消费 compare artifact。benchmark 记录的 citations 改为保存 prompt-visible evidence text，避免 judge 用原始 raw snippet 评分时看不到装配层实际给模型的 Section/Chunk 文本。装配层 `ASK_PER_SOURCE_LIMIT` 已从 `2` 调到 `5`，降低同一 note 多条证据被截断导致的枚举型漏答风险；answer prompt `2026-05-02-grounded-v2` 新增枚举型问题约束，要求逐条摘录相关证据、不要自行合并/取舍或用较新笔记覆盖较旧笔记，除非证据明确写出修正/替代关系。最新 full A/B judge artifact 为 `eval/results/task-073-limit5-full-ab-hybrid-assembly-judge-20260502.json`（未纳入 git）：50-case、answer model `deepseek-v4-flash`、judge model `deepseek-v4-pro`、`run_status=passed`、200/200 records scored；`v1_heading + hybrid` judge correctness `0.8200`，`v1_heading + hybrid_assembly` `0.8200`，`v2_section_chunk + hybrid` `0.8400`，`v2_section_chunk + hybrid_assembly` `0.8050`。结论：当前最佳评测组合是 `v2_section_chunk + hybrid`，但 `hybrid_assembly` 仍不建议默认启用；默认策略切换必须另开决策任务，并结合 `TASK-074` 的 heading metadata 修复后再复跑关键 artifact。
