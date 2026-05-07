# CURRENT_STATE

本文件是项目唯一的动态控制面入口。

它只承载高波动事实：

- 当前阶段
- 最近完成
- 默认下一任务
- 当前风险
- 新会话建议先读文件

稳定架构、模块边界、ADR 与长期风险继续以 [docs/PROJECT_MASTER_PLAN.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/PROJECT_MASTER_PLAN.md) 为准。
任务绑定与验收以 [docs/TASK_QUEUE.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/TASK_QUEUE.md) 为准。
最近相关会话与历史归档以 [docs/SESSION_LOG.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/SESSION_LOG.md) 为准。

## 当前阶段

- interview-first 主线 `TASK-030` 到 `TASK-042` 已全部收口。
- `TASK-043` 已在 `SES-20260323-02` 完成，当前文档控制面已拆成 `CURRENT_STATE / INTERVIEW_PLAYBOOK / CHANGELOG / archive` 分层。
- `TASK-044` 已在 `SES-20260327-01` 完成并合并到 `main`：ask / ingest / digest 正常路径的 checkpoint 持久化已迁到 LangGraph `SqliteSaver`，`workflow_checkpoint` 继续只承担业务元数据与恢复策略层。
- `TASK-045` 已由 `SES-20260327-02` 的第一阶段实现和 `SES-20260329-01` 的 validator 收口共同完成：ask 已新增 `get_note_outline`、fail-closed `find_backlinks` 与 verified-only tool reentry，插件写回已支持 `replace_section / add_wikilink`，后端 proposal persistence / resume 静态校验也已正式支持这两个新 op 并补齐 payload-specific validation。
- `TASK-047` 已在 `SES-20260329-02` 完成：ask 上下文装配层已从“去重 + 截断”升级为相关性过滤、来源多样性控制、结构化增强与加权预算分配四阶段管线，`ContextBundle` 现可输出 `source_notes / assembly_metadata`，prompt 与 citation 也已对齐 post-assembly 可见 evidence。
- `TASK-046` 已在 `SES-20260401-01` 完成：ask 已从线性三节点图重构为 `prepare_ask -> llm_call -> tool_node -> finalize_ask` 的图级 ReAct 循环，`run_minimal_ask` 主入口已移除，`AskWorkflowResult` 新增 `tool_call_rounds`，每轮 LLM / tool 节点都进入 LangGraph checkpoint 与 runtime trace。
- `TASK-049` 已在 `SES-20260406-02` 完成并合并到 `main`：ask 的 tool selection 现优先通过 API 级 `tools / tool_calls` 走 Structured Tool Calling，现有 `ToolSpec` 可直接映射为 OpenAI-compatible tools payload；对不支持 Structured Tool Calling 的 provider 保留 prompt-based fallback，`tool_node` 与 guardrail 执行链路不变。
- `TASK-048` 已在 `SES-20260401-02` 确认超出单个 `medium` 边界，现重定义为 umbrella，并拆为 `TASK-050` 到 `TASK-054` 五段执行。
- `TASK-050` 已在 `SES-20260401-02` 完成：ask runtime 已接入共享 faithfulness snapshot，对明显 `unsupported_claim` 的 generated answer 会保守降级为 `retrieval_only`，离线 eval 也已复用同一判定层。
- `TASK-051` 已在 `SES-20260401-03` 完成： [backend/app/quality/faithfulness.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/quality/faithfulness.py) 已升级为共享 claim-level faithfulness core，可输出 `entailed / contradicted / neutral` verdict，并在 embedding provider 可用时走更强的 semantic backend；[eval/run_eval.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/eval/run_eval.py) 也已让 ask / governance / digest 共用这套判定层，governance / digest 的 faithfulness 不再直接退回 `context_recall` 充当替代指标。
- `TASK-052` 已在 `SES-20260402-01` 完成：ask / digest runtime 已共用基于 claim-level semantic core 的 `RuntimeFaithfulnessSignal`；ask 对低分 generated answer 会保守降级为 `retrieval_only`，digest 现已输出结构化 `runtime_faithfulness` quality outcome，ask / digest trace 与 checkpoint serializer allowlist 也已对齐新 contract。
- `TASK-053` 已在 `SES-20260402-02` 完成并合并到 `main`：ask 离线评估现已稳定输出 Faithfulness / Answer Relevancy / Context Precision / Context Recall 四维度，`answer_relevancy` 成为正式 metric key，并保留 `relevancy` 兼容 alias；ask golden 已扩到 5 条以上 quality case，覆盖 grounded / unsupported / partial support。
- `TASK-054` 已在 `SES-20260406-01` 完成： [eval/run_eval.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/eval/run_eval.py) 现已按 scenario 输出 governance 的 `Rationale Faithfulness / Patch Safety` 与 digest 的 `Faithfulness / Coverage`， [eval/golden/governance_cases.json](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/eval/golden/governance_cases.json) 现已补到 3 条 governance golden case， [backend/tests/test_eval_runner.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/tests/test_eval_runner.py) 也已补齐 mixed ask / governance / digest overview 回归。
- `TASK-048` 已由 `TASK-050` 到 `TASK-054` 全部收口：跨链路内容质量评估与 runtime faithfulness 治理 umbrella 不再保留未完成的 `medium` 切片。
- `TASK-055` 已在 `SES-20260402-02` 作为 retroactive completed refactor 回填：backend / plugin / persistence / retrieval 已统一采用 `vault-relative` note path contract，输入层兼容 vault 内真实绝对路径并立即归一化，`/vault/...` 只作为历史迁移格式，普通执行路径拒绝。
- `TASK-056` 已在 `SES-20260418-01` 完成：基于 2026-04-18 的评测校准，已把“golden regression baseline -> resume-grade ask benchmark”正式登记为新的治理主线，并新增 `TASK-057` 到 `TASK-060` 四个 benchmark `medium`；动态控制面默认下一任务不再先回到 `TASK-031 / TASK-032`，而是先进入 ask-only benchmark 主线。
- `TASK-061` 已在 `SES-20260418-02` 完成：benchmark 主线已按第二轮设计校准重排为双层评测、三段执行：`TASK-057` 固定为 `50` 条 query 的数据集任务，`TASK-058` 固定为 retrieval baseline，`TASK-059` 固定为真实 provider 的 answer benchmark；`TASK-060` 已改为 deferred，不再阻塞当前主线。
- `TASK-057` 已在 `SES-20260419-01` 完成：`eval/benchmark/ask_benchmark_cases.json` 已落成 `50` 条正式人工审核 case，bucket 分布满足 `single_hop=20 / multi_hop=10 / metadata_filter=8 / abstain_or_no_hit=6 / tool_allowed=6`，`ask_benchmark_review_backlog.json` 当前为空，dataset `validate` 与三组 benchmark 相关 `unittest` 已通过。
- `TASK-058` 已在 `SES-20260422-01` 完成：retrieval benchmark runner、local-only preflight 与正式 dataset 接线都已落地，headline 子集固定为 `38` 条 case；当前 retrieval baseline 为 `fts_only Recall@10=0.2368 / NDCG@10=0.2368`、`vector_only Recall@10=0.6842 / NDCG@10=0.4612`、`hybrid_rrf Recall@10=0.7895 / NDCG@10=0.5636`。同时 FTS 已补齐中文自然语言、日期 / 版本号 hint、pre-limit truncation 与 identifier-only query 的检索回归。
- `TASK-059` 已在 `SES-20260424-02` 完成 v1：真实 provider answer benchmark 入口、固定 `10` 条 smoke subset、三种 answer variant 与 artifact metadata 已落地，并用 `qwen3.6-flash-2026-04-16` 跑通 smoke；当前结果只能证明真实生成链路与指标落盘可用，不能证明装配层或 runtime gate 已带来质量收益。
- `TASK-062` 已在 `SES-20260429-01` 完成，并在 `SES-20260430-01` 收口 benchmark tail：真实 provider answer benchmark 已新增可选 LLM-as-judge 语义正确性评分、五档 v2 rubric、judge provider/model 解耦配置、fail-soft 状态记录与 artifact replay judge CLI；4/30 针对 full `hybrid` 中的 `retrieval_only` 异常完成生成侧修复与定向重跑，当前合成 50-case 口径为 `judge_scored_count=50/50`、`judge_failed_count=0`、`judge_answer_correctness=0.805`、answer mode `generated_answer=49 / retrieval_only=0 / no_hits=1`。
- `SES-20260426-01` 已登记新的治理主线 `2026-04-26 skill mechanism`：拆为 `TASK-063` ~ `TASK-067` 共 5 个 medium，目标是把 INGEST_STEWARD / DAILY_DIGEST 链路的硬编码治理 / 复盘逻辑迁移成可枚举、可按需加载的 skill 机制；spec 完整说明见 [docs/superpowers/specs/2026-04-26-skill-mechanism-design.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/superpowers/specs/2026-04-26-skill-mechanism-design.md)。本主线在当前默认下一任务链路之后排队，不抢占 `TASK-031`。
- `SES-20260430-02` 已登记新的 `2026-04-30 v2 section-aware chunking` 主线：`TASK-068` 只完成治理拆分，后续实现拆为 `TASK-069` ~ `TASK-073`。目标是在保留 v1 heading chunking baseline 的前提下，引入 Note / Section / Chunk 三层 parallel index、统一 retrieval adapter、section-aware context assembly，并用同一 retrieval / answer benchmark case 集做 v1/v2 A/B；spec 见 [docs/superpowers/specs/2026-04-30-v2-section-chunking-design.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/superpowers/specs/2026-04-30-v2-section-chunking-design.md)。
- `TASK-069` 已在 `SES-20260430-03` 完成并提交 `75f6838`：v2 Note / Section / Chunk parallel index 已落地，SQLite schema 升到 `v9`，新增 `section_v2 / chunk_v2 / chunk_fts_v2 / chunk_embedding_v2`，full / scoped ingest 可显式 `build_v2_index=True` 或 CLI `--build-v2-index` 构建 v2 index；v1 ingest / retrieval 默认仍不变。验收期同步修复 4 个 full-suite 失败，ask runtime 现在会对 `LOW_CONFIDENCE` faithfulness outcome 保守降级，并把 prompt-visible tool result 作为 runtime faithfulness evidence。
- `TASK-070` 已在 `SES-20260430-04` 完成：新增统一 retrieval adapter 与 `v1_heading / v2_section_chunk` strategy resolver，支持全局默认 `KS_RETRIEVAL_CHUNKING_STRATEGY` 与 request metadata override；v2 FTS / vector / hybrid 已可消费 `chunk_fts_v2 / chunk_embedding_v2` 并返回 section/chunk metadata；ask 主链路、ingest related retrieval、read-only ask tool 与 retrieval benchmark 已统一走 adapter。生产默认仍为 `v1_heading`，不改变 case selection 或 answer prompt。
- `TASK-071` 已在 `SES-20260501-01` 完成并提交 `3829438`：ask context assembly 已支持 `v2_section_chunk` candidate 的 section-aware 装配，高分候选可在预算允许时扩展为完整 Section，中分保留 Chunk，低分过滤；`ContextBundle.assembly_metadata.expansion_trace` 记录 `chunking_strategy / expansion_mode / selected_section_id / selected_chunk_id / filtered_reason / diversity_limited`，v1 默认行为保持不变。
- `TASK-072` 已在 `SES-20260501-02` 完成并提交 `1a204f3`，随后又按 answer 层目标修正 retrieval metric contract：artifact 仍固定同一 `38` 条 headline case 与同一 v1/v2 A/B runner，但 `Recall@5 / Recall@10 / NDCG@10` 现按 `note_path + excerpt_anchor` 计算，用来回答“正确证据是否召回给 answer 层”；原严格 `note_path + heading_path + excerpt_anchor` 保留为 `LocatorExact@5 / LocatorExact@10 / LocatorNDCG@10`。最新本地 Ollama `bge-m3:latest` artifact 为 [eval/results/task-072-retrieval-ab-20260501-bge-m3-evidence.json](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/eval/results/task-072-retrieval-ab-20260501-bge-m3-evidence.json)：38-case `run_status=passed`，`hybrid_rrf` evidence `Recall@10` v1/v2 均为 `0.9737`，v2 `LocatorExact@10=0.8158`。默认策略仍为 `v1_heading`。
- `SES-20260501-03` 已登记 `TASK-074` 为 v2 chunking 主线下的新 `medium`，并完成 spec ([docs/superpowers/specs/2026-05-01-task-074-v2-local-heading-path-design.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/superpowers/specs/2026-05-01-task-074-v2-local-heading-path-design.md)，commit `48073f4`) 与 implementation plan ([docs/superpowers/plans/2026-05-01-task-074-v2-local-heading-path.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/superpowers/plans/2026-05-01-task-074-v2-local-heading-path.md)，commit `ce8b2c0`，13 个 TDD task)；isolation worktree 在 `.worktrees/task-074-local-heading-path/`（分支 `feature/task-074-local-heading-path`，从 `ce8b2c0` 派出）。目标是给 v2 chunk 加 `local_heading_path`、给 section 加 `member_heading_paths`，schema 升 `v10`，retrieval / metric / assembly / render / tools 全部通过 `local_heading_path or heading_path` 兜底，把 `TASK-072` 暴露的 `LocatorExact@10=0.8158` 修到 `≥ 0.95`。本任务不阻塞 `TASK-073`，但 spec §8 推荐先做 `TASK-074`，让 `TASK-073` answer benchmark 在干净的 heading metadata 上跑。implementation 留给下一会话，需先 `conda activate` 项目 env（baseline 验证发现 `/opt/anaconda3/bin/python` 缺 `fastapi` 等依赖）。
- `TASK-073` 已在 `SES-20260502-01` 完成工程与评测收口：answer benchmark 支持 `v1_heading / v2_section_chunk` 同 case A/B、variant filter、case limit、judge enabled/disabled 分支与 compare artifact replay judge；artifact 记录 strategy child results、selected case IDs、context expansion mode 与 prompt-visible citation text。装配层 `ASK_PER_SOURCE_LIMIT` 已从 `2` 调到 `5`，answer prompt 升到 `2026-05-02-grounded-v2` 并新增枚举型问题约束。最新 full A/B judge artifact `eval/results/task-073-limit5-full-ab-hybrid-assembly-judge-20260502.json`（未纳入 git）显示：`v2_section_chunk + hybrid` judge correctness `0.8400`，高于 `v1_heading + hybrid` 的 `0.8200`；但 `v2_section_chunk + hybrid_assembly` 为 `0.8050`，仍低于 raw `hybrid`。因此当前工程结论是：可以把 `v2_section_chunk + hybrid` 作为后续候选，但不默认启用 `hybrid_assembly`，默认策略切换仍需另开决策并最好等待 `TASK-074` 修复 heading metadata 后复跑。
- `TASK-074` 已在 `SES-20260502-02` 完成 implementation：v2 Section/Chunk 默认阈值改为 `section_min_chars=300 / section_max_chars=1500 / chunk_min_chars=150 / chunk_max_chars=750 / chunk_overlap_chars=40`，schema 升至 `v10` 并持久化 `member_heading_paths / is_pseudo / pseudo_ordinal / source_heading_path / local_heading_path / overlap_prefix_chars`；parser 支持 H2/H3/H4 candidate、H1/H5/H6 context folding、大 Section paragraph/list pseudo-section、oversized block split 与 Section-local overlap；retrieval、metrics、context assembly、render、ask tools 与 backlinks 已统一用 `local_heading_path or heading_path`。验收期通过目标套件 `142` tests、backend 全量 `447` tests 与 `git diff --check`。retrieval benchmark smoke 已用 `/private/tmp/task074-knowledge_steward.sqlite3` 完成临时 v2 index ingest，但本机 `ollama/bge-m3:latest` 在 sandbox 与非 sandbox 下均 `all_embedding_providers_failed`，所以没有新的 TASK-074 retrieval A/B artifact；默认策略仍为 `v1_heading`。
- `SES-20260502-03` 后续已 commit `9260331`：把 v2 section-aware assembly 中"同 section_id 重复候选"降级为 chunk 模式的 small fix 单独落库，避免同 Section 文本在 prompt evidence 中重复占用预算；该改动仅影响 v2 装配逻辑。
- `SES-20260502-03` 已登记新的 `medium` `TASK-075`：在 hybrid 粗排（RRF 融合）之后接入 `bge-reranker-v2-m3` 重排，新增独立模块 `backend/app/retrieval/rerank.py`，粗排窗口默认 `K=50`，配置默认关闭，并在 retrieval benchmark 加 baseline / +rerank A/B 对比；不在本任务切换默认开关、不进入 answer benchmark。本任务定位为 `2026-04-30 v2 section-aware chunking` 主线下的优化项，不抢占 `TASK-074 benchmark retry / 默认策略决策`。
- `SES-20260503-01` 已登记新的 `medium` `TASK-076`：在 retrieval 之前接入 LLM 查询解析层，把 query 解析为 `StructuredQuery`（语义内容 + per-field confidence-graded 字段 + multi-query 改写），按字段置信度路由到硬过滤（SQL WHERE）或模糊信号（RRF 后 score boost），按整体置信度路由到 multi-query（paraphrase / sub_question / both）；retrieval / answer 两层 benchmark 增加 `--with-query-parser / --compare-query-parser` 同集 A/B；配置默认关闭，runtime fail-soft + benchmark fail-closed。**用户在 SES-20260503-01 显式指定本任务优先级高于 `TASK-075`，`TASK-075` 推迟到 `TASK-076` 完成后启动 implementation。** spec 见 [docs/superpowers/specs/2026-05-03-task-076-query-parser-design.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/superpowers/specs/2026-05-03-task-076-query-parser-design.md)。

