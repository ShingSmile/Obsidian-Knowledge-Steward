# Session Log

## 使用规则

- 本文件用于累计记录最近相关开发会话，必须持续追加，不允许覆盖当前结论。
- 每次会话都必须分配唯一会话 ID，格式统一为 `SES-YYYYMMDD-XX`。
- 新会话默认追加在文件顶部；旧会话只允许补充勘误，不允许重写历史事实。
- 所有新会话都必须先绑定 [docs/TASK_QUEUE.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/TASK_QUEUE.md) 中的一个任务项，再开始执行。
- 2026-03-23 起，主文件只保留活跃 / 最近内容；更早历史统一查 archive。

## 会话索引（活跃 / 最近）

| 会话 ID | 日期 | 主题 | 类型 | 状态 | 对应任务 |
| --- | --- | --- | --- | --- | --- |
| `SES-20260430-04` | 2026-04-30 | 完成 `TASK-070` chunking strategy resolver 与统一 retrieval adapter | `Retrieval` | `已完成` | `TASK-070` |
| `SES-20260430-03` | 2026-04-30 | 完成 `TASK-069` v2 section/chunk parallel index 与 runtime guardrail 验证修复 | `Retrieval / Indexing` | `已完成` | `TASK-069` |
| `SES-20260430-02` | 2026-04-30 | 登记 v2 section-aware chunking 主线并拆分 `TASK-069` ~ `TASK-073` | `Docs / Retrieval Governance` | `已完成` | `TASK-068` |
| `SES-20260430-01` | 2026-04-30 | 收口 `TASK-062` hybrid benchmark tail 与生成侧回退修复 | `Eval / Ask Runtime` | `已完成` | `TASK-062` small tail |
| `SES-20260429-01` | 2026-04-29 | 完成 `TASK-062` LLM-as-judge 语义正确性评分并完成 full `hybrid` 验证 | `Eval` | `已完成` | `TASK-062` |
| `SES-20260426-01` | 2026-04-26 | 拆分 `2026-04-26 skill mechanism` 主线为 `TASK-063` ~ `TASK-067` 五个 medium 并落 spec | `Docs / Backend Governance` | `已完成` | 治理拆分（无单一代码 task） |
| `SES-20260424-02` | 2026-04-24 | 完成 `TASK-059` 真实 provider answer benchmark v1 并收口 smoke 结论 | `Eval` | `已完成` | `TASK-059` |
| `SES-20260424-01` | 2026-04-24 | 清理治理主文件、删除旧 `TASK-060` 并登记 `TASK-062` | `Docs` | `已完成` | `TASK-043` small tail |
| `SES-20260422-01` | 2026-04-22 | 完成 `TASK-058` retrieval benchmark、local preflight 与 FTS baseline 修复并收口治理同步 | `Retrieval / Eval` | `已完成` | `TASK-058` |
| `SES-20260419-01` | 2026-04-19 | 完成 `TASK-057` 的 50 条 ask benchmark 数据集并收口治理同步 | `Eval` | `已完成` | `TASK-057` |
| `SES-20260418-02` | 2026-04-18 | 按双层评测方案重构 ask benchmark 主线任务定义 | `Docs / Eval Governance` | `已完成` | `TASK-061` |
| `SES-20260418-01` | 2026-04-18 | 登记 ask benchmark 主线任务并重排动态控制面 | `Docs / Eval Governance` | `已完成` | `TASK-056` |

## Archive

- 2026-03 起，历史会话按月归档到 `docs/archive/session_logs/`。
- 2026-04-01 到 2026-04-10 的完整会话记录已归档到：
  [docs/archive/session_logs/SESSION_LOG_2026-04-01_to_2026-04-10.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/archive/session_logs/SESSION_LOG_2026-04-01_to_2026-04-10.md)
- 当前 2026-03 历史快照位于：
  [docs/archive/session_logs/SESSION_LOG_2026-03.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/archive/session_logs/SESSION_LOG_2026-03.md)
- 更早历史会话、旧索引与旧任务阶段记录，请优先查 archive，再按 `task_id` 回溯。

## [SES-20260430-04] 完成 `TASK-070` chunking strategy resolver 与统一 retrieval adapter

- 日期：2026-04-30
- task_id：`TASK-070`
- 类型：`Retrieval`
- 状态：`已完成`
- 验收结论：`满足；统一 retrieval adapter、v2 FTS / vector / hybrid primitives 与主要 consumer 接线已落地，backend 全量 401 tests 通过`
- 对应任务：`TASK-070`
- 本会话唯一目标：在 `TASK-069` 的 v2 parallel index 之上建立 `v1_heading / v2_section_chunk` 策略解析层和统一 retrieval adapter，让 ask、ingest related retrieval、read-only ask tool 与 retrieval benchmark 共用同一查询面。

### 1. 本次目标

- 新增 strategy resolver，支持全局默认与 request-level override，并对非法策略 fail-closed。
- 让 v2 FTS / vector / hybrid retrieval 返回统一 candidate contract，带 section/chunk metadata。
- 保持生产默认 `v1_heading` 不变，不改变 answer prompt、faithfulness gate 或 benchmark case selection。

### 2. 本次完成内容

- 新增 [backend/app/retrieval/strategy.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/retrieval/strategy.py)，集中实现 `ChunkingStrategy / RetrievalMode`、`resolve_chunking_strategy()`、`search_retrieval()` / `search_retrieval_in_db()` 与 v2 FTS / vector / hybrid retrieval branches。
- 在 [backend/app/contracts/workflow.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/contracts/workflow.py) 中扩展 retrieval contract：candidate 记录 `chunking_strategy / rank / section_id / section_* / chunk_char_count / chunk_is_oversized`，response 记录 effective `chunking_strategy`。
- 在 [backend/app/config.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/config.py) 中新增 `KS_RETRIEVAL_CHUNKING_STRATEGY`，默认仍为 `v1_heading`。
- 在 [backend/app/retrieval/sqlite_fts.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/retrieval/sqlite_fts.py) 中让 query normalization 可显式选择 `chunk_fts` 或 `chunk_fts_v2`。
- 将 ask 主链路、ingest related retrieval、read-only ask `search_notes` tool 与 retrieval benchmark 接到 adapter。
- [eval/benchmark/run_retrieval_benchmark.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/eval/benchmark/run_retrieval_benchmark.py) 新增 `--chunking-strategy v1_heading|v2_section_chunk`。

### 3. 本次未完成内容

- 没有实现 section-aware context assembly；高分扩 Section / 中分保 Chunk / 低分过滤属于 `TASK-071`。
- 没有跑 v1/v2 retrieval A/B 或 answer A/B；同集 artifact 属于 `TASK-072 / TASK-073`。
- 没有把生产默认策略切到 v2。
- 没有修改 answer generation prompt 或 runtime faithfulness gate。
- 没有引入 rerank、ANN 存储或新向量数据库。

### 4. 关键决策

- 统一策略入口放在 `backend/app/retrieval/strategy.py`，底层 v1 FTS/vector/hybrid primitive 保留，避免把既有检索实现一次性重写。
- request-level override 使用 `metadata["chunking_strategy"]`，与 benchmark / workflow 现有 metadata 通道一致。
- benchmark hybrid mode 通过 adapter 时仍要求 vector branch 可用，避免把 retrieval benchmark 悄悄降级成 FTS-only。
- v2 candidate 增加 section/chunk metadata，但 headline relevance 仍保持 `note_path + heading_path + excerpt_anchor` 兼容口径。

### 5. 修改过的文件

- [backend/app/retrieval/strategy.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/retrieval/strategy.py)
- [backend/app/contracts/workflow.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/contracts/workflow.py)
- [backend/app/config.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/config.py)
- [backend/app/retrieval/sqlite_fts.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/retrieval/sqlite_fts.py)
- [backend/app/services/ask.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/services/ask.py)
- [backend/app/services/ingest_proposal.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/services/ingest_proposal.py)
- [backend/app/tools/ask_tools.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/tools/ask_tools.py)
- [backend/app/benchmark/ask_retrieval_modes.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/benchmark/ask_retrieval_modes.py)
- [backend/app/benchmark/ask_retrieval_benchmark.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/benchmark/ask_retrieval_benchmark.py)
- [eval/benchmark/run_retrieval_benchmark.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/eval/benchmark/run_retrieval_benchmark.py)
- [backend/tests/test_retrieval_strategy_adapter.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/tests/test_retrieval_strategy_adapter.py)
- [backend/tests/test_ask_retrieval_modes.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/tests/test_ask_retrieval_modes.py)
- [backend/tests/test_ask_retrieval_benchmark.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/tests/test_ask_retrieval_benchmark.py)
- [backend/tests/test_ask_workflow.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/tests/test_ask_workflow.py)
- [docs/TASK_QUEUE.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/TASK_QUEUE.md)
- [docs/CURRENT_STATE.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/CURRENT_STATE.md)
- [docs/SESSION_LOG.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/SESSION_LOG.md)
- [docs/PROJECT_MASTER_PLAN.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/PROJECT_MASTER_PLAN.md)
- [docs/CHANGELOG.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/CHANGELOG.md)

### 6. 验证与测试

- 跑了什么命令
  - `PYTHONPATH=backend ./.conda/knowledge-steward/bin/python -m unittest backend.tests.test_retrieval_strategy_adapter`
  - `PYTHONPATH=backend ./.conda/knowledge-steward/bin/python -m unittest backend.tests.test_retrieval_strategy_adapter backend.tests.test_ask_retrieval_modes backend.tests.test_ask_retrieval_benchmark backend.tests.test_ask_retrieval_cli backend.tests.test_retrieval_fts backend.tests.test_retrieval_vector backend.tests.test_retrieval_hybrid backend.tests.test_tool_registry`
  - `PYTHONPATH=backend ./.conda/knowledge-steward/bin/python -m unittest backend.tests.test_ask_workflow backend.tests.test_ingest_workflow`
  - `../.conda/knowledge-steward/bin/python -m unittest discover -s tests`（在 `backend/` 下）
  - `git diff --check`
- 结果如何
  - 新增 adapter 测试 `8/8` 通过。
  - 检索 / benchmark / tool 定向 `58` tests 通过。
  - ask / ingest workflow `62` tests 通过。
  - backend 全量 `401` tests 通过。
  - diff whitespace 检查通过。
- 哪些没法验证
  - 没有真实 provider benchmark 调用。
  - 没有跑 v1/v2 retrieval 或 answer A/B，因为属于 `TASK-072 / TASK-073`。
- 哪些只是静态修改
  - 治理文档、稳定主文档与 changelog 同步。

### 7. 范围偏移

- 没有扩展到 `TASK-071` 的 context assembly。
- 没有扩展到 `TASK-072 / TASK-073` 的 A/B artifact。
- `eval/benchmark/run_retrieval_benchmark.py` 只补单 strategy 显式选择参数，不实现一次跑 A/B；一次跑 A/B 仍属于 `TASK-072`。

### 8. 未解决问题

- v2 retrieval primitives 现在可被显式消费，但 ask context assembly 仍不会自动扩展完整 Section。
- v2 是否优于 v1 仍没有同集 benchmark evidence。
- `RetrievedChunkCandidate` 已携带 v2 metadata，但 citation / prompt 可见 evidence 的 section expansion 语义还没定义。

### 9. 新增风险 / 技术债 / 假设

- 风险：如果后续 consumer 绕过 `search_retrieval()` 直接接 v2 表，会重新产生多套策略入口。
- 风险：v2 vector branch 依赖 `chunk_embedding_v2` 覆盖率；若未显式 `build_v2_index` 或 embedding provider 不可用，benchmark 必须 fail-closed。
- 假设：先统一查询面，再做 section-aware assembly，可以把检索召回和答案上下文噪音分开验证。

### 10. 下一步最优先任务

- `TASK-071`：为 v2 candidate 落地 section-aware context assembly 与装配 trace。
- 启动 `TASK-071` 时不要顺手做 v1/v2 benchmark A/B；那属于 `TASK-072 / TASK-073`。

### 11. 下一次新会话应该先读哪些文件

- [docs/TASK_QUEUE.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/TASK_QUEUE.md)
- [docs/CURRENT_STATE.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/CURRENT_STATE.md)
- [docs/SESSION_LOG.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/SESSION_LOG.md)
- [docs/superpowers/specs/2026-04-30-v2-section-chunking-design.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/superpowers/specs/2026-04-30-v2-section-chunking-design.md)
- [backend/app/retrieval/strategy.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/retrieval/strategy.py)
- [backend/app/context/assembly.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/context/assembly.py)
- [backend/app/context/render.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/context/render.py)
- [backend/app/services/ask.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/services/ask.py)
- [backend/app/contracts/workflow.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/contracts/workflow.py)
- [backend/tests/test_context_assembly.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/tests/test_context_assembly.py)
- [backend/tests/test_ask_workflow.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/tests/test_ask_workflow.py)