## 最近完成

| task_id | 日期 | 结果 |
| --- | --- | --- |
| `TASK-076` fix | 2026-05-05 | 第三轮 fts-raw passthrough fix（3 commits），hybrid_rrf Recall@10 = 0.8947 首次超过 parser_off baseline 0.8684（delta +0.0263），fts_only 仍未恢复（−0.3947）但 RRF 融合中 vector 增益（+0.0789）拉回，默认不切换 |
| `TASK-075` follow-up | 2026-05-07 | 已完成：F01-F06 7 commits 修复 v2 reranker regression → heading-aware doc construction + char-level truncation + use_fp16 + dead fail_soft removal + CLI mutex hoist + ollama Literal sync；F07 v2/v1 真机 A/B 验证：v2 hybrid_rrf NDCG@10 从 -0.086 逆转为 +0.0318，Recall@10 delta -0.0263 within threshold；backend 543 tests OK |
| `TASK-075` | 2026-05-06 | 已完成首版 implementation：rerank 模块 + hybrid 集成 + benchmark CLI + preflight + 真机 v1 A/B (NDCG@10 +0.11)；v2 A/B 退化（NDCG@10 -0.086），触发 follow-up fixes |
| `TASK-076` | 2026-05-04 | 已完成：LLM query parser 全部 18 个 TDD task implementation，backend 全量 `643` tests 通过；retrieval A/B 为 negative result（hybrid_rrf Recall@10 -0.3947），26/38 ok、12/38 failed；默认不切换，answer A/B 未跑（检索层已明确退化） |
| `TASK-074` | 2026-05-02 | 已完成：v2 sizing / pseudo-section / chunk split / 40-char Section-local overlap / local heading metadata / schema v10 / downstream local-heading fallback 全部落地；backend 全量 `447` tests 通过；`bge-m3:latest` retrieval benchmark 因本机 embedding provider `all_embedding_providers_failed` 未产出新 artifact，默认策略仍为 `v1_heading` |
| `TASK-073` | 2026-05-02 | 已完成：answer benchmark 支持 `v1_heading / v2_section_chunk` 同 case A/B、variant filter、case limit、compare artifact replay judge 与 prompt-visible citation scoring；full A/B judge 显示 `v2_section_chunk + hybrid` 为当前最佳（`0.8400`），`hybrid_assembly` 仍不建议默认启用，默认策略切换另开决策 |
| `TASK-074` 治理阶段 | 2026-05-01 | 在 `SES-20260501-03` 完成 spec + plan + worktree：登记新 medium `TASK-074`，spec 选定 "加 `local_heading_path` 字段 + `member_heading_paths`" 的 Approach 2，13 个 TDD task plan 落地，分支 `feature/task-074-local-heading-path` 已建（commit `48073f4 / ce8b2c0`），implementation 留给下一会话 |
| `TASK-072` | 2026-05-01 | 已完成并补正 metric contract：retrieval benchmark 支持 `--compare-strategies` 同集跑 `v1_heading / v2_section_chunk`，headline `Recall@10` 现衡量 `note_path + excerpt_anchor` evidence recall；最新 `bge-m3:latest` 38-case artifact 中 v1/v2 `hybrid_rrf Recall@10` 均为 `0.9737`，v2 `LocatorExact@10=0.8158` 暴露 heading locator 精度下降，默认策略仍为 `v1_heading` |
| `TASK-071` | 2026-05-01 | 已完成：为 `v2_section_chunk` candidate 落地 section-aware context assembly 与装配 trace，高分扩 Section、中分保 Chunk、低分过滤，并保留预算回退、单 note 多样性限制与 prompt-visible citation 兼容定位；backend 全量 `407` tests 通过，默认策略仍为 `v1_heading` |
| `TASK-070` | 2026-04-30 | 已完成：建立统一 retrieval adapter、chunking strategy resolver、v2 FTS / vector / hybrid retrieval primitives，并将 ask、ingest related retrieval、read-only ask tool 与 retrieval benchmark 接到同一策略表面；backend 全量 `401` tests 通过，默认策略仍为 `v1_heading` |
| `TASK-069` | 2026-04-30 | 已完成：落地 v2 Note / Section / Chunk parallel index，schema `v9` 新增 `section_v2 / chunk_v2 / chunk_fts_v2 / chunk_embedding_v2`，full / scoped ingest 支持显式 `build_v2_index` / `--build-v2-index`；v1 默认不变。验收期修复 answer benchmark prompt version 与 ask runtime `LOW_CONFIDENCE` 降级 / tool evidence 判定，backend 全量 `393` tests 通过 |
| `TASK-068` | 2026-04-30 | 已完成：登记 `2026-04-30 v2 section-aware chunking` 主线并拆分为 `TASK-069` 到 `TASK-073` 五个 implementation / eval medium；硬约束是 v1/v2 retrieval 对比使用同一正式 50-case 来源数据与同一 `TASK-058` headline 38-case 选择规则，answer 对比使用同一 case ID 集合 |
| `TASK-062` | 2026-04-30 | 已完成并补齐 benchmark tail：answer benchmark 接入可选 LLM-as-judge 语义正确性评分与五档 v2 rubric；judge provider/model 可与 answer model 解耦，artifact 支持 replay judge；4/30 修复生成侧 timeout、note-path 工具归一化、prompt-visible tool result 与重复工具请求问题后，`hybrid` 合成 50-case judge correctness 为 `0.805` |
| `TASK-049` | 2026-04-06 | 已完成：ask 现已优先使用 API 级 `tools / tool_calls` 做 Structured Tool Calling，`ToolSpec` 可直接映射为 tools payload；provider 不支持时保留 fallback，定向 backend `49/49` tests 与 ask eval `12/12` case 通过 |
| `TASK-054` | 2026-04-06 | 已完成：eval runner 现已按场景输出 governance 的 `Rationale Faithfulness / Patch Safety` 与 digest 的 `Faithfulness / Coverage`，governance golden 已补到 3 条 case，`backend.tests.test_eval_runner` 7 tests 与 5 条 targeted governance / digest eval case 通过 |
| `TASK-055` | 2026-04-06 | 已完成：跨 backend / plugin / persistence / retrieval 的 note path contract 已收敛为 `vault-relative`，输入层兼容 vault 内真实绝对路径并立即归一化，普通执行路径拒绝新的 `/vault/...`；相关 backend 179 tests 与 plugin 20 tests 通过，随后与 `TASK-053` 合流后的 `main` 继续通过 backend 180 tests |
| `TASK-056` | 2026-04-18 | 已完成：登记 `TASK-057` 到 `TASK-060` 四个 ask-only benchmark `medium`，并将动态控制面的默认下一任务切到 `TASK-057`，不再继续沿旧的 `TASK-031 / TASK-032` 优先级推进 |
| `TASK-061` | 2026-04-18 | 已完成：按双层评测方案重构 ask benchmark 主线定义，明确 `TASK-059` 必须接真实 provider 且 ask 真走 `generated_answer` 路径，并将 `TASK-060` 改为 deferred |
| `TASK-057` | 2026-04-19 | 已完成：正式 ask benchmark 数据集已落成 `50` 条 approved case，分布满足 `20 / 10 / 8 / 6 / 6`，`manage_ask_benchmark.py validate` 与 benchmark 相关 `59` 个 `unittest` 通过 |
| `TASK-058` | 2026-04-22 | 已完成：retrieval benchmark runner、local-only preflight 与 FTS query normalization / hint-aware reranking 修复已合并到 `main`，当前 headline `38` 条 case baseline 为 `hybrid_rrf Recall@10=0.7895 / NDCG@10=0.5636` |
| `TASK-059` | 2026-04-24 | 已完成 v1：真实 provider answer benchmark CLI、固定 10-case smoke、三种 variant、prompt version 与 artifact metadata 已落地；`qwen3.6-flash-2026-04-16` smoke 跑通，规则正确性评分暴露出需由 `TASK-062` 继续补语义 judge |
| `TASK-053` | 2026-04-06 | 已完成：ask eval 已正式输出 Faithfulness / Answer Relevancy / Context Precision / Context Recall 四维度，`answer_relevancy` 成为正式 metric key 并保留 `relevancy` alias；ask golden 已扩到 5 条以上 quality case，定向 eval runner 7 tests 与 ask eval 5 case 通过 |
| `TASK-052` | 2026-04-02 | 已完成：ask / digest runtime 已共用 `RuntimeFaithfulnessSignal`，ask 会在低分时保守降级为 `retrieval_only`，digest 新增结构化 `runtime_faithfulness` outcome 与 trace 字段；相关 backend 66 tests 全部通过 |
| `TASK-051` | 2026-04-02 | 已完成：共享 claim-level semantic faithfulness core 已落到 [backend/app/quality/faithfulness.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/quality/faithfulness.py)，`eval/run_eval.py` 已让 ask / governance / digest 共用同一套 claim verdict 层；相关 backend 15 tests 与 4 条 targeted eval case 全部通过 |
| `TASK-050` | 2026-04-01 | 已完成：共享 ask faithfulness 判定层已抽出到 `backend/app/quality/faithfulness.py`，ask runtime 会对 `unsupported_claim` 保守降级到 `retrieval_only`，相关 backend 45 tests 与 7 条 targeted eval case 全部通过 |
| `TASK-046` | 2026-04-01 | 已完成：ask 已收敛为 graph-only ReAct 循环，新增 `tool_call_rounds`，`tests.test_ask_workflow` 共 32 tests 与 2 条 ask eval case 全部通过 |
| `TASK-047` | 2026-03-29 | 已完成：ask 上下文装配层已升级为四阶段质量控制管线，`ContextBundle` 输出 `source_notes / assembly_metadata`，prompt 可见 `source_note_title / position_hint`，`tests.test_context_assembly + tests.test_ask_workflow` 共 54 tests 与 2 条 ask eval case 全部通过 |
| `TASK-045` | 2026-03-29 | 已完成：proposal validator 已正式支持 `replace_section / add_wikilink`，补齐 payload-specific validation、dangerous-pattern 拦截与 `add_wikilink` existing-note 约束；相关 backend 86 tests、plugin 11 tests 与 plugin build 全部通过 |
| `TASK-044` | 2026-03-27 | ask / ingest / digest 正常路径迁到 LangGraph `SqliteSaver`，保留 `workflow_checkpoint` 业务封装层 |
| `TASK-043` | 2026-03-23 | 新增 `CURRENT_STATE`、拆出 `INTERVIEW_PLAYBOOK` / `CHANGELOG`、建立 `TASK_QUEUE` / `SESSION_LOG` archive 结构 |