### 12. 当前最容易被追问的点

- 为什么 `TASK-070` 只统一 retrieval surface，不直接做 section expansion？
- 为什么默认策略仍然是 `v1_heading`？
- 为什么 v2 candidate 有 `section_id / chunk_id`，但 headline benchmark 仍不能用 v2-only locator？
- 如果 v2 vector index 没构建，benchmark 和 ask runtime 分别怎么降级？

## [SES-20260430-03] 完成 `TASK-069` v2 section/chunk parallel index 与 runtime guardrail 验证修复

- 日期：2026-04-30
- task_id：`TASK-069`
- 类型：`Retrieval / Indexing`
- 状态：`已完成`
- 验收结论：`满足；v2 Note / Section / Chunk parallel index 已实现，v1 默认行为保持不变，backend 全量 393 tests 通过`
- 对应提交：`75f6838 feat: add v2 section chunk index`
- 对应任务：`TASK-069`
- 本会话唯一目标：在不接 retrieval adapter、不改 ask / tools / benchmark 默认策略的前提下，落地 v2 Note / Section / Chunk 数据模型、parser 与 parallel ingest/store。

### 1. 本次目标

- 为 `v2_section_chunk` 建立可并行维护的 Section / Chunk index。
- 保留现有 v1 `chunk / chunk_fts / chunk_embedding` baseline 和生产默认行为。
- 覆盖 parser 阈值、同父合并、过长拆分、store replace、v1/v2 coexistence 与 full / scoped ingest 显式 v2 构建。

### 2. 本次完成内容

- 新增 `SectionChunkingConfig`、`SectionV2`、`SectionChunkV2` 数据模型。
- 在 parser 中实现 v2 section / chunk 输出，包含 `section_id / chunk_id / parent_section_id / heading_path / start_line / end_line / char_count`，并覆盖同父相邻合并、不可跨父层级合并、过长 section / chunk 拆分。
- 将 SQLite schema 升到 `v9`，新增 `section_v2 / chunk_v2 / chunk_fts_v2 / chunk_embedding_v2`，以及 v2 record builder、note-level replace、FTS rebuild 与 embedding upsert helper。
- 让 full / scoped ingest 支持显式 `build_v2_index=True` 与 CLI `--build-v2-index`，并在 stats 中暴露 v2 构建状态；默认仍不构建 v2。
- 处理 full backend suite 暴露的 4 个失败：
  - 同步 answer benchmark prompt version 断言。
  - ask runtime faithfulness 对 `LOW_CONFIDENCE` 也保守降级为 `retrieval_only`。
  - prompt-visible `load_note_excerpt / get_note_outline / find_backlinks` tool result 进入 runtime faithfulness evidence，避免工具已提供证据的答案被误判低置信。

### 3. 本次未完成内容

- 没有实现 `v1_heading / v2_section_chunk` strategy resolver 或统一 retrieval adapter。
- 没有让 FTS / vector / hybrid retrieval 默认消费 v2 表。
- 没有实现 section-aware context assembly。
- 没有运行 v1/v2 retrieval 或 answer A/B benchmark。
- 没有改变生产默认 chunking / retrieval 策略。

### 4. 关键决策

- v2 index 采用 parallel schema，不迁移也不替换 v1 表。
- `note` 仍是共享父实体；v2 的 section / chunk / FTS / embedding 都通过 note-level replace 保持一致。
- `build_v2_index` 默认保持 `False`，只在显式参数或 CLI flag 下构建 v2，以免在没有 retrieval A/B 证据前改变现有行为。
- runtime guardrail 修复只作为本次 full-suite 验证的阻塞项处理，不扩张为新的 answer benchmark 任务。

### 5. 修改过的文件

- [backend/app/indexing/models.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/indexing/models.py)
- [backend/app/indexing/parser.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/indexing/parser.py)
- [backend/app/indexing/store.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/indexing/store.py)
- [backend/app/indexing/ingest.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/indexing/ingest.py)
- [backend/app/guardrails/ask.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/guardrails/ask.py)
- [backend/app/quality/faithfulness.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/quality/faithfulness.py)
- [backend/app/services/ask.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/services/ask.py)
- [backend/tests/test_indexing_parser.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/tests/test_indexing_parser.py)
- [backend/tests/test_indexing_store.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/tests/test_indexing_store.py)
- [backend/tests/test_indexing_ingest.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/tests/test_indexing_ingest.py)
- [backend/tests/test_ask_answer_benchmark.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/tests/test_ask_answer_benchmark.py)
- [backend/tests/test_ask_workflow.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/tests/test_ask_workflow.py)
- [docs/TASK_QUEUE.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/TASK_QUEUE.md)
- [docs/CURRENT_STATE.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/CURRENT_STATE.md)
- [docs/SESSION_LOG.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/SESSION_LOG.md)
- [docs/PROJECT_MASTER_PLAN.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/PROJECT_MASTER_PLAN.md)
- [docs/CHANGELOG.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/CHANGELOG.md)

### 6. 验证与测试

- 跑了什么命令
  - `../.conda/knowledge-steward/bin/python -m unittest discover -s tests`（在 `backend/` 下）
  - `git diff --check`
- 结果如何
  - backend 全量 `393` tests 通过。
  - diff whitespace 检查通过。
- 哪些没法验证
  - 没有跑 provider benchmark、v1/v2 retrieval A/B 或 answer A/B，因为这些属于 `TASK-072 / TASK-073`。
  - 没有验证真实 Obsidian 宿主，因为本任务只改 backend indexing / runtime tests。

### 7. 范围偏移

- 处理了 4 个 full-suite 失败，其中 prompt version 断言与 ask runtime faithfulness 修复不是 `TASK-069` 的原始数据层目标，但它们直接阻塞本次全量验证。
- 没有把修复扩成新的工具调用机制、benchmark runner 或 answer quality 主线。

### 8. 未解决问题

- `TASK-070` 仍需接 strategy resolver 和统一 retrieval adapter，让 v2 index 被 FTS / vector / hybrid / ask / tools / benchmark 以显式策略消费。
- `TASK-071` 仍需实现 high-score section expansion / mid-score chunk / low-score filtering 的 context assembly。
- `TASK-072 / TASK-073` 仍需用同集 case 做 retrieval 与 answer A/B；现在不能宣称 v2 质量优于 v1。

### 9. 新增风险 / 技术债 / 假设

- 风险：v2 index 已存在但默认不接检索，如果后续绕过 `TASK-070` 直接在某个 consumer 内读 v2 表，会出现多套策略入口。
- 风险：`chunk_fts_v2` 与 `chunk_embedding_v2` 多一套存储面，后续需要关注 schema migration、scoped replace 与 embedding coverage 观测。
- 假设：先把 v2 data plane 与 v1 runtime 解耦，可以降低后续 A/B 时的回归风险。

### 10. 下一步最优先任务

- `TASK-070`：建立 `v1_heading / v2_section_chunk` strategy resolver、v2 retrieval primitives 与统一 retrieval adapter。
- 进入 `TASK-070` 时不要顺手实现 section-aware context assembly 或 benchmark A/B；那些分别属于 `TASK-071` 和 `TASK-072 / TASK-073`。

### 11. 下一次新会话应该先读哪些文件

- [docs/TASK_QUEUE.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/TASK_QUEUE.md)
- [docs/CURRENT_STATE.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/CURRENT_STATE.md)
- [docs/SESSION_LOG.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/SESSION_LOG.md)
- [docs/superpowers/specs/2026-04-30-v2-section-chunking-design.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/superpowers/specs/2026-04-30-v2-section-chunking-design.md)
- [backend/app/indexing/store.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/indexing/store.py)
- [backend/app/indexing/ingest.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/indexing/ingest.py)
- [backend/app/retrieval/sqlite_fts.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/retrieval/sqlite_fts.py)
- [backend/app/retrieval/sqlite_vector.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/retrieval/sqlite_vector.py)
- [backend/app/retrieval/hybrid.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/retrieval/hybrid.py)
- [backend/app/services/ask.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/services/ask.py)
- [backend/app/tools/ask_tools.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/tools/ask_tools.py)
- [backend/app/benchmark/ask_retrieval_benchmark.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/benchmark/ask_retrieval_benchmark.py)

### 12. 当前最容易被追问的点

- 为什么 v2 index 默认不开：因为还没有 `TASK-072 / TASK-073` 的同集 A/B 证据，默认切换会污染 v1 baseline。
- 为什么不把 retrieval adapter 塞进 `TASK-069`：data plane 与 query surface 的风险不同，先稳定 parallel index 能让后续 adapter 有清晰依赖。
- 为什么 runtime guardrail 修复出现在 indexing 任务里：它是全量测试暴露的阻塞项，处理范围只限于恢复既有 guardrail 语义与工具证据可见性。
- 为什么现在还不能宣传 v2 更好：目前只验证了 v2 能构建和维护，没有验证召回、上下文噪音、answer correctness 或延迟。

## [SES-20260430-02] 登记 v2 section-aware chunking 主线并拆分实现任务

- 日期：2026-04-30
- task_id：`TASK-068`
- 类型：`Docs / Retrieval Governance`
- 状态：`已完成`
- 验收结论：`满足；已把 v2 section-aware chunking 设计登记到治理队列，并拆成 TASK-069 ~ TASK-073 五个后续 medium`
- 对应任务：`TASK-068`
- 本会话唯一目标：不进入实现，把已批准的 v2 Note / Section / Chunk 设计拆成可分会话推进的任务，并更新动态控制面。

### 1. 本次目标

- 根据用户要求，不直接进入实施阶段。
- 把 v2 chunking 设计拆成大小合适的 `medium` 任务，支持后续分会话完成。
- 保证后续 v1/v2 评测对比仍使用与 v1 baseline 一致的数据集和选择规则。

### 2. 本次完成内容

- 新增并完成 `TASK-068`：登记 v2 section-aware chunking 主线。
- 新增后续五个 `planned` medium：
  - `TASK-069`：v2 Note / Section / Chunk 数据模型、parser 与 parallel ingest/store。
  - `TASK-070`：chunking strategy resolver、v2 retrieval primitives 与统一 retrieval adapter。
  - `TASK-071`：section-aware context assembly 与装配 trace。
  - `TASK-072`：retrieval benchmark v1/v2 同集 A/B 与 v2 artifact 字段。
  - `TASK-073`：answer benchmark v1/v2 同 case A/B 与 section expansion 质量分析。
- 更新 `CURRENT_STATE`：当前用户指定主线默认入口切到 `TASK-069`，旧 `TASK-031` 与 `2026-04-26 skill mechanism` 主线保留但不抢占。
- 更新 v2 spec 顶部任务登记状态，避免继续显示 `not yet registered`。

### 3. 本次未完成内容

- 没有实现 v2 schema / parser / store。
- 没有改 retrieval runtime、tools、ask context assembly 或 benchmark runner。
- 没有跑 v1/v2 A/B benchmark。
- 没有改变 v1 heading chunking baseline 或生产默认策略。

### 4. 关键决策

- v2 主线不拆成一个大任务，后续按 `TASK-069` → `TASK-070` → `TASK-071` → `TASK-072` → `TASK-073` 串行推进。
- `TASK-069` 先落 parallel index，不混入 retrieval adapter；这样能先把 Section / Chunk 数据质量和增量替换语义打稳。
- `TASK-070` 统一 retrieval surface 后再让 ask、tools、ingest related retrieval 与 benchmark 共享策略选择，避免出现多套 v1/v2 接线。
- `TASK-071` 单独处理上下文装配，因为高分扩 Section / 中分保 Chunk / 低分过滤属于 answer-context 层，不应塞进检索排序。
- benchmark 硬约束保留：retrieval 对比用同一正式 50-case 来源数据与同一 `TASK-058` headline 38-case 选择规则；answer 对比用同一 case ID 集合。

### 5. 修改过的文件

- [docs/TASK_QUEUE.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/TASK_QUEUE.md)
- [docs/CURRENT_STATE.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/CURRENT_STATE.md)
- [docs/SESSION_LOG.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/SESSION_LOG.md)
- [docs/superpowers/specs/2026-04-30-v2-section-chunking-design.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/superpowers/specs/2026-04-30-v2-section-chunking-design.md)

### 6. 验证与测试

- 跑了什么命令
  - `git diff --check`
  - `git diff -- docs/TASK_QUEUE.md docs/CURRENT_STATE.md docs/SESSION_LOG.md docs/superpowers/specs/2026-04-30-v2-section-chunking-design.md`
  - `git status --short`
- 结果如何
  - 文档静态 diff 检查通过。
  - 工作区只包含本次治理文档改动。
- 哪些没法验证
  - 没有代码实现，因此没有运行 backend / plugin 测试。
  - 没有真实 provider benchmark 调用。

### 7. 范围偏移

- 本次没有扩展到代码实现。
- 本次没有重排 `2026-04-26 skill mechanism` 的任务定义，只调整了当前默认入口说明。
- 本次没有修改 `PROJECT_MASTER_PLAN.md`、`README.md`、`CHANGELOG.md` 或面试材料。

### 8. 未解决问题

- v2 Section / Chunk 的具体默认字符阈值尚未在代码配置中落地，留给 `TASK-069`。
- v2 strategy resolver 的配置来源、request override 字段名和 trace 字段仍需在 `TASK-070` 中按现有代码风格确定。
- 默认策略是否最终从 `v1_heading` 切到 `v2_section_chunk` 不属于当前主线前半段；必须等 `TASK-072 / TASK-073` 有同集 A/B evidence 后另行决策。

### 9. 新增风险 / 技术债 / 假设

- 风险：如果后续 benchmark 不强制 case membership 一致，v2 指标会失去与 v1 baseline 的可比性。
- 风险：如果 ask、tools、ingest related retrieval 和 benchmark 分别绕过 adapter，会产生多套策略入口，后续调试成本会显著上升。
- 技术债：现有 v1 retrieval benchmark headline 只覆盖 `38` 条非工具 retrieval case；full-50 retrieval headline 仍不是当前定义的一部分。
- 假设：先实现 parallel v2 index、再接 adapter、再做 context assembly，能把数据层问题和 answer 层收益分开验证。

### 10. 下一步最优先任务

- `TASK-069`：落地 v2 Note / Section / Chunk 数据模型、parser 与 parallel ingest/store。
- 进入 `TASK-069` 时不要顺手接 retrieval adapter 或 context assembly；那些分别属于 `TASK-070` 与 `TASK-071`。

### 11. 下一次新会话应该先读哪些文件

- [docs/TASK_QUEUE.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/TASK_QUEUE.md)
- [docs/CURRENT_STATE.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/CURRENT_STATE.md)
- [docs/SESSION_LOG.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/SESSION_LOG.md)
- [docs/superpowers/specs/2026-04-30-v2-section-chunking-design.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/superpowers/specs/2026-04-30-v2-section-chunking-design.md)
- [backend/app/indexing/parser.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/indexing/parser.py)
- [backend/app/indexing/store.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/indexing/store.py)
- [backend/app/indexing/ingest.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/indexing/ingest.py)
- [backend/app/retrieval/sqlite_fts.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/retrieval/sqlite_fts.py)
- [backend/app/retrieval/sqlite_vector.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/retrieval/sqlite_vector.py)

### 12. 当前最容易被追问的点

- 为什么先做 `TASK-069`：因为没有稳定 v2 index，就无法可靠实现 retrieval adapter、section expansion 或 A/B benchmark。
- 为什么不是全 50 条 retrieval headline：`TASK-058` 的 v1 baseline headline 本来就是 `38` 条非工具 retrieval case；v2 必须先对齐这个 baseline，不能换规则制造收益。
- 为什么 `TASK-071` 单独拆：Section 返回策略会直接影响 prompt 预算、噪音和引用可见性，风险不小，应该独立验证。
- 为什么不现在切默认策略：当前只有设计，没有 v2 retrieval / answer benchmark evidence。
- `TASK-068` 是否与 4/26 的旧提法冲突：不冲突；旧日志里的“原拟 TASK-068”没有登记成队列任务，已并入 `TASK-064 / TASK-067`，本次是 `TASK_QUEUE` 首次正式登记 `TASK-068`。

## [SES-20260430-01] 收口 `TASK-062` hybrid benchmark tail 与生成侧回退修复

- 日期：2026-04-30
- task_id：`TASK-062` small tail
- 类型：`Eval / Ask Runtime`
- 状态：`已完成`
- 验收结论：`满足；35 条 retrieval_only 已定向重跑，剩余 4 条逐条复核，生成侧回退问题已修复并有单测覆盖`
- 对应任务：`TASK-062`
- 本会话唯一目标：解释并修复 4/29 full `hybrid` judge artifact 中 `retrieval_only=35/50` 的异常，保持 judge 使用 `qwen3.6-max-preview`，只验证 `hybrid` 单 variant，不扩展到 `hybrid_assembly` 或 `hybrid_assembly_gate`。

### 1. 本次目标

- 找出 35 条 `retrieval_only` 的原因，并按用户要求只重跑这 35 条。
- 确认生成模型与 judge 模型口径：answer generation 用 `qwen3.6-flash`，judge 仍用 `qwen3.6-max-preview`。
- 对剩余 4 条未生成 case 做最小修复和复核，不把问题扩成新的评测系统重构。

### 2. 本次完成内容

- 确认 4/29 artifact `/tmp/task-062-full-hybrid-v2-judge-20260429.json` 是历史 baseline：answer model=`qwen3.6-flash-2026-04-16`，judge model=`qwen3.6-max-preview`，`judge_answer_correctness=0.605`，answer mode 为 `generated_answer=14 / retrieval_only=35 / no_hits=1`。
- 确认 dated answer model `qwen3.6-flash-2026-04-16` 当前 provider 返回 403，按用户确认使用 undated `qwen3.6-flash` 重跑原 35 条 `retrieval_only`，artifact 为 `/tmp/task-062-rerun-35-hybrid-qwen36flash-v2-judge-20260430.json`：`generated_answer=31/35`、`retrieval_only=4/35`、`judge_answer_correctness=0.7286`。
- 逐条分析剩余 4 条：`021` 是最终生成 timeout，`035` 是 basename note_path 未解析且 `find_backlinks` 未进入 prompt，`037` 是检索没有召回目标事实且生成幻觉，`044` 是 outline tool 结果没有回显给下一轮 tool-selection prompt，导致重复请求。
- 修复 ask 生成侧：
  - `MODEL_TIMEOUT_SECONDS` 调整为 `90`。
  - note-path 工具参数按 prompt candidate 唯一后缀归一化，避免模型传 basename 时工具执行失败。
  - `find_backlinks` 改为 prompt-visible verified tool result，并对 outline/backlinks 结果做 prompt-safe compact。
  - tool-selection prompt 会展示已有 prompt-safe tool results，并提示不要重复请求同一工具。
  - graph 层新增 duplicate prompt tool request backstop。
  - `ask_max_tool_rounds=0` 时跳过 tool-selection LLM，直接进入最终生成。
- 定向复核 artifacts：
  - `/tmp/task-062-rerun-4-after-tool-fix-20260430.json`
  - `/tmp/task-062-rerun-044-after-tool-prompt-fix-20260430.json`
  - `/tmp/task-062-rerun-021-037-timeout90-20260430.json`
  - `/tmp/task-062-rerun-037-timeout90-skip-tool-selection-20260430.json`
- 当前可复述的 50-case 结果是合成统计，不是单一 fresh full artifact：用原 full 50 替换 35 条重跑结果，再用最新 per-case artifacts 覆盖 `021 / 035 / 037 / 044` 后，`judge_scored_count=50/50`、`judge_answer_correctness=0.805`、`judge_unsupported_claim_rate=0.24`，answer mode 为 `generated_answer=49 / retrieval_only=0 / no_hits=1`，verdict 分布为 `correct=34 / mostly_correct=5 / partial=5 / incorrect=6`。

### 3. 本次未完成内容

- 没有跑一个全新的 single fresh full 50-case artifact；当前 `0.805` 是由已验证 artifact 合成的分析口径。
- 没有重跑 `hybrid_assembly` 与 `hybrid_assembly_gate`。
- 没有新增 token / cost 统计或正式 markdown 报告导出。
- 没有把剩余 6 个 `incorrect` 在本轮继续优化成更高分；它们已作为后续 retrieval / tool targeting / grounded generation taxonomy 输入保留。

### 4. 关键决策

- 继续保持 answer model 与 judge model 解耦：本轮生成侧用 `qwen3.6-flash`，judge 使用 `qwen3.6-max-preview`。
- 对 `0` 分保持正常解释：少量 `incorrect` 是 benchmark 暴露上游失败的信号，不应为了让分数好看而弱化 judge rubric。
- 对重复请求同一 outline 的处理优先让模型看到已有 tool result，同时加 graph backstop；这比把成功结果伪装成工具错误更符合真实 ReAct 语义。
- `037` 不继续硬修，因为根因是检索 evidence 未覆盖 expected account-compat facts，属于下一轮检索 / 多跳召回问题。

### 5. 修改过的文件

- [backend/app/services/ask.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/services/ask.py)
- [backend/app/context/render.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/context/render.py)
- [backend/app/graphs/ask_graph.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/graphs/ask_graph.py)
- [backend/tests/test_ask_workflow.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/tests/test_ask_workflow.py)
- [backend/tests/test_context_assembly.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/tests/test_context_assembly.py)
- 本次文档同步：[docs/TASK_QUEUE.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/TASK_QUEUE.md)、[docs/CURRENT_STATE.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/CURRENT_STATE.md)、[docs/SESSION_LOG.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/SESSION_LOG.md)、[docs/PROJECT_MASTER_PLAN.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/PROJECT_MASTER_PLAN.md)、[docs/CHANGELOG.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/CHANGELOG.md)、[docs/INTERVIEW_PREP_ESSENCE.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/INTERVIEW_PREP_ESSENCE.md)、[docs/MENTOR_PROGRESS.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/MENTOR_PROGRESS.md)

### 6. 验证与测试

- 跑了什么命令
  - `../.conda/knowledge-steward/bin/python -m unittest tests.test_ask_workflow`
  - `../.conda/knowledge-steward/bin/python -m unittest tests.test_context_assembly tests.test_tool_registry tests.test_ask_guardrails`
  - 真实 provider 定向重跑 35 条与剩余 4 条 artifacts，路径见本会话第 2 节。
- 结果如何
  - `tests.test_ask_workflow`：`48/48` 通过。
  - `tests.test_context_assembly tests.test_tool_registry tests.test_ask_guardrails`：`42/42` 通过。
  - `ask_case_021` 已从 timeout / retrieval_only 变为 `generated_answer` 且 judge `correct=1.0`。
  - `ask_case_035` 已变为 `generated_answer` 且 judge `mostly_correct=0.75`。
  - `ask_case_044` 已变为 `generated_answer` 且 judge `correct=1.0`。
  - `ask_case_037` 已变为 `generated_answer`，但 judge 仍为 `incorrect=0`，原因是检索 evidence 缺目标事实且生成侧产生 unsupported claims。
- 哪些没法验证
  - 没有跑 fresh full 50-case 单 artifact。
  - 没有验证其他 judge model 的一致性。
- 哪些只是静态修改
  - 本次文档同步本身是静态修改；ask runtime 行为变更均有单测覆盖，并已由定向真实 provider artifacts 验证。

### 7. 范围偏移

- 没有按 `hybrid_assembly` 或 `hybrid_assembly_gate` 扩展评测范围。
- 没有把临时分析 / 重跑脚本留在仓库。
- 没有借本轮继续调检索召回、query rewrite 或 dataset expected facts。

### 8. 未解决问题

- 当前 `0.805` 是合成口径；如需作为最终对外数字，建议跑一次 fresh full 50-case `hybrid` artifact。
- 标准 answer benchmark CLI 还缺正式 variant filter；只跑 `hybrid` 仍不够干净。
- 剩余低分 case 中，`034` 是工具目标错召，`037` 和 `050` 更偏 retrieval miss，`013 / 022 / 024` 更偏生成 unsupported claims 或关键事实漏答。

### 9. 新增风险 / 技术债 / 假设

- 风险：单一 judge model 的评分仍有模型偏差，对外陈述时必须说明 judge 使用 `qwen3.6-max-preview`。
- 技术债：answer benchmark artifact 仍缺 token / cost 字段，质量-成本 trade-off 还不能完整表达。
- 假设：当前最有价值的下一步不是继续抬本轮分数，而是把剩余低分样本做 failure taxonomy，再决定修 retrieval、tool targeting 还是 grounded generation。

### 10. 下一步最优先任务

- 默认仍回到 `TASK-031`。
- 如果用户继续 benchmark tail，优先跑 fresh full 50-case `hybrid` 验证当前合成分数，再做剩余 6 个 `incorrect` 的 failure taxonomy。

### 11. 下一次新会话应该先读哪些文件

- [docs/TASK_QUEUE.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/TASK_QUEUE.md)
- [docs/CURRENT_STATE.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/CURRENT_STATE.md)
- [docs/SESSION_LOG.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/SESSION_LOG.md)
- [backend/app/services/ask.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/services/ask.py)
- [backend/app/context/render.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/context/render.py)
- [backend/app/graphs/ask_graph.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/graphs/ask_graph.py)
- [eval/benchmark/ask_benchmark_cases.json](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/eval/benchmark/ask_benchmark_cases.json)
- `/tmp/task-062-rerun-35-hybrid-qwen36flash-v2-judge-20260430.json`