## 默认下一任务

- **TASK-075 已完整收口（SES-20260506-01）**。首版 implementation + follow-up fixes 两轮迭代完成：v2 NDCG@10 从 -0.086 逆转为 +0.0318，Recall@10 delta -0.0263 within threshold。分支 `feature/task-075-bge-rerank` ready to merge。下一任务取决于用户决策：
  - 如需合并 + 切默认：merge `feature/task-075-bge-rerank` → main，在 `.env` 设置 `KS_RETRIEVAL_RERANK_ENABLED=true`
  - 如需补跑 answer A/B：启动 TASK-075 Phase 2（answer benchmark + rerank）
  - 如需继续治理主线：TASK_QUEUE 中下一个 `planned` 任务
  - 启动会话先读 [docs/superpowers/specs/2026-05-06-task-075-followup-fixes-design.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/superpowers/specs/2026-05-06-task-075-followup-fixes-design.md) 与 [docs/superpowers/plans/2026-05-06-task-075-followup-fixes.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/superpowers/plans/2026-05-06-task-075-followup-fixes.md)。
  - TASK-076 answer A/B 未跑（retrieval delta 此前为负，未触发条件；现转正后可后续评估）
  - TASK-076 v2 dataset artifact: `eval/results/task-076-query-parser-ab-fts-raw-20260505-deepseek-v4-flash.json`