### 12. 当前最容易被追问的点

- 为什么 4/29 是 `0.605`，4/30 变成 `0.805`？（4/29 是 dated model + 生成侧回退问题下的历史 full artifact；4/30 是修复后用多个 artifacts 合成的最新分析口径）
- 为什么还有 6 条 `0` 分？（这是正常 benchmark 信号，分别暴露检索漏召、工具目标错召与生成幻觉）
- 为什么不是直接宣布最终 full result？（当前还没跑 single fresh full 50-case artifact，严格对外数字应再跑一次完整验证）

## [SES-20260429-01] 完成 `TASK-062` LLM-as-judge 语义正确性评分并完成 full `hybrid` 验证

- 日期：2026-04-29
- task_id：`TASK-062`
- 类型：`Eval`
- 状态：`已完成`
- 验收结论：`满足；追加 v2 rubric 后完成 50-case hybrid 验证`
- 对应任务：`TASK-062`
- 本会话唯一目标：为真实 provider answer benchmark 接入可选 LLM-as-judge 语义正确性评分，保持 rule score 作为 deterministic smoke，同时让 judge score 成为解释 answer quality 的主质量信号。

### 1. 本次目标

- 在 answer benchmark 中新增可选 judge scoring，输入包含 query、expected facts、forbidden claims、answer_text 与可见 citations。
- 让 judge provider / model 与 answer generation provider / model 解耦；本轮 judge 选用 `qwen3.6-max-preview`。
- 把原三档 correctness 升级为更适合事实问答的五档 v2 rubric，并验证 full `50` 条 `hybrid` 数据的实际分布。

### 2. 本次完成内容

- 新增 LLM-as-judge primitives 与 prompt version，并把 judge score 写入 answer benchmark record 与 variant aggregate。
- 新增 / 更新 CLI 与 preflight：answer benchmark 可显式开关 judge，本地无 key、显式关闭、provider 失败、timeout 或 JSON 解析失败时 fail-soft，不覆盖 rule score。
- 新增 artifact replay judge 入口，支持对既有 answer benchmark artifact 重新跑 judge。
- 修复 judge 解析和稳定性问题：支持 fenced JSON response、拒绝空 judge config、把 judge provider timeout 从 `30s` 改为 `90s`。
- 将 judge prompt 升级到 `JUDGE_PROMPT_VERSION=2026-04-29-answer-judge-v2`，五档为 `correct=1.0`、`mostly_correct=0.75`、`partial=0.5`、`mostly_incorrect=0.25`、`incorrect=0.0`，评分优先看 completeness、groundedness 与 unsupported claim severity，不按文风打分。
- 按用户要求只跑 `hybrid`，完成 full `50` 条数据验证：`/tmp/task-062-full-hybrid-v2-judge-20260429.json`。

### 3. 本次未完成内容

- 没有重跑 `hybrid_assembly` 与 `hybrid_assembly_gate` 的 full 50-case judge 结果；本轮用户明确只要求测 `hybrid`。
- 没有新增 token / cost 统计字段。
- 没有做多 judge 模型一致性对比，也没有把 judge reason 分类标签产品化。
- 没有把 LLM judge 接入 runtime 用户请求路径。

### 4. 关键决策

- judge 模型与 answer 模型解耦：answer generation 继续使用 `qwen3.6-flash-2026-04-16`，judge 使用 `qwen3.6-max-preview`，避免把“答题能力”和“评审能力”混成一个 provider/model 口径。
- 五档评分不按摘要任务的语言风格维度评分，而是围绕事实完整性、引用 groundedness、漏答严重度与 unsupported claims 定义。
- rule score 保留，不替换为 judge score；rule score 服务低成本 smoke 与 drift protection，judge score 服务质量解释与 benchmark 分析。
- retrieval_only / no_hits 的评分规则单独明确：诚实但证据有限可以给 partial；对可回答问题的可避免拒答、空答或错召回，应给 mostly_incorrect 或 incorrect。
- full 验证阶段不把临时 single-variant runner 留在仓库，避免把一次性验证脚本变成维护面。

### 5. 修改过的文件

- [backend/app/benchmark/ask_answer_benchmark.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/benchmark/ask_answer_benchmark.py)
- [backend/app/benchmark/ask_answer_benchmark_judge.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/benchmark/ask_answer_benchmark_judge.py)
- [backend/app/benchmark/ask_answer_benchmark_preflight.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/benchmark/ask_answer_benchmark_preflight.py)
- [backend/app/benchmark/ask_answer_benchmark_replay.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/benchmark/ask_answer_benchmark_replay.py)
- [backend/app/benchmark/ask_answer_benchmark_scoring.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/benchmark/ask_answer_benchmark_scoring.py)
- [backend/app/config.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/config.py)
- [eval/benchmark/run_answer_benchmark.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/eval/benchmark/run_answer_benchmark.py)
- [eval/benchmark/judge_answer_benchmark_artifact.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/eval/benchmark/judge_answer_benchmark_artifact.py)
- [eval/README.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/eval/README.md)
- `backend/tests/test_ask_answer_benchmark*.py`
- 本次收尾同步的治理文档：`docs/TASK_QUEUE.md`、`docs/CURRENT_STATE.md`、`docs/SESSION_LOG.md`、`docs/PROJECT_MASTER_PLAN.md`、`docs/CHANGELOG.md`、`docs/INTERVIEW_PREP_ESSENCE.md`、`docs/MENTOR_PROGRESS.md`

### 6. 验证与测试

- 跑了什么命令
  - `env PYTHONPATH=backend ./.conda/knowledge-steward/bin/python -m unittest backend.tests.test_ask_answer_benchmark backend.tests.test_ask_answer_benchmark_scoring backend.tests.test_ask_answer_benchmark_judge backend.tests.test_ask_answer_benchmark_preflight backend.tests.test_ask_answer_benchmark_cli backend.tests.test_ask_answer_benchmark_replay backend.tests.test_ask_answer_benchmark_judge_cli backend.tests.test_ask_workflow backend.tests.test_faithfulness -v`
  - `git diff --check -- backend/app/benchmark/ask_answer_benchmark_judge.py backend/tests/test_ask_answer_benchmark_judge.py`
  - 真实 provider full `hybrid` judge run，输出 `/tmp/task-062-full-hybrid-v2-judge-20260429.json`
- 结果如何
  - 定向 benchmark / judge / replay / ask workflow / faithfulness 回归 `133/133` 通过。
  - `git diff --check` 通过。
  - full `hybrid` judge run：`run_status=passed`，`selected_case_count=50`，`judge_scored_count=50`，`judge_failed_count=0`，`judge_answer_correctness=0.605`，`judge_unsupported_claim_rate=0.08`。
  - 五档分布：`correct=22`、`mostly_correct=3`、`partial=11`、`mostly_incorrect=2`、`incorrect=12`。
  - answer mode 分布：`generated_answer=14`、`retrieval_only=35`、`no_hits=1`。
- 哪些没法验证
  - 没有对 `hybrid_assembly` / `hybrid_assembly_gate` 做 full judge run。
  - 没有验证多 judge 模型一致性，也没有统计真实 token / cost。
- 哪些只是静态修改
  - v2 rubric prompt 和本次治理文档同步是静态文本 / 文档改动；其余 judge scoring / replay / preflight 逻辑都有单元测试覆盖。

### 7. 范围偏移

- 中途发现 judge result 一开始全 1 的分布异常，追因后没有调 answer runner，而是收窄到 judge rubric prompt：旧 prompt 对 “retrieval_only raw snippet dump” 和 unsupported claims 的扣分逻辑不够明确。
- 为了按用户要求只跑 `hybrid`，本轮使用临时 runner monkeypatch variant 列表；临时文件已删除，没有作为正式能力提交。
- 没有把本轮 full `hybrid` 结果扩展成三 variant 横向报告，避免越过用户指定范围。

### 8. 未解决问题

- answer benchmark CLI 仍缺少正式 variant filter，想只跑单一 variant 时不够干净。
- full `hybrid` 结果中 `retrieval_only` 占比高，说明后续如果继续 benchmark tail，应分析为什么可回答 query 没有进入合成回答。
- judge reason 仍是自由文本，不利于直接聚合为 retrieval / assembly / model generation failure taxonomy。

### 9. 新增风险 / 技术债 / 假设

- 风险：单一 judge provider/model 结果可能有模型偏差；正式对外讲结果时应说明 judge 使用 `qwen3.6-max-preview`，且这是离线 benchmark 辅助信号。
- 技术债：artifact 仍缺 token / cost 字段；难以直接讲质量-成本 trade-off。
- 假设：五档 v2 rubric 比三档更适合当前任务，因为大量 case 不是纯对/错，而是“证据命中但未合成”“漏一部分事实”“编造少量次要细节”。

### 10. 下一步最优先任务

- 默认回到 `TASK-031`：为“本地写回成功但 `/workflows/resume` 失败”补跨会话恢复入口。
- 如果用户选择继续 benchmark tail，优先补 answer benchmark CLI variant filter、token / cost 统计，以及 full `hybrid` 低分 case taxonomy。

### 11. 下一次新会话应该先读哪些文件

- [docs/TASK_QUEUE.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/TASK_QUEUE.md)
- [docs/CURRENT_STATE.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/CURRENT_STATE.md)
- [docs/SESSION_LOG.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/SESSION_LOG.md)
- [backend/app/benchmark/ask_answer_benchmark_judge.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/benchmark/ask_answer_benchmark_judge.py)
- [backend/app/benchmark/ask_answer_benchmark.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/benchmark/ask_answer_benchmark.py)
- [backend/app/benchmark/ask_answer_benchmark_replay.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/benchmark/ask_answer_benchmark_replay.py)
- [eval/benchmark/run_answer_benchmark.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/eval/benchmark/run_answer_benchmark.py)
- [eval/benchmark/judge_answer_benchmark_artifact.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/eval/benchmark/judge_answer_benchmark_artifact.py)
- [eval/benchmark/ask_benchmark_cases.json](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/eval/benchmark/ask_benchmark_cases.json)

### 12. 当前最容易被追问的点

- judge 和 answer 为什么要用不同模型？（answer 用 `qwen3.6-flash-2026-04-16` 控成本，judge 用 `qwen3.6-max-preview` 提高评审能力；两者必须在 artifact metadata 中分开记录）
- 为什么五档评分比三档更合理？（当前任务主要是事实问答，不看文风；需要区分完整正确、轻微漏答、证据命中但未合成、严重漏答和错误 / 编造）
- 为什么 judge score `0.605` 比 rule score `0.12` 高很多？（rule score 是字符串命中，容易误伤语义等价；judge score 更接近事实完整性与 groundedness，但仍受 judge 模型影响）
- 为什么 full 50 条里只有 14 条 generated answer？（这不是 judge 问题，而是当前 hybrid answer pipeline 在不少 case 上回退到 retrieval_only 或 no_hits，后续需要单独做 failure taxonomy）

## [SES-20260426-01] 拆分 `2026-04-26 skill mechanism` 主线为 `TASK-063` ~ `TASK-067` 五个 medium 并落 spec

- 日期：2026-04-26
- task_id：治理拆分会话（无单一代码 task）
- 类型：`Docs / Backend Governance`
- 状态：`已完成`
- 验收结论：`完成 spec 落盘 + TASK_QUEUE / CURRENT_STATE 同步`
- 对应任务：新主线 `2026-04-26 skill mechanism` 的 5 个 medium 登记
- 本会话唯一目标：把上一会话 `/brainstorming` 收口的 skill mechanism v1+v2 设计落成可执行 spec，并按 `project-session-governor` 的 `medium` 颗粒度规范拆分到 `TASK-063` ~ `TASK-067`，让后续每个会话只绑定其中一个任务。

### 1. 本次目标

- 把已经达成共识的 v1（无工具 skill + summary 双产出）和 v2（工具白名单 + 1 条 tool-using skill + 旧 INGEST_STEWARD 迁移）整理为单一 spec，作为后续多会话执行的稳定来源。
- 按 `project-session-governor` 的 `medium` 颗粒度拆分为 5 个任务，并把原拟的 `small`（trace + eval）字段并入对应 medium，避免单独留 small。
- 同步 `TASK_QUEUE.md`、`CURRENT_STATE.md`、`SESSION_LOG.md`，让后续新会话先读 governance 文档就能拿到完整入口。

### 2. 本次完成内容

- 落地 spec：[docs/superpowers/specs/2026-04-26-skill-mechanism-design.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/superpowers/specs/2026-04-26-skill-mechanism-design.md)，含 problem / goals / non-goals / approaches considered / architecture / 5 段 task breakdown / cross-cutting concerns / open questions / 跨会话执行手册（spec §9 明确每个 task 启动会话先读哪些文件）。
- 在 `docs/TASK_QUEUE.md` 中追加 `TASK-063` ~ `TASK-067` 五个 medium，依赖关系串联：063 → 064 → 065 → 066 → 067。每个 task 的 `related_files` 都指向本 spec。
- 在 `docs/CURRENT_STATE.md` 中：
  - 在“当前阶段”追加 skill mechanism 主线注册说明；
  - 在“默认下一任务”增加新主线条目，明确仍排在 `TASK-062` / `TASK-031` 之后，不抢占当前默认链；
  - 在“当前风险”追加“`TASK-063` 完成前不要先在 ingest / digest 链路实现 skill 节点”的硬约束；
  - 在“建议先读文件”新增 `2026-04-26 skill mechanism` block。
- 在 `docs/SESSION_LOG.md` 中追加本次会话索引与 handoff 摘要。

### 3. 本次未完成内容

- 没有写代码：未抽 `LLMWithToolsRunner`，未引入 `SkillSpec` / loader / registry，未新增 skill_apply / governance_summary 节点。
- 没有迁移既有 `backend/app/services/ingest_proposal.py` 中的硬编码 governance finding。
- 没有更新 `docs/PROJECT_MASTER_PLAN.md` 中关于 INGEST_STEWARD governance 来源的描述（已登记到 `TASK-067` 的 acceptance criteria 中）。
- 没有处理 main 工作区内已有的、与本轮无关的未提交 docs / eval artifact 改动。

### 4. 关键决策

- 采用 spec §4 方案 3：共享 `LLMWithToolsRunner` + skill 数据 + skill_apply 节点，三者职责分离；不上 subgraph，不上规则化 governance。
- v1 不引入用户自定义 skill 加载入口、不引入 skill selector LLM、不放开工具调用，所有 skill name 由调用方显式传入；v2 才放开 `allowed_tools` 与 1 条 tool-using skill。
- summary 节点采用 dedup（S1）+ LLM 二次筛（S3）的组合：raw findings 仍然是 proposal builder 的真值来源，markdown 报告只作为展示层；LLM 失败时 fail-soft 不阻塞 proposal 流程。
- 不单独保留 `small` 任务承载 trace 与 eval 字段：trace 字段并入 `TASK-064`（skill_apply 节点诞生时一并落），governance skill benchmark 数据集并入 `TASK-067`（迁移完成时同步落 dataset）。
- 默认下一任务保持为 `TASK-062`，新主线在当前默认链路之后排队；spec 中明确 `TASK-063` 完成前不允许在 ingest / digest 实现 skill 节点。
- spec 中加入“后续会话使用说明”与 §9“跨会话执行手册”，作为多会话执行时不必再开 brainstorming 的入口。

### 5. 修改过的文件

- [docs/superpowers/specs/2026-04-26-skill-mechanism-design.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/superpowers/specs/2026-04-26-skill-mechanism-design.md)
- [docs/TASK_QUEUE.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/TASK_QUEUE.md)
- [docs/CURRENT_STATE.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/CURRENT_STATE.md)
- [docs/SESSION_LOG.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/SESSION_LOG.md)

### 6. 验证与测试

- 跑了什么命令
  - 仅做 docs-only 改动；未跑 backend / plugin 测试。
- 结果如何
  - 所有 governance 文档已落盘；spec 自查项（placeholder / 内部一致性 / scope / ambiguity）均已 inline 修正。
- 哪些没法验证
  - 因为没有写代码，spec 中关于「runner trace hook 必须支持 caller 注入元数据」「LLM summary fail-soft」等 acceptance 字段的真实可行性需要在对应 task 实现阶段验证。

### 7. 范围偏移

- 用户原本提到的「small：trace + eval」单独任务被合并进 medium，未单独登记 `TASK-068`。
- 没有顺手清理 main 工作区内既有的 docs / eval artifact 未提交改动；这与本轮治理拆分无关，留到对应任务再看。

### 8. 未解决问题

- skill description 是否需要双语？（已写入 spec §8 open questions）
- 多 skill 是否要支持并发执行？（v1 串行；spec §8 已留 open question）
- 是否引入用户自定义 skill 加载入口？（v1 不支持；spec §8 已写入安全审计要求）

### 9. 新增风险 / 技术债 / 假设

- 风险：spec 中假设 ask 现有 ReAct 代码可以「等价迁移」为 runner，但实际抽离时可能发现 ask 有未文档化的隐式状态依赖；如果出现，请在 `TASK-063` 的 SESSION_LOG 中标 `tail_sync_item`，并在 spec §9 之外单独发起 spec 修订小任务。
- 技术债：summary 节点的 LLM model 选型未固定（spec 7.3 留空），上线前需要在 config 层确认默认 model。
- 假设：`SkillSpec.allowed_tools` 与既有 `ToolSpec.allowed_workflows` 是正交关系（前者按 skill 限定，后者按 workflow 限定，runner 取交集）；`TASK-066` 实现时需要 explicitly 验证这一假设。

### 10. 下一步最优先任务

- 默认仍进入 `TASK-062`（原 default next，不被新主线打断）。
- `TASK-062` 完成后再回到 `TASK-031`。
- skill mechanism 主线任意时间想启动时，从 `TASK-063` 开始，按依赖顺序串行。

### 11. 下一次新会话应该先读哪些文件

- [docs/TASK_QUEUE.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/TASK_QUEUE.md)
- [docs/CURRENT_STATE.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/CURRENT_STATE.md)
- [docs/SESSION_LOG.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/SESSION_LOG.md)
- 若启动新主线 `TASK-063`，再读 [docs/superpowers/specs/2026-04-26-skill-mechanism-design.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/superpowers/specs/2026-04-26-skill-mechanism-design.md) 中 §5.3 与 §6.TASK-063 + [backend/app/graphs/ask_graph.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/graphs/ask_graph.py) + [backend/app/services/ask.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/services/ask.py)。

### 12. 当前最容易被追问的点

- 为什么不引入 skill selector LLM？（v1 显式传入 skill name 列表的成本与风险都更低；spec §5.2 已写入升级路径）
- 为什么 summary 节点要做 LLM 二次筛而不是直接把 raw findings 给 proposal builder？（dedup + LLM 二次筛是为了 governance 报告，而不是为了改变 proposal 输入；raw findings 才是真值来源）
- 为什么 trace + eval 没有单独 small 任务？（trace 与 skill_apply 节点同生命周期、eval dataset 必须等迁移完成才有意义，分别合并到 `TASK-064` / `TASK-067`）
- 为什么默认下一任务不切到新主线？（按用户 Q1=B 决策：当前 `TASK-062` / `TASK-031` 主线不被打断；新主线只是登记，等当前默认链消化后再上）

## [SES-20260424-02] 完成 `TASK-059` 真实 provider answer benchmark v1 并收口 smoke 结论

- 日期：2026-04-24
- task_id：`TASK-059`
- 类型：`Eval`
- 状态：`已完成`
- 验收结论：`满足 v1 工程目标；质量解释缺口拆入 TASK-062`
- 对应任务：`TASK-059`
- 本会话唯一目标：为 `ASK_QA` 建立真实 provider answer benchmark，使固定数据集能在手动触发下通过真实模型走 `generated_answer` 路径，并比较 `hybrid`、`hybrid_assembly`、`hybrid_assembly_gate` 三种变体。

### 1. 本次目标

- 建立独立于 regression runner 的 answer benchmark CLI。
- 固定 cloud provider / canonical model 口径，当前为 `openai-compatible` + `qwen3.6-flash-2026-04-16`。
- 先用固定 `10` 条 smoke subset 控成本，验证真实 provider、prompt version、variant toggles、artifact schema 与规则评分都能跑通。

### 2. 本次完成内容

- 新增 answer benchmark runner、variant matrix、preflight 与 deterministic scoring：
  - [eval/benchmark/run_answer_benchmark.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/eval/benchmark/run_answer_benchmark.py)
  - [backend/app/benchmark/ask_answer_benchmark.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/benchmark/ask_answer_benchmark.py)
  - [backend/app/benchmark/ask_answer_benchmark_variants.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/benchmark/ask_answer_benchmark_variants.py)
  - [backend/app/benchmark/ask_answer_benchmark_preflight.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/benchmark/ask_answer_benchmark_preflight.py)
  - [backend/app/benchmark/ask_answer_benchmark_scoring.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/benchmark/ask_answer_benchmark_scoring.py)
- 新增固定 smoke subset 文件 [eval/benchmark/ask_answer_benchmark_smoke_cases.json](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/eval/benchmark/ask_answer_benchmark_smoke_cases.json)，并用测试锁定 subset membership 与 prompt version。
- 在 ask 链路补齐 benchmark toggles，使同一批 query 可比较 `hybrid`、`hybrid + assembly`、`hybrid + assembly + runtime gate`。
- 修复 raw benchmark context 预算问题：关闭 context assembly 时仍会按 prompt budget 截断可见 evidence，而不是把所有 retrieval text 全量塞进 prompt。
- 调整 runtime faithfulness gate 过度严格的问题，让它保守拦截明显矛盾，而不是把 smoke 里的正常回答全部降级。
- 完成 review feedback 中的三个 P1：固定 smoke subset、稳定 prompt version contract、raw context budget cap。

### 3. 本次未完成内容

- 没有跑 full 50-case answer benchmark；本轮只完成 smoke 级真实 provider 验证，避免调试阶段成本失控。
- 没有把 rule correctness 升级为 LLM-as-judge；该缺口已登记为 `TASK-062`。
- 没有证明 context assembly 或 runtime gate 一定提升正确率；当前 smoke 结果反而显示 assembly variant 的 rule correctness 更低，且 runtime gate 未带来拦截收益。

### 4. 关键决策

- 调试期模型固定为 `qwen3.6-flash-2026-04-16`，不用 qwen-max，避免真实 provider smoke 成本过高。
- `TASK-059` 保留 deterministic rule score 作为可重复 smoke signal，不在本任务内引入 LLM-as-judge。
- runtime faithfulness gate 继续定位为保守安全闸门，而不是为了提高 answer correctness 主动改写答案。
- 旧 `TASK-060` 编号已被历史设计占用，新的 judge correctness 任务使用 `TASK-062`。

### 5. 修改过的文件

- [backend/app/benchmark/ask_answer_benchmark.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/benchmark/ask_answer_benchmark.py)
- [backend/app/benchmark/ask_answer_benchmark_scoring.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/benchmark/ask_answer_benchmark_scoring.py)
- [backend/app/benchmark/ask_answer_benchmark_preflight.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/benchmark/ask_answer_benchmark_preflight.py)
- [backend/app/benchmark/ask_answer_benchmark_variants.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/benchmark/ask_answer_benchmark_variants.py)
- [backend/app/services/ask.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/services/ask.py)
- [backend/app/context/assembly.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/context/assembly.py)
- [backend/app/quality/faithfulness.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/quality/faithfulness.py)
- [backend/app/retrieval/sqlite_fts.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/retrieval/sqlite_fts.py)
- [eval/benchmark/run_answer_benchmark.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/eval/benchmark/run_answer_benchmark.py)
- [eval/benchmark/ask_answer_benchmark_smoke_cases.json](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/eval/benchmark/ask_answer_benchmark_smoke_cases.json)
- [eval/README.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/eval/README.md)
- `backend/tests/test_ask_answer_benchmark*.py`、[backend/tests/test_ask_workflow.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/tests/test_ask_workflow.py)、[backend/tests/test_faithfulness.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/tests/test_faithfulness.py)、[backend/tests/test_retrieval_fts.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/tests/test_retrieval_fts.py)

### 6. 验证与测试

- 跑了什么命令
  - `/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/.conda/knowledge-steward/bin/python -m unittest tests.test_ask_answer_benchmark tests.test_ask_answer_benchmark_scoring tests.test_ask_answer_benchmark_preflight tests.test_ask_answer_benchmark_cli -v`
  - `git diff --check`
  - 真实 provider smoke 已产出 `/tmp/task-059-answer-benchmark-smoke-final-20260424.json`
- 结果如何
  - answer benchmark 相关回归 `24/24` 通过。
  - `git diff --check` 通过。
  - smoke artifact：`run_status=passed`，`selected_case_count=10`，`provider_name=openai-compatible`，`model_name=qwen3.6-flash-2026-04-16`，`prompt_version=tool:2026-04-22-tool-v1|answer:2026-04-22-grounded-v1`。
  - smoke 聚合：`hybrid answer_correctness=0.65`，`hybrid_assembly=0.45`，`hybrid_assembly_gate=0.45`；三个 variant 均为 `generated_answer_rate=1.0`、`retrieval_only_rate=0`、`unsupported_claim_rate=0`。
- 哪些没法验证
  - 没有重跑 full 50-case benchmark。
  - 没有用 LLM-as-judge 复核 answer correctness。
  - smoke artifact 记录 `worktree_dirty=true`，因为 worktree 中存在与本任务无关的 `package-lock.json / node_modules` 脏改。