- **`TASK-075` BGE reranker 已完成**（SES-20260506-01 follow-up fixes）：分支 `feature/task-075-bge-rerank` ready to merge。
- 暂缓 **补跑 TASK-074 retrieval benchmark / 默认策略决策任务**：仍 blocked 在本机 `ollama/bge-m3:latest` 不可用；该决策不被 `TASK-075` 抢占，但会被 `TASK-075` 的 A/B 结果增量丰富。
  - `TASK-073` 已完成，但其 full A/B 结论不等于默认切换结论：`v2_section_chunk + hybrid` 当前最好，`hybrid_assembly` 仍不建议默认启用。
  - 默认策略切换必须另开决策任务，并建议在本机 `ollama/bge-m3:latest` 可用后先重跑 retrieval + answer 两层关键 artifact。
- 原默认 `TASK-031` 仍保留为 planned，但当前不抢占用户指定的 v2 chunking 主线
  - 主题：为“本地写回成功但 `/workflows/resume` 失败”补跨会话恢复入口。
- 新主线 `2026-04-26 skill mechanism`：在当前 v2 chunking 主线或用户显式切回后开始执行
  - 入口顺序固定为 `TASK-063` → `TASK-064` → `TASK-065` → `TASK-066` → `TASK-067`，每个会话只能绑定其中一个 medium。
  - 主题：把 INGEST_STEWARD / DAILY_DIGEST 的硬编码治理 / 复盘做法迁移成可枚举、可按需加载的 skill 机制；ask 链路 ReAct 循环抽出为共享 `LLMWithToolsRunner` 复用。
  - 启动会话先读 [docs/superpowers/specs/2026-04-26-skill-mechanism-design.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/superpowers/specs/2026-04-26-skill-mechanism-design.md) 中对应 task 的 section（spec §6 与 §9 已写明每个 task 的“启动会话先读”清单）。