### 7. 范围偏移

- 运行中发现旧 `TASK-060` 已存在且 active governance 文件过长；该问题已作为 `TASK-043` small tail 用 `SES-20260424-01` 单独处理，没有混入 `TASK-059` 实现。
- 讨论过 LLM-as-judge，但没有把它塞进 `TASK-059`；已拆为 `TASK-062`。

### 8. 未解决问题

- 当前 rule-based `answer_correctness` 不足以可靠判断语义正确性。
- `hybrid_assembly` 在 10-case smoke 中低于 raw `hybrid`，但在 judge 前不能确认这是装配层真实负收益还是规则评分误伤。
- runtime faithfulness gate 在本次 smoke 中没有产生有效拦截，说明它更像安全兜底，不是 correctness uplift 机制。
- full benchmark 仍需显式手动触发。

### 9. 新增风险 / 技术债 / 假设

- 风险：如果后续直接引用本次 `answer_correctness` 数字，会夸大 deterministic rule score 的可信度。
- 技术债：artifact 还没有 token / cost 统计，不利于讲 trade-off。
- 假设：下一步应优先做 `TASK-062`，先把 correctness judge 可信度补上，再决定是否继续调 context assembly 或 runtime gate。

### 10. 下一步最优先任务

- 默认进入 `TASK-062`：为 ask answer benchmark 接入离线 LLM-as-judge 语义正确性评分。
- `TASK-062` 后再决定是否跑 full 50-case benchmark，或回头调 assembly / gate。

### 11. 下一次新会话应该先读哪些文件

- [docs/TASK_QUEUE.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/TASK_QUEUE.md)
- [docs/CURRENT_STATE.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/CURRENT_STATE.md)
- [docs/SESSION_LOG.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/SESSION_LOG.md)
- [eval/benchmark/run_answer_benchmark.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/eval/benchmark/run_answer_benchmark.py)
- [backend/app/benchmark/ask_answer_benchmark_scoring.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/benchmark/ask_answer_benchmark_scoring.py)
- [backend/app/benchmark/ask_answer_benchmark.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/benchmark/ask_answer_benchmark.py)
- [backend/app/services/ask.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/services/ask.py)

### 12. 当前最容易被追问的点

- 为什么 `hybrid_assembly` 的 rule correctness 低于 raw `hybrid`，这是否说明装配层有害？
- 为什么 runtime faithfulness gate 没有拦截，是否说明它没有价值？
- 为什么 rule-based `answer_correctness` 不够可靠，LLM-as-judge 应如何设计才不会变成更贵的不稳定指标？

## [SES-20260424-01] 清理治理主文件、删除旧 `TASK-060` 并登记 `TASK-062`

- 日期：2026-04-24
- task_id：`TASK-043` small tail
- 类型：`Docs`
- 状态：`已完成`
- 验收结论：`完成静态治理整理`
- 对应任务：`TASK-043` 的 archive / active control-plane cleanup 尾项
- 本会话唯一目标：按 `project-session-governor` 的 active / recent 约定，收缩治理主文件，并修正旧 `TASK-060` 与新 LLM-as-judge 任务的编号冲突。

### 1. 本次目标

- 删除 active queue 中已无意义的旧 `TASK-060`。
- 把 LLM-as-judge 语义正确性评分登记为新的 `TASK-062`，避免复用旧编号。
- 把 `TASK_QUEUE.md` 与 `SESSION_LOG.md` 中过长的旧完成记录移入 archive，让主文件恢复“活跃 / 最近入口”的用途。

### 2. 本次完成内容

- 在 [docs/TASK_QUEUE.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/TASK_QUEUE.md) 中移除旧 `TASK-060` 主块，并新增 `TASK-062` 作为 `TASK-059` 后续的 LLM-as-judge correctness 任务。
- 将旧完成 / 吸收任务块归档到 [docs/archive/task_queue/TASK_QUEUE_20260424_pruned_from_active.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/archive/task_queue/TASK_QUEUE_20260424_pruned_from_active.md)。
- 将 2026-04-01 到 2026-04-10 的完整会话记录归档到 [docs/archive/session_logs/SESSION_LOG_2026-04-01_to_2026-04-10.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/archive/session_logs/SESSION_LOG_2026-04-01_to_2026-04-10.md)。
- 在 [docs/CURRENT_STATE.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/CURRENT_STATE.md) 中把旧 `TASK-060` 改为已删除口径，并补充 `TASK-062` 的读取入口与风险说明。

### 3. 本次未完成内容

- 没有实现 `TASK-062`。
- 没有整理 `PROJECT_MASTER_PLAN.md`、`CHANGELOG.md` 或面试沉淀文档。
- 没有处理 main 工作区中既有未提交的非本轮文档与代码改动。

### 4. 关键决策

- 新 judge 任务使用 `TASK-062`，不复用旧 `TASK-060`；原因是旧编号已经在 `TASK-056 / TASK-061` 的历史设计中出现过。
- 主 `TASK_QUEUE.md` 保留 benchmark 当前主线、两个旧业务 planned 任务和最近 benchmark 上下文；旧完成任务块转入 archive。
- 主 `SESSION_LOG.md` 保留 2026-04-18 以来的 benchmark 相关完整记录；更早 4 月记录转入 archive，3 月记录继续使用既有 archive。

### 5. 修改过的文件

- [docs/TASK_QUEUE.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/TASK_QUEUE.md)
- [docs/CURRENT_STATE.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/CURRENT_STATE.md)
- [docs/SESSION_LOG.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/SESSION_LOG.md)
- [docs/archive/task_queue/TASK_QUEUE_20260424_pruned_from_active.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/archive/task_queue/TASK_QUEUE_20260424_pruned_from_active.md)
- [docs/archive/session_logs/SESSION_LOG_2026-04-01_to_2026-04-10.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/archive/session_logs/SESSION_LOG_2026-04-01_to_2026-04-10.md)

### 6. 验证与测试

- 跑了什么命令
  - `rg -n "TASK-060|TASK-062|^### TASK-" docs/TASK_QUEUE.md docs/archive/task_queue/TASK_QUEUE_20260424_pruned_from_active.md`
  - `rg -n "SESSION_LOG_2026-04-01_to_2026-04-10|^## \\[SES-" docs/SESSION_LOG.md docs/archive/session_logs/SESSION_LOG_2026-04-01_to_2026-04-10.md`
  - `wc -l docs/TASK_QUEUE.md docs/SESSION_LOG.md docs/archive/task_queue/TASK_QUEUE_20260424_pruned_from_active.md docs/archive/session_logs/SESSION_LOG_2026-04-01_to_2026-04-10.md`
- 结果如何
  - `TASK_QUEUE.md` 从整理前约 `867` 行收缩到约 `327` 行。
  - `SESSION_LOG.md` 在 cleanup 后收缩到约 `539` 行；随后本文件又追加了 `TASK-059` closeout 记录。
- 哪些没法验证
  - 本次是 docs-only，没有运行 backend / plugin 测试。

### 7. 范围偏移

- 没有开启新的业务 medium。
- 本次作为 `TASK-043` 的治理归档尾项处理，避免为了清理文档再膨胀出一个新的 active task。

### 8. 未解决问题

- 主工作区仍有此前已存在的未提交变更，提交前需要单独判断是否一起收束。
- `CURRENT_STATE.md` 的“最近完成”表仍偏长，但体量已经远小于 `SESSION_LOG.md`，本轮没有继续压缩。

### 9. 新增风险 / 技术债 / 假设

- 假设：旧 `TASK-060` 不再作为独立任务维护，其有价值部分后续由 `TASK-062` 的 judge correctness 与必要的人审校准小尾项覆盖。
- 技术债：archive 目前仍是手工文件，没有自动一致性检查脚本。

### 10. 下一步最优先任务

- 继续收口 `TASK-059` 的真实 provider answer benchmark。
- `TASK-059` 跑稳后，再进入 `TASK-062` 接入 LLM-as-judge semantic correctness。

### 11. 下一次新会话应该先读哪些文件

- [docs/TASK_QUEUE.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/TASK_QUEUE.md)
- [docs/CURRENT_STATE.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/CURRENT_STATE.md)
- [docs/SESSION_LOG.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/SESSION_LOG.md)
- [eval/benchmark/run_answer_benchmark.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/eval/benchmark/run_answer_benchmark.py)
- [backend/app/benchmark/ask_answer_benchmark_scoring.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/benchmark/ask_answer_benchmark_scoring.py)

### 12. 当前最容易被追问的点

- 为什么旧 `TASK-060` 删除而不是复用？
- 为什么 LLM-as-judge 应作为离线 benchmark 能力，而不是接入 runtime？
- 为什么主治理文件需要定期 archive，而不是一直追加完整历史？

## [SES-20260422-01] 完成 `TASK-058` retrieval benchmark、local preflight 与 FTS baseline 修复并收口治理同步

- 日期：2026-04-22
- task_id：`TASK-058`
- 类型：`Retrieval / Eval`
- 状态：`已完成`
- 验收结论：`完全满足`
- 对应任务：`TASK-058`
- 本会话唯一目标：完成 `TASK-058`，让 `ASK_QA` 正式拥有 retrieval-only benchmark runner，并在本地 provider 口径下拿到可复现、可讲的 retrieval baseline 数字。

### 1. 本次目标

- 为 `TASK-057` 的固定 `50` 条数据集落地 retrieval-only benchmark runner。
- 让 benchmark 在本地 embedding provider 未配置、模型不可用或向量索引未就绪时，能在 CLI preflight 阶段 fail-closed。
- 修复 `fts_only` 在中文自然语言 / 日期版本号 query 下的异常低召回，避免 retrieval baseline 被实现缺陷污染。

### 2. 本次完成内容

- 已在主线落地 retrieval benchmark runner：
  - [eval/benchmark/run_retrieval_benchmark.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/eval/benchmark/run_retrieval_benchmark.py)
  - [backend/app/benchmark/ask_retrieval_benchmark.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/benchmark/ask_retrieval_benchmark.py)
  - [backend/app/benchmark/ask_retrieval_modes.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/benchmark/ask_retrieval_modes.py)
  - [backend/app/benchmark/ask_retrieval_metrics.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/benchmark/ask_retrieval_metrics.py)
- 已在主线落地 local-only preflight：
  - [backend/app/benchmark/ask_retrieval_preflight.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/benchmark/ask_retrieval_preflight.py)
  - benchmark 在 local provider / model / vector index 未就绪时会直接失败，不再产出半成品 artifact。
- 已确认 headline retrieval subset 固定为 `38` 条 case：
  - `single_hop + multi_hop + metadata_filter`
  - 排除 `tool_allowed` 与 `abstain_or_no_hit`
- 已修复 [backend/app/retrieval/sqlite_fts.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/retrieval/sqlite_fts.py) 的 FTS 检索断口：
  - 长中文自然语言整句被错误当作硬性 `MATCH` 词项
  - 日期 / 版本号只作为 note path/title 标识时无法正确召回
  - hint rerank 在 SQL `LIMIT` 后执行，目标会先被截断
  - 版本 / 日期 hint 边界过宽，导致误 boost
  - identifier-only query（如 `2023-06-05`、`v6.2.5`）无法靠 path/title hint 命中
- 已得到当前 retrieval baseline 正式数字：
  - `fts_only`: `Recall@5=0.2368`, `Recall@10=0.2368`, `NDCG@10=0.2368`
  - `vector_only`: `Recall@5=0.5526`, `Recall@10=0.6842`, `NDCG@10=0.4612`
  - `hybrid_rrf`: `Recall@5=0.6579`, `Recall@10=0.7895`, `NDCG@10=0.5636`

### 3. 本次未完成内容

- 没有继续做剩余 `8` 个 `hybrid_rrf` miss case 的 failure taxonomy。
- 没有继续判断这些 residual miss 中，哪些还能靠 query rewrite 覆盖，哪些更像 chunking / heading boost / path prior 问题。
- 没有启动 `TASK-059` 的真实 provider answer benchmark。

### 4. 关键决策

- `TASK-058` retrieval baseline 保持 v1 scope：headline 只看 `Recall@5 / Recall@10 / NDCG@10`，不再把 `MRR / latency` 作为首版 headline 指标。
- benchmark 采用 `local-only` provider 口径，不允许静默 fallback 到 cloud。
- `fts_only` 问题按真实检索实现修复，而不是只对 benchmark 单独做 query rewrite 特判。
- 日期 / 版本号 query 改为 hint-aware reranking，并补 identifier-only query 支持。

### 5. 修改过的文件

- [eval/benchmark/run_retrieval_benchmark.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/eval/benchmark/run_retrieval_benchmark.py)
- [backend/app/benchmark/ask_retrieval_benchmark.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/benchmark/ask_retrieval_benchmark.py)
- [backend/app/benchmark/ask_retrieval_modes.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/benchmark/ask_retrieval_modes.py)
- [backend/app/benchmark/ask_retrieval_metrics.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/benchmark/ask_retrieval_metrics.py)
- [backend/app/benchmark/ask_retrieval_preflight.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/benchmark/ask_retrieval_preflight.py)
- [backend/app/retrieval/sqlite_fts.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/retrieval/sqlite_fts.py)
- [backend/tests/test_ask_retrieval_benchmark.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/tests/test_ask_retrieval_benchmark.py)
- [backend/tests/test_ask_retrieval_cli.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/tests/test_ask_retrieval_cli.py)
- [backend/tests/test_ask_retrieval_preflight.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/tests/test_ask_retrieval_preflight.py)
- [backend/tests/test_retrieval_fts.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/tests/test_retrieval_fts.py)
- [docs/TASK_QUEUE.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/TASK_QUEUE.md)
- [docs/CURRENT_STATE.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/CURRENT_STATE.md)
- [docs/SESSION_LOG.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/SESSION_LOG.md)

### 6. 验证与测试

- 跑了什么命令
  - `PYTHONPATH=backend ./.conda/knowledge-steward/bin/python -m unittest backend.tests.test_retrieval_embeddings backend.tests.test_retrieval_vector backend.tests.test_ask_retrieval_modes backend.tests.test_ask_retrieval_preflight backend.tests.test_ask_retrieval_cli backend.tests.test_ask_retrieval_metrics backend.tests.test_ask_retrieval_benchmark -v`
  - `PYTHONPATH=backend ./.conda/knowledge-steward/bin/python -m unittest backend.tests.test_retrieval_fts backend.tests.test_ask_retrieval_metrics backend.tests.test_ask_retrieval_benchmark -v`
  - `set -a; source backend/.env; set +a; ./.conda/knowledge-steward/bin/python eval/benchmark/run_retrieval_benchmark.py --output /tmp/task-058-local-benchmark-main-after-identifier-fix.json`
- 结果如何
  - retrieval benchmark / preflight 相关回归 `31/31` 通过。
  - FTS 修复后的 retrieval 相关回归 `22/22` 通过。
  - retrieval benchmark 在本地 `Ollama + bge-m3` 口径下跑通，并产出正式 baseline artifact。
- 哪些没法验证
  - 本次没有进入 `TASK-059`，因此没有 answer-level benchmark 或真实 provider ask 生成质量验证。
- 哪些只是静态修改
  - 本次 closeout 对 `TASK_QUEUE / CURRENT_STATE / SESSION_LOG` 的同步属于静态治理更新。

### 7. 范围偏移

- 中途为了让 benchmark 数字可信，额外修了 FTS 查询实现；这是 `TASK-058` 的有效伴随工作，不是新的 `medium`。
- 讨论过“剩余失败 case 能否靠 query rewrite 覆盖”，但没有继续扩出新的实现任务。

### 8. 未解决问题

- `hybrid_rrf` 仍有 `8` 个 miss case，retrieval layer 还不是最终形态。
- 当前还没有 bucket-level failure taxonomy，也还没有 query rewrite 覆盖率分析。
- `TASK-059` 尚未开始，仍缺真实 provider 的 answer-level benchmark。

### 9. 新增风险 / 技术债 / 假设

- 风险：如果直接停在 `TASK-058`，只能证明 retrieval layer 有收益，不能证明最终 ask answer 更好。
- 技术债：当前 retrieval baseline 还没有 query bucket 聚合，剩余失败类型只能靠人工逐条分析。
- 假设：当前最优先的主线已经从“补 retrieval runner”切换为“补 answer benchmark”，而不是继续在 retrieval 层无限打磨。

### 10. 下一步最优先任务

- 默认进入 `TASK-059`，为 ask 主链路建立真实 provider 的 answer benchmark 与 runtime gate trade-off 评测。
- 若只做小尾项，可单独补一个 `small`：对剩余 `8` 个 `hybrid_rrf` miss 做 taxonomy，并判断 query rewrite 的实际覆盖面。

### 11. 下一次新会话应该先读哪些文件

- [docs/TASK_QUEUE.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/TASK_QUEUE.md)
- [docs/CURRENT_STATE.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/CURRENT_STATE.md)
- [docs/SESSION_LOG.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/SESSION_LOG.md)
- [eval/benchmark/ask_benchmark_cases.json](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/eval/benchmark/ask_benchmark_cases.json)
- [backend/app/benchmark/ask_retrieval_benchmark.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/benchmark/ask_retrieval_benchmark.py)
- [backend/app/retrieval/sqlite_fts.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/retrieval/sqlite_fts.py)
- [backend/app/services/ask.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/services/ask.py)

### 12. 当前最容易被追问的点

- 为什么 `fts_only` 从 `0` 提升到 `0.2368` 后仍然明显弱于 `vector_only`？
- `hybrid_rrf` 剩余 `8` 个 miss 的主因到底是 query rewrite、chunking、heading 粒度，还是 path/title prior 不够？
- 当前 retrieval baseline 数字是否已经足够支撑简历描述，还是必须等 `TASK-059` 的 answer-level 数字？

## [SES-20260419-01] 完成 `TASK-057` 的 50 条 ask benchmark 数据集并收口治理同步

- 日期：2026-04-19
- task_id：`TASK-057`
- 类型：`Eval`
- 状态：`已完成`
- 验收结论：`完全满足`
- 对应任务：`TASK-057`
- 本会话唯一目标：为 `ASK_QA` 完成固定 `50` 条 query 的正式人工审核 benchmark 数据集，并把治理控制面从“默认进入 `TASK-057`”切到“默认进入 `TASK-058`”。

### 1. 本次目标

- 在正式 dataset 中落满 `50` 条 approved ask benchmark case，而不是继续停留在空文件或临时 smoke 副本。
- 保持 bucket 分布满足 `20` 单跳、`10` 多跳、`8` metadata/filter、`6` abstain/no-hit、`6` tool_allowed。
- 用最小验证证明正式数据文件和 review 工具链仍然合法。

### 2. 本次完成内容

- 在 [eval/benchmark/ask_benchmark_cases.json](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/eval/benchmark/ask_benchmark_cases.json) 中完成了 `50` 条正式 approved case 落库，最终 bucket 分布为：
  - `single_hop=20`
  - `multi_hop=10`
  - `metadata_filter=8`
  - `abstain_or_no_hit=6`
  - `tool_allowed=6`
- 保持 [eval/benchmark/ask_benchmark_review_backlog.json](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/eval/benchmark/ask_benchmark_review_backlog.json) 为空；本轮没有把任何 `revise / reject` 条目写入 backlog。
- 在 [backend/tests/test_ask_benchmark_dataset.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/tests/test_ask_benchmark_dataset.py) 中修正了一个过时断言：它之前强制正式 dataset 文件必须为空，现已改为检查“seeded dataset 文件形状合法且可被 loader 正常读取”。
- 在 [docs/TASK_QUEUE.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/TASK_QUEUE.md) 与 [docs/CURRENT_STATE.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/CURRENT_STATE.md) 中同步 `TASK-057` 完成事实，并将默认下一任务切到 `TASK-058`。

### 3. 本次未完成内容

- 没有实现 retrieval-only runner、rank-based 指标聚合或 mode 对比；这些仍属于 `TASK-058`。
- 没有实现真实 provider answer benchmark、`generated_answer` 主链路对比或 runtime gate trade-off 聚合；这些仍属于 `TASK-059`。
- 没有把“纯回答生成效果”的独立 answer-generation benchmark 单独立项；当前仍以 retrieval-grounded ask benchmark 为主。

### 4. 关键决策

- 放弃把 generator 继续打磨成当前主路径，改为以人工 / 半人工方式直接从仓库内容反推候选并逐批 review；原因是当前目标是尽快拿到首版 `50` 条合格正式集，而不是先把大规模自动扩样能力打磨完整。
- query 统一按“self-contained、可检索、适合全 vault RAG”收敛，不接受 `这篇笔记`、`这段` 这类依赖隐式上下文的指代式问法。
- 当前数据集同时保留 retrieval truth、answer truth 与行为 truth；原因是这套 benchmark 不是纯召回集，而是面向 ask 链路的 grounded benchmark。
- 发现测试仍假设正式 dataset 为空后，没有绕过验证，而是把测试更新到与新 contract 一致；原因是这个断口会直接误导后续收尾判断。

### 5. 修改过的文件

- [eval/benchmark/ask_benchmark_cases.json](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/eval/benchmark/ask_benchmark_cases.json)
- [backend/tests/test_ask_benchmark_dataset.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/tests/test_ask_benchmark_dataset.py)
- [docs/TASK_QUEUE.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/TASK_QUEUE.md)
- [docs/CURRENT_STATE.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/CURRENT_STATE.md)
- [docs/SESSION_LOG.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/SESSION_LOG.md)

### 6. 验证与测试

- 跑了什么命令
  - `./.conda/knowledge-steward/bin/python eval/benchmark/manage_ask_benchmark.py validate`
  - `PYTHONPATH=backend ./.conda/knowledge-steward/bin/python -m unittest backend.tests.test_ask_benchmark_dataset backend.tests.test_ask_benchmark_validation backend.tests.test_ask_benchmark_review`
- 结果如何
  - dataset / backlog 校验通过。
  - benchmark 相关 `59` 个 `unittest` 全部通过。
- 哪些没法验证
  - 本次没有运行 `TASK-058` 或 `TASK-059` 相关 runner，因为它们还未实现。
- 哪些只是静态修改
  - 正式 dataset JSON 写入、治理文档同步，以及一个 benchmark dataset 测试断言更新。

### 7. 范围偏移

- 会话中讨论过“这套数据更偏召回还是更偏生成评测”，但没有因此扩出新的 `medium`，也没有顺手开启 answer-generation 独立 benchmark。
- 候选生成器质量曾暴露出指代式 query 问题，但本会话没有继续投入 generator 打磨，而是回到人工 review 主路径；这属于同一 `TASK-057` 内的执行方式调整，不是新任务。

### 8. 未解决问题

- `TASK-058` 仍未把这 `50` 条 case 正式接入 retrieval-only runner，也还没有 `Recall@K / MRR / NDCG@10 / latency` 聚合输出。
- `TASK-059` 仍未把这 `50` 条 case 接到真实 provider 的 answer benchmark，也还没有 provider/model 维度的稳定结果文件。
- 当前 generator / candidate tooling 虽然存在，但还不能稳定直接产出高质量的 self-contained query；当前正式数据集主要靠人工 review 落库。

### 9. 新增风险 / 技术债 / 假设

- 风险：如果 `TASK-058` 迟迟不做，这 `50` 条数据只能证明“数据层已就绪”，还不能证明 FTS / vector / hybrid 的检索收益。
- 技术债：candidate generator 仍可能产出依赖隐式上下文的 query，后续如果要继续扩样本，需要先补质量过滤或继续人工兜底。
- 假设：当前最有价值的下一步不是继续扩到超过 `50` 条，而是先用这套固定数据把 retrieval layer 和 answer layer 分开跑通。

### 10. 下一步最优先任务

- 默认进入 `TASK-058`，基于这 `50` 条固定数据集建立 retrieval-only runner 与 rank-based 指标面板。
- 随后进入 `TASK-059`，把 ask 真正接到真实 provider 的 answer benchmark 与 runtime gate trade-off 评测。

### 11. 下一次新会话应该先读哪些文件

- [docs/TASK_QUEUE.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/TASK_QUEUE.md)
- [docs/CURRENT_STATE.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/CURRENT_STATE.md)
- [docs/SESSION_LOG.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/SESSION_LOG.md)
- [eval/benchmark/ask_benchmark_cases.json](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/eval/benchmark/ask_benchmark_cases.json)
- [eval/benchmark/ask_benchmark_spec.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/eval/benchmark/ask_benchmark_spec.md)
- [eval/README.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/eval/README.md)
- [eval/run_eval.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/eval/run_eval.py)
- [backend/app/services/ask.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/services/ask.py)
- [backend/app/retrieval/hybrid.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/retrieval/hybrid.py)

### 12. 当前最容易被追问的点

- 为什么这 `50` 条数据集不等于“answer generation benchmark 已完成”？
- 为什么当前阶段选择人工 review 主路径，而不是继续把 generator 打磨成自动扩样主路径？
- `tool_allowed` 和 `abstain_or_no_hit` 这两类 case 进入 `TASK-058` 后，retrieval 指标该怎么定义才不失真？

## [SES-20260418-02] 按双层评测方案重构 ask benchmark 主线任务定义