- 若回溯刚完成的 `TASK-059`
  - 主题：已完成 v1；`TASK-062` 已补上 LLM-as-judge 语义评分并完成 `hybrid` 单 variant 验证，4/30 修复生成侧回退问题后的合成 50-case judge correctness 为 `0.805`；完整三 variant full run、token / cost 统计与更稳定的 judge reason taxonomy 仍是后续尾项，不应继续塞回 `TASK-059`。
- 旧 `TASK-060` 已从 active queue 删除
  - 主题：原人工校准、bad case taxonomy 与报告导出任务不再作为独立 `medium` 维护；历史定义已随 2026-04-24 active backlog 瘦身归档。
- 若回溯刚完成的 `TASK-058`
  - 主题：已完成；仅剩 residual hybrid misses taxonomy、query bucket 聚合与 rewrite / chunking 覆盖判断等 `small` 尾项，不应再单独开一个新的 `medium`。
- 若回溯刚完成的 `TASK-049`
  - 主题：已完成；仅剩 ToolSpec `description` 字段评估、tools token 消耗 trace 与 parallel tool calls 评估三个 `small` 尾项，不应再单独开一个 `medium`。
- 若回溯刚完成的 `TASK-054`
  - 主题：已完成；仅剩 Patch Safety 违规项分类标签稳定化与 digest coverage 关键事实标注规范两个 `small` 尾项，不应再单独开一个 `medium`。
- 若回溯刚完成的 `TASK-053`
  - 主题：已完成；仅剩 Context Recall 标注规范与 answer relevancy deterministic fallback 两个 `small` 尾项，不应再单独开一个 `medium`。
- 若回溯刚完成的 `TASK-055`
  - 主题：已完成；仅剩历史 `/vault/...` 样例清理与真实旧库覆盖率抽样两个 `small` 尾项，不应再单独开一个 `medium`。
- 若回溯刚完成的 `TASK-052`
  - 主题：已完成；仅剩 runtime faithfulness score 的插件侧暴露与 digest `low_confidence` 更细粒度 reason code 两个 `small` 尾项，不应再单独开一个 `medium`。
- 若查看原 umbrella：`TASK-048`
  - 主题：已由 `TASK-050` 到 `TASK-054` 全部完成，不应再作为单个 `medium` 直接执行。
- 若先补检索路径的可持续性：`TASK-032`
  - 主题：把 scoped ingest 从整库 FTS 重建收敛为局部 FTS 同步。
- 若回溯刚完成的 `TASK-046`
  - 主题：已完成；仅剩 token 消耗累计统计、多轮 tool-call eval case 与循环中间 context 增量去重三个 `small` 尾项，不应再单独开一个 `medium`。
- 若回溯刚完成的 `TASK-047`
  - 主题：已完成；仅剩 assembly trace、diversity overflow 备选池与相关性阈值 eval 覆盖三个 `small` 尾项，不应再单独开一个 `medium`。
- 若回溯刚完成的 `TASK-045`
  - 主题：已完成；仅剩 `replace_section.max_changed_lines` 与 validator 配置化两个 `small` 尾项，不应再单独开一个 `medium`。
- 若回溯刚完成的 `TASK-051`
  - 主题：已完成；claim 拆解的中文停用词 / allowlist 仍未落地，而 runtime score / threshold / low-confidence trace 已由 `TASK-052` 的 shared runtime signal 先补到运行时层，不应再单独开一个 `medium`。

## 当前风险

- **默认 DB `data/knowledge_steward.sqlite3` 已恢复 vector 索引**（2026-05-02 21:15-21:17 Phase 0 实测：v1 `chunk_embedding=1057` / v2 `chunk_embedding_v2=627`，全部 `local/ollama/bge-m3` 1024 dim）。早些 `chunk_embedding=0` 的根因已定位：`backend/app/config.py` 没用 dotenv，`backend/.env` 不被自动加载，没有先 `set -a && source backend/.env && set +a` 的话 `KS_LOCAL_EMBEDDING_MODEL` 是空字符串、`local_target` 返回 `None`、ingest 静默 disable embedding sync 但照写 chunks。这条 root cause 已落到 TASK-075 的 derived `small`（dotenv 自动加载与显式 disabled_reason 提示）。
  - 历史含义：SES-20260502-02 标的 `all_embedding_providers_failed` 也来自同一根因；TASK-072 / 073 的 artifact 是当时（5/1）真有 embeddings 的快照，但 5/2 06:41 那次 ingest 没 source `.env` 把 embedding 表写回空。
  - 当前重建流程：`ollama serve` + `set -a && source backend/.env && set +a` + `python -m app.indexing.ingest --build-v2-index`。