- 日期：2026-04-18
- task_id：`TASK-061`
- 类型：`Docs / Eval Governance`
- 状态：`已完成`
- 验收结论：`完全满足`
- 对应任务：`TASK-061`
- 本会话唯一目标：把 ask benchmark 主线从第一次登记时的“`TASK-057` 到 `TASK-060` 四段串行”重构为“`TASK-057` 到 `TASK-059` 三段主线 + `TASK-060` deferred”，并把 `TASK-059` 明确锁定为真实 provider 的 answer benchmark。

### 1. 本次目标

- 按刚确认的双层评测设计，重写 `TASK-057 / TASK-058 / TASK-059 / TASK-060` 的任务定义。
- 把 `CURRENT_STATE` 的默认下一任务链从 `TASK-057 -> TASK-058 -> TASK-059 -> TASK-060` 收敛为 `TASK-057 -> TASK-058 -> TASK-059`。
- 记录为什么 `TASK-059` 必须绑定真实 provider 与 ask 真实 `generated_answer` 路径。

### 2. 本次完成内容

- 在 [docs/TASK_QUEUE.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/TASK_QUEUE.md) 中新增 `TASK-061`，并重写 ask benchmark 主线定义：
  - `TASK-057`：固定 `50` 条 query 的数据集与样本协议
  - `TASK-058`：retrieval baseline 与 rank-based 指标面板
  - `TASK-059`：真实 provider 的 answer benchmark 与 runtime gate trade-off
  - `TASK-060`：改为 `deferred`，不再阻塞当前主线
- 在 [docs/CURRENT_STATE.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/CURRENT_STATE.md) 中补入 `TASK-061` 完成事实，更新默认下一任务、当前风险和建议先读文件。
- 删除了刚才那份未被采用的 superpowers spec 草稿，避免治理信息出现第二来源。
- 在本文件新增本次 governed session 记录，固化第二轮设计校准的原因与影响。

### 3. 本次未完成内容

- 没有实现 `TASK-057` 到 `TASK-059` 的任何 benchmark 代码。
- 没有修改 `eval/run_eval.py`、`backend/app/services/ask.py`、`backend/app/context/assembly.py` 或 `backend/app/quality/faithfulness.py` 的运行行为。
- 没有同步 [docs/PROJECT_MASTER_PLAN.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/PROJECT_MASTER_PLAN.md) 中仍引用旧四段 benchmark 主线的表述。

### 4. 关键决策

- 保留双层评测，而不是让所有 eval 都走真实 provider；原因是 regression 与 resume evidence 的职责不同。
- `TASK-059` 必须绑定真实 provider 与 ask 真实 `generated_answer` 路径；原因是当前 `provider_mode=none / mocked_cloud` 只能证明接线与降级，不足以证明生成质量。
- benchmark 首版固定 `50` 条 query、固定 canonical provider/model，并允许少量工具 query；原因是先要拿到单一且可讲的证据口径，而不是同时处理多 provider 波动。
- `TASK-060` 延后；原因是当前最关键的短板仍是“基础 benchmark 还没形成”，人工校准与报告导出不应继续阻塞第一阶段主线。

### 5. 修改过的文件

- [docs/TASK_QUEUE.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/TASK_QUEUE.md)
- [docs/CURRENT_STATE.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/CURRENT_STATE.md)
- [docs/SESSION_LOG.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/SESSION_LOG.md)
- [docs/superpowers/specs/2026-04-18-ask-resume-benchmark-design.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/superpowers/specs/2026-04-18-ask-resume-benchmark-design.md)（已删除）

### 6. 验证与测试

- 跑了什么命令
  - `rg -n "TASK-057|TASK-058|TASK-059|TASK-060|TASK-061|SES-20260418-02" docs/TASK_QUEUE.md docs/CURRENT_STATE.md docs/SESSION_LOG.md`
- 结果如何
  - 新的 `task_id` 与 `session_id` 已在三份治理文档中对齐出现；`TASK-060` 仅作为 deferred 保留，不再出现在默认下一任务主链中。
- 哪些没法验证
  - 本次是纯治理文档调整，没有运行 benchmark、后端或插件测试。
- 哪些只是静态修改
  - 本次全部改动均为任务定义、动态控制面与会话日志同步，不涉及代码行为变化。

### 7. 范围偏移

- 没有引入第二个 `medium` 实现任务。
- 没有顺手推进 `TASK-031 / TASK-032`，也没有提前开始 `TASK-057` 到 `TASK-059` 的实现。
- 没有保留刚才那份 superpowers spec；原因是你明确要求以 `project-session-governor` 的治理文档作为唯一落点。

### 8. 未解决问题

- `eval/run_eval.py` 目前仍只支持 `provider_mode=none / mocked_cloud`；真实 provider benchmark 的入口与 metadata 落盘仍待 `TASK-059` 实现。
- fixed `50` 条 query 数据集的文件落位、chunk locator helper 与 schema 校验脚本仍待 `TASK-057` 落地。
- [docs/PROJECT_MASTER_PLAN.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/PROJECT_MASTER_PLAN.md) 中仍可能残留旧的四段 benchmark 主线表述，当前继续作为 `tail_sync_item` 保留。

### 9. 新增风险 / 技术债 / 假设

- 风险：如果后续迟迟不推进 `TASK-059`，你仍然拿不到基于真实 provider 的 answer 指标，简历证据问题不会真正解决。
- 技术债：治理文档已经明确两层评测，但 `eval` 代码与目录结构还没有正式拆层。
- 假设：当前最优先的不是人工校准或报告导出，而是先跑通固定 `50` 条 query、固定 canonical provider/model 的基础 benchmark。

### 10. 下一步最优先任务

- 默认进入 `TASK-057`，构建固定 `50` 条 query 的人工标注 benchmark 数据集与样本协议。
- 随后进入 `TASK-058`，建立 retrieval baseline 与 rank-based 指标面板。
- 再进入 `TASK-059`，建立真实 provider 的 answer benchmark 与 runtime gate trade-off 评测。

### 11. 下一次新会话应该先读哪些文件

- [docs/TASK_QUEUE.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/TASK_QUEUE.md)
- [docs/CURRENT_STATE.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/CURRENT_STATE.md)
- [docs/SESSION_LOG.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/SESSION_LOG.md)
- [eval/run_eval.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/eval/run_eval.py)
- [backend/app/services/ask.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/services/ask.py)
- [backend/app/retrieval/hybrid.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/retrieval/hybrid.py)
- [backend/app/context/assembly.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/context/assembly.py)
- [backend/app/quality/faithfulness.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/quality/faithfulness.py)
- [backend/app/tools/registry.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/tools/registry.py)
- [sample_vault/](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/sample_vault)

### 12. 当前最容易被追问的点

- 为什么 `TASK-059` 必须接真实 provider，而不是继续沿用 `mocked_cloud`？
- 为什么 `TASK-060` 现在先 defer，而不是立刻做人工校准和报告导出？
- 为什么 benchmark 首版固定为单一 canonical provider/model，而不是多 provider 横向对比？

## [SES-20260418-01] 登记 ask benchmark 主线任务并重排动态控制面

- 日期：2026-04-18
- task_id：`TASK-056`
- 类型：`Docs / Eval Governance`
- 状态：`已完成`
- 验收结论：`完全满足`
- 对应任务：`TASK-056`
- 本会话唯一目标：把“当前 eval 更像 regression baseline，而不是 resume-grade benchmark”的诊断正式写入治理文档，并将后续主线拆成一组 ask-only benchmark `medium` 任务。

### 1. 本次目标

- 在 `TASK_QUEUE` 中登记一组新的 ask benchmark 任务，而不是继续口头依赖聊天历史。
- 把 `CURRENT_STATE` 的默认下一任务从 `TASK-031 / TASK-032` 切到 benchmark 主线。
- 在 `SESSION_LOG` 留下一份后续会话可直接接力的治理记录。

### 2. 本次完成内容

- 在 [docs/TASK_QUEUE.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/TASK_QUEUE.md) 中新增 `TASK-056` 到 `TASK-060`：
  - `TASK-056`：本次任务登记与控制面对齐
  - `TASK-057`：ask benchmark 数据集与样本协议
  - `TASK-058`：retrieval baseline 与 rank-based 指标面板
  - `TASK-059`：answer ablation 与 runtime gate trade-off 评测
  - `TASK-060`：人工校准、bad case taxonomy 与报告导出
- 在 [docs/CURRENT_STATE.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/CURRENT_STATE.md) 中补入 `TASK-056` 完成事实、benchmark 主线风险，并将默认下一任务切到 `TASK-057`。
- 在本文件新增本次 governed session 记录，固化任务选择理由、范围边界与 tail sync 说明。

### 3. 本次未完成内容

- 没有实现 `TASK-057` 到 `TASK-060` 的任何 benchmark 代码。
- 没有修改 `eval/run_eval.py`、golden case、retrieval、assembly 或 runtime gate 实现。
- 没有同步 [docs/PROJECT_MASTER_PLAN.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/PROJECT_MASTER_PLAN.md) 中仍指向 `TASK-031 / TASK-032` 的所有 `Next Action` 文案。

### 4. 关键决策

- 优先登记 ask-only benchmark，而不是同时把 governance / digest 一起拉进来；原因是当前最大短板是 ask 主链路缺 baseline、缺 ablation、缺人工校准。
- 把 benchmark 主线放到 `TASK-031 / TASK-032` 之前；原因是当前用户目标是“拿到可写进简历的技术结果数字”，不是先补副作用恢复或 FTS 成本问题。
- 先更新动态控制面，不一次性全量修改稳定主文档；原因是本轮重点是任务治理，不是重写整份路线文档。

### 5. 修改过的文件

- [docs/TASK_QUEUE.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/TASK_QUEUE.md)
- [docs/CURRENT_STATE.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/CURRENT_STATE.md)
- [docs/SESSION_LOG.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/SESSION_LOG.md)

### 6. 验证与测试

- 跑了什么命令
  - `rg -n "TASK-056|TASK-057|TASK-058|TASK-059|TASK-060|SES-20260418-01" docs/TASK_QUEUE.md docs/CURRENT_STATE.md docs/SESSION_LOG.md`
- 结果如何
  - 关键 `task_id` 与 `session_id` 已在三份治理文档中同时出现，未与现有编号冲突。
- 哪些没法验证
  - 本次是纯治理文档改动，没有运行 benchmark、后端或插件测试。
- 哪些只是静态修改
  - 本次全部改动均为任务治理与动态控制面对齐，不涉及代码行为变化。

### 7. 范围偏移

- 没有引入第二个 `medium` 实现任务。
- 没有顺手推进 `TASK-031 / TASK-032`，也没有提前开始 `TASK-057` 到 `TASK-060` 的实现。

### 8. 未解决问题

- [docs/PROJECT_MASTER_PLAN.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/PROJECT_MASTER_PLAN.md) 中仍有多处 `Next Action = TASK-031 / TASK-032` 的旧口径，当前作为 `tail_sync_item` 保留。
- ask benchmark 的数据文件格式、目录落位与 review rubric 仍待 `TASK-057` / `TASK-060` 决定。
- 当前 benchmark 主线只切到 ask，governance / digest 的 resume-grade 评测后续是否另起 umbrella 仍未决定。

### 9. 新增风险 / 技术债 / 假设

- 风险：如果后续不尽快推进 `TASK-057`，这次优先级调整会再次退化成“只有诊断，没有执行”。
- 技术债：稳定主文档与动态控制面暂时存在优先级口径差异，后续需要 selective sync。
- 假设：当前最值得先做的不是更多功能，而是先把 ask-only benchmark 打穿，拿到可辩护的技术结果数字。

### 10. 下一步最优先任务

- 默认进入 `TASK-057`，为 `ASK_QA` 构建人工标注 benchmark 数据集与样本协议。
- 随后进入 `TASK-058` 和 `TASK-059`，分别补 retrieval baseline 与 answer ablation。
- benchmark 主线收口后，再回到 `TASK-031 / TASK-032`。

### 11. 下一次新会话应该先读哪些文件

- [docs/TASK_QUEUE.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/TASK_QUEUE.md)
- [docs/CURRENT_STATE.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/CURRENT_STATE.md)
- [docs/SESSION_LOG.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/SESSION_LOG.md)
- [eval/run_eval.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/eval/run_eval.py)
- [eval/golden/ask_cases.json](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/eval/golden/ask_cases.json)
- [backend/app/retrieval/hybrid.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/retrieval/hybrid.py)
- [backend/app/context/assembly.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/context/assembly.py)
- [backend/app/quality/faithfulness.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/quality/faithfulness.py)
- [sample_vault/](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/sample_vault)

### 12. 当前最容易被追问的点

- 为什么当前要把 benchmark 放到 `TASK-031 / TASK-032` 之前？
- 为什么 ask benchmark 要先独立切出来，而不是继续把 governance / digest 混在同一条主线里？
- 为什么当前 `23` 条 eval case 仍不足以支撑简历级结果表述？