- **ollama 不能正确跑 cross-encoder reranker**（2026-05-02 现查 [ollama issue #3368](https://github.com/ollama/ollama/issues/3368)、ollama 社区 `qllama/bge-reranker-v2-m3` 仅给 `/api/embed` 用法且 GGUF runtime 无 classification head）。TASK-075 spec 已锁定 `provider=huggingface` 单路径，不实现 ollama stub。
- `TASK-073` 的 full A/B 已覆盖 `hybrid / hybrid_assembly` 与 `v1_heading / v2_section_chunk`，但这是单次真实 provider artifact（answer `deepseek-v4-flash`、judge `deepseek-v4-pro`），且 `hybrid_assembly` 低于 raw `hybrid`；不应把单次结果直接升级为默认策略切换。
- `TASK-062` 已补上 answer benchmark 的 LLM-as-judge 语义评分；历史 `hybrid` 合成口径仍保留为 benchmark tail 背景，不再代表最新 v1/v2 A/B 结论。
- 2026-04-29 的历史 full artifact `/tmp/task-062-full-hybrid-v2-judge-20260429.json` 暴露出 `retrieval_only=35/50`，但 4/30 已追因为 dated answer model 403、最终生成 timeout、tool result 未回显给 tool-selection prompt、basename note path 未归一化等生成侧问题。当前合成 50-case 口径为 `generated_answer=49`、`retrieval_only=0`、`no_hits=1`、`judge_answer_correctness=0.805`；这不是单一 fresh full artifact，若对外发布严格结果，应再跑一次完整 fresh full。
- 当前剩余 `incorrect=6` 属于正常暴露的上游失败样本：包括检索漏召、工具目标错召和生成幻觉；它们不说明 judge 指标失效，反而应作为后续 retrieval / tool targeting / grounded generation taxonomy 的输入。
- rule score 继续只适合作为 deterministic smoke / drift protection；正式质量解释应优先看 judge score，但 judge 本身仍有外部 provider 成本、延迟、模型一致性与 prompt drift 风险。
- ask runtime faithfulness 现在会对 `LOW_CONFIDENCE` 与 `DOWNGRADE_TO_RETRIEVAL_ONLY` 都保守降级，且 prompt-visible `load_note_excerpt / get_note_outline / find_backlinks` tool result 会作为额外 evidence；这只是 runtime guardrail 语义修正，不等同于新的 answer benchmark 质量结论。
- v2 section-aware parallel index、统一 retrieval adapter、section-aware context assembly、retrieval A/B runner 与 answer A/B runner 已实现。`TASK-074` 已修正合并 section 后的 local heading metadata，并让 prompt / metric / tools 统一 fallback；但新的 `bge-m3:latest` retrieval A/B 因本机 embedding provider `all_embedding_providers_failed` 尚未产出，所以不能声称 `LocatorExact@10` 已达到目标，也不能直接切默认策略。
- v1/v2 retrieval 对比能力已经强制使用同一正式 50-case 来源数据与同一 `TASK-058` headline 子集（当前 `38` 条：`single_hop / multi_hop / metadata_filter` 且 `allow_tool=false`），并对 selected case IDs 不一致 fail-closed；headline metric 现只衡量 answer 层可消费的 evidence recall，locator exact 只作为诊断指标。
- v2 context assembly 已记录 `expansion_mode`、source diversity 与 filtered reason；`TASK-073` 的 answer artifact 已消费这些 trace 字段，并暴露完整 Section 扩展可能降低 evidence density、诱导模型综合裁决的风险。
- 当前 evidence-level retrieval baseline 仍有 `1` 个 `hybrid_rrf` miss case（`ask_case_039`），locator-exact 层仍暴露 v2 heading metadata 对合并 section 的不适配；后续若继续 retrieval 尾项，应区分 answer evidence miss 与 locator precision miss。
- `TASK-046` 已完成，但仍留有三个 `small` 尾项：ReAct 循环还没有 token 消耗累计统计、多轮工具调用场景还没有独立 eval golden case，循环中间 context 的增量去重也还没落地。
- `TASK-047` 已完成，但仍留有三个 `small` 尾项：`assembly_metadata` 还没有写入结构化 trace，多样性淘汰的 chunk 还没有备选池，相关性阈值比例也还缺离线 eval 覆盖。
- `TASK-045` 已完成，但仍留有两个 `small` 尾项：`replace_section` 的 `max_changed_lines` 安全检查尚未落地，proposal validator 的阈值 / 白名单也还没抽到配置层。
- `TASK-052` 已完成，但仍留有两个 `small` 尾项：runtime faithfulness score 还没有作为可选质量元数据暴露给插件侧，digest 的 `low_confidence` 文案 reason code 也还较粗。
- `TASK-051` 已完成，但 claim 拆解的中文停用词 / allowlist 仍未落地；运行时阈值、score 与 low-confidence trace 已由 `TASK-052` 的 shared runtime signal 在 ask / digest 链路先补齐。
- note path contract 已收敛为 `vault-relative`，但历史 `/vault/...` 样例、旧 eval artifact 或外部旧库仍可能残留伪绝对路径；新增 fixture / API payload 不应再重新写回这种格式。
- `TASK-054` 已完成，但仍留有两个 `small` 尾项：Patch Safety 的违规项分类标签还不稳定，digest coverage 的关键事实抽取标注规范也还未收敛。
- 控制面与副作用面仍有断口：本地写回成功但后端记账失败时，当前还没有跨会话恢复入口，对应 `TASK-031`。
- scoped ingest 仍会整库重建 `chunk_fts`，一旦 approval 高频触发，成本会持续放大，对应 `TASK-032`。
- 新主线 `2026-04-26 skill mechanism` 的 5 个 medium 已登记但尚未实现；`TASK-063` 完成前不要让任何会话在 ingest / digest 链路里先实现 skill 节点，否则会与 ask 的 ReAct 代码出现两份执行机制。

## 默认读取顺序

新会话默认按以下顺序读取：

1. [docs/TASK_QUEUE.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/TASK_QUEUE.md)
2. [docs/CURRENT_STATE.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/CURRENT_STATE.md)
3. [docs/SESSION_LOG.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/SESSION_LOG.md) 中最近相关记录
4. 相关代码入口文件

## 建议先读文件

### 若继续 `TASK-076`（LLM query parser + structured filter + multi-query A/B）

- [docs/superpowers/specs/2026-05-03-task-076-query-parser-design.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/superpowers/specs/2026-05-03-task-076-query-parser-design.md)
- [backend/app/retrieval/strategy.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/retrieval/strategy.py)（接入点 `search_retrieval`）
- [backend/app/retrieval/hybrid.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/retrieval/hybrid.py)（fuse 后插入 fuzzy boost）
- [backend/app/retrieval/sqlite_fts.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/retrieval/sqlite_fts.py)（hard filter SQL 翻译）
- [backend/app/retrieval/sqlite_vector.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/retrieval/sqlite_vector.py)（同上）
- [backend/app/contracts/workflow.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/contracts/workflow.py)（`RetrievedChunkCandidate / RetrievalSearchResponse / ContextAssemblyMetadata` 扩展）
- [backend/app/config.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/config.py)（`QueryParserConfig` 接入）
- [backend/app/indexing/store.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/indexing/store.py)（确认 `note.note_type / tags_json / created_at / updated_at / daily_note_date` 列存在）
- [backend/app/indexing/parser.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/indexing/parser.py)（`_infer_note_type` 现有枚举）
- [backend/app/benchmark/ask_retrieval_benchmark.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/benchmark/ask_retrieval_benchmark.py)
- [backend/app/benchmark/ask_retrieval_preflight.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/benchmark/ask_retrieval_preflight.py)
- [backend/app/benchmark/ask_answer_benchmark.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/benchmark/ask_answer_benchmark.py)
- [backend/app/benchmark/ask_answer_benchmark_preflight.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/benchmark/ask_answer_benchmark_preflight.py)
- [eval/benchmark/run_retrieval_benchmark.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/eval/benchmark/run_retrieval_benchmark.py)
- [eval/benchmark/run_answer_benchmark.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/eval/benchmark/run_answer_benchmark.py)

### 若继续 `TASK-075`（BGE reranker + retrieval benchmark A/B，被 TASK-076 抢占）

- [docs/superpowers/specs/2026-05-02-task-075-bge-rerank-design.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/superpowers/specs/2026-05-02-task-075-bge-rerank-design.md)
- [docs/superpowers/plans/2026-05-02-task-075-bge-rerank.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/superpowers/plans/2026-05-02-task-075-bge-rerank.md)
- [backend/app/retrieval/hybrid.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/retrieval/hybrid.py)
- [backend/app/retrieval/strategy.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/retrieval/strategy.py)
- [backend/app/retrieval/embeddings.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/retrieval/embeddings.py)
- [backend/app/contracts/workflow.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/contracts/workflow.py)
- [backend/app/config.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/config.py)
- [backend/app/benchmark/ask_retrieval_benchmark.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/benchmark/ask_retrieval_benchmark.py)
- [backend/app/benchmark/ask_retrieval_modes.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/benchmark/ask_retrieval_modes.py)
- [backend/app/benchmark/ask_retrieval_preflight.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/benchmark/ask_retrieval_preflight.py)
- [eval/benchmark/run_retrieval_benchmark.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/eval/benchmark/run_retrieval_benchmark.py)

### 若继续 `2026-04-30 v2 section-aware chunking` 主线（TASK-074 benchmark retry / 默认策略决策）

- [docs/superpowers/specs/2026-04-30-v2-section-chunking-design.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/superpowers/specs/2026-04-30-v2-section-chunking-design.md)
- [docs/superpowers/specs/2026-05-02-task-074-v2-sizing-pseudo-overlap-local-heading-design.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/superpowers/specs/2026-05-02-task-074-v2-sizing-pseudo-overlap-local-heading-design.md)
- [docs/superpowers/plans/2026-05-02-task-074-v2-sizing-pseudo-overlap-local-heading.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/superpowers/plans/2026-05-02-task-074-v2-sizing-pseudo-overlap-local-heading.md)
- [backend/app/indexing/parser.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/indexing/parser.py)
- [backend/app/indexing/store.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/indexing/store.py)
- [backend/app/indexing/ingest.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/indexing/ingest.py)
- [backend/app/retrieval/sqlite_fts.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/retrieval/sqlite_fts.py)
- [backend/app/retrieval/sqlite_vector.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/retrieval/sqlite_vector.py)
- [backend/app/retrieval/hybrid.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/retrieval/hybrid.py)
- [backend/app/retrieval/strategy.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/retrieval/strategy.py)
- [backend/app/context/assembly.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/context/assembly.py)
- [eval/benchmark/run_retrieval_benchmark.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/eval/benchmark/run_retrieval_benchmark.py)
- [backend/app/benchmark/ask_retrieval_benchmark.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/benchmark/ask_retrieval_benchmark.py)
- [backend/app/benchmark/ask_retrieval_modes.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/benchmark/ask_retrieval_modes.py)
- [backend/app/benchmark/ask_retrieval_metrics.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/benchmark/ask_retrieval_metrics.py)
- [backend/app/benchmark/ask_retrieval_preflight.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/benchmark/ask_retrieval_preflight.py)
- [eval/benchmark/run_answer_benchmark.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/eval/benchmark/run_answer_benchmark.py)
- [backend/app/benchmark/ask_answer_benchmark.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/benchmark/ask_answer_benchmark.py)
- [backend/app/benchmark/ask_answer_benchmark_variants.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/benchmark/ask_answer_benchmark_variants.py)
- [backend/app/benchmark/ask_answer_benchmark_preflight.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/benchmark/ask_answer_benchmark_preflight.py)
- [backend/app/benchmark/ask_answer_benchmark_scoring.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/benchmark/ask_answer_benchmark_scoring.py)
- [backend/app/benchmark/ask_answer_benchmark_judge.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/benchmark/ask_answer_benchmark_judge.py)
- [eval/benchmark/ask_benchmark_cases.json](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/eval/benchmark/ask_benchmark_cases.json)

### 若回溯已完成的 `TASK-046`

- [backend/app/contracts/workflow.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/contracts/workflow.py)
- [backend/app/graphs/ask_graph.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/graphs/ask_graph.py)
- [backend/app/graphs/state.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/graphs/state.py)
- [backend/app/services/ask.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/services/ask.py)
- [backend/tests/test_ask_workflow.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/tests/test_ask_workflow.py)

### 若回溯已完成的 `TASK-047`

- [backend/app/context/assembly.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/context/assembly.py)
- [backend/app/context/render.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/context/render.py)
- [backend/app/services/ask.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/services/ask.py)
- [backend/app/contracts/workflow.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/contracts/workflow.py)
- [backend/tests/test_context_assembly.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/tests/test_context_assembly.py)
- [backend/tests/test_ask_workflow.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/tests/test_ask_workflow.py)

### 若回溯已完成的 `TASK-045`

- [backend/app/services/proposal_validation.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/services/proposal_validation.py)
- [backend/app/indexing/store.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/indexing/store.py)
- [backend/app/tools/registry.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/tools/registry.py)
- [backend/app/services/ask.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/services/ask.py)
- [plugin/src/writeback/applyProposalWriteback.ts](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/plugin/src/writeback/applyProposalWriteback.ts)

### 若继续 `TASK-031`

- [plugin/src/views/KnowledgeStewardView.ts](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/plugin/src/views/KnowledgeStewardView.ts)
- [plugin/src/writeback/applyProposalWriteback.ts](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/plugin/src/writeback/applyProposalWriteback.ts)
- [backend/app/services/resume_workflow.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/services/resume_workflow.py)
- [docs/archive/session_logs/SESSION_LOG_2026-03.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/archive/session_logs/SESSION_LOG_2026-03.md)

### 若继续 `TASK-032`

- [backend/app/indexing/ingest.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/indexing/ingest.py)
- [backend/app/indexing/store.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/indexing/store.py)
- [backend/app/retrieval/sqlite_fts.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/retrieval/sqlite_fts.py)
  - [docs/archive/task_queue/TASK_QUEUE_20260323_pre_split.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/archive/task_queue/TASK_QUEUE_20260323_pre_split.md)

### 若继续 `2026-04-26 skill mechanism` 主线（`TASK-063` ~ `TASK-067`）

- [docs/superpowers/specs/2026-04-26-skill-mechanism-design.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/superpowers/specs/2026-04-26-skill-mechanism-design.md)
- [backend/app/graphs/ask_graph.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/graphs/ask_graph.py)
- [backend/app/services/ask.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/services/ask.py)
- [backend/app/graphs/ingest_graph.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/graphs/ingest_graph.py)
- [backend/app/graphs/digest_graph.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/graphs/digest_graph.py)
- [backend/app/services/ingest_proposal.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/services/ingest_proposal.py)
- [backend/app/services/digest.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/services/digest.py)
- [backend/app/tools/registry.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/tools/registry.py)
- [backend/app/contracts/workflow.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/contracts/workflow.py)

### 若回溯 `TASK-062` 或继续 `TASK-059` / `TASK-058` 尾项

- [eval/benchmark/ask_benchmark_cases.json](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/eval/benchmark/ask_benchmark_cases.json)
- [eval/benchmark/ask_benchmark_spec.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/eval/benchmark/ask_benchmark_spec.md)
- [eval/benchmark/run_answer_benchmark.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/eval/benchmark/run_answer_benchmark.py)
- [eval/benchmark/judge_answer_benchmark_artifact.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/eval/benchmark/judge_answer_benchmark_artifact.py)
- [eval/run_eval.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/eval/run_eval.py)
- [eval/README.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/eval/README.md)
- [backend/app/benchmark/ask_answer_benchmark.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/benchmark/ask_answer_benchmark.py)
- [backend/app/benchmark/ask_answer_benchmark_judge.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/benchmark/ask_answer_benchmark_judge.py)
- [backend/app/benchmark/ask_answer_benchmark_replay.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/benchmark/ask_answer_benchmark_replay.py)
- [backend/app/benchmark/ask_answer_benchmark_scoring.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/benchmark/ask_answer_benchmark_scoring.py)
- [backend/app/services/ask.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/services/ask.py)
- [backend/app/retrieval/hybrid.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/retrieval/hybrid.py)
- [backend/app/context/assembly.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/context/assembly.py)
- [backend/app/quality/faithfulness.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/quality/faithfulness.py)
- [backend/app/tools/registry.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/tools/registry.py)
- [sample_vault/](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/sample_vault)

### 若回溯已完成的 `TASK-049`

- [backend/app/services/ask.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/services/ask.py)
- [backend/app/tools/registry.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/tools/registry.py)
- [backend/app/context/render.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/context/render.py)
- [backend/app/graphs/ask_graph.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/graphs/ask_graph.py)
- [backend/app/contracts/workflow.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/contracts/workflow.py)

### 若回溯已完成的 `TASK-051`

- [backend/app/quality/faithfulness.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/quality/faithfulness.py)
- [backend/app/quality/__init__.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/quality/__init__.py)
- [eval/run_eval.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/eval/run_eval.py)
- [backend/tests/test_faithfulness.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/tests/test_faithfulness.py)
- [backend/tests/test_ask_guardrails.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/tests/test_ask_guardrails.py)
- [backend/tests/test_eval_runner.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/tests/test_eval_runner.py)
- [eval/golden/ask_cases.json](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/eval/golden/ask_cases.json)
- [eval/golden/governance_cases.json](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/eval/golden/governance_cases.json)
- [eval/golden/digest_cases.json](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/eval/golden/digest_cases.json)

### 若回溯已完成的 `TASK-052`

- [backend/app/quality/faithfulness.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/quality/faithfulness.py)
- [backend/app/services/ask.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/services/ask.py)
- [backend/app/guardrails/ask.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/guardrails/ask.py)
- [backend/app/services/digest.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/services/digest.py)
- [backend/app/graphs/ask_graph.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/graphs/ask_graph.py)
- [backend/app/graphs/digest_graph.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/graphs/digest_graph.py)
- [backend/app/graphs/runtime.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/graphs/runtime.py)
- [backend/app/contracts/workflow.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/contracts/workflow.py)
- [backend/tests/test_faithfulness.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/tests/test_faithfulness.py)
- [backend/tests/test_ask_workflow.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/tests/test_ask_workflow.py)
- [backend/tests/test_digest_workflow.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/tests/test_digest_workflow.py)

### 若回溯已完成的 `TASK-053`

- [backend/app/quality/faithfulness.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/quality/faithfulness.py)
- [eval/run_eval.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/eval/run_eval.py)
- [eval/golden/ask_cases.json](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/eval/golden/ask_cases.json)
- [backend/tests/test_eval_runner.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/tests/test_eval_runner.py)
- [backend/tests/test_ask_workflow.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/tests/test_ask_workflow.py)

### 若回溯已完成的 `TASK-055`

- [backend/app/path_semantics.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/path_semantics.py)
- [backend/app/services/proposal_validation.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/services/proposal_validation.py)
- [backend/app/indexing/store.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/indexing/store.py)
- [backend/app/indexing/ingest.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/indexing/ingest.py)
- [backend/app/services/ingest_proposal.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/services/ingest_proposal.py)
- [backend/app/services/rollback_workflow.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/services/rollback_workflow.py)
- [backend/app/tools/ask_tools.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/tools/ask_tools.py)
- [backend/app/retrieval/sqlite_fts.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/retrieval/sqlite_fts.py)
- [plugin/src/writeback/pathSemantics.ts](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/plugin/src/writeback/pathSemantics.ts)
- [plugin/src/writeback/applyProposalWriteback.ts](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/plugin/src/writeback/applyProposalWriteback.ts)
- [plugin/src/writeback/writeback.test.ts](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/plugin/src/writeback/writeback.test.ts)

### 若回溯已完成的 `TASK-054`

- [backend/app/services/ingest_proposal.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/services/ingest_proposal.py)
- [backend/app/services/digest.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/app/services/digest.py)
- [eval/run_eval.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/eval/run_eval.py)
- [eval/golden/governance_cases.json](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/eval/golden/governance_cases.json)
- [eval/golden/digest_cases.json](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/eval/golden/digest_cases.json)
- [eval/golden/resume_cases.json](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/eval/golden/resume_cases.json)
- [backend/tests/test_eval_runner.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/backend/tests/test_eval_runner.py)

## 历史归档

- 任务队列完整快照：
  [docs/archive/task_queue/TASK_QUEUE_20260323_pre_split.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/archive/task_queue/TASK_QUEUE_20260323_pre_split.md)
- 会话日志 2026-03 月归档：
  [docs/archive/session_logs/SESSION_LOG_2026-03.md](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/docs/archive/session_logs/SESSION_LOG_2026-03.md)
