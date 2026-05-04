# TASK-076 LLM Query Parser — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 在 retrieval 之前接入 LLM 查询解析层，把 query 解析为 `StructuredQuery`（语义内容 + per-field confidence-graded 字段 + multi-query 改写），按字段置信度路由到硬过滤或模糊信号，按整体置信度路由到 multi-query；retrieval / answer 两层 benchmark 增加 `--with-query-parser / --compare-query-parser` 同集 A/B；配置默认关闭，runtime fail-soft + benchmark fail-closed。

**Architecture:** 新增独立模块 `backend/app/retrieval/query_parser.py` + `query_parser_provider.py`，挂在 `retrieval/strategy.py:search_retrieval` 入口；hybrid 在 RRF 融合后插入 fuzzy boost 阶段；FTS / vector retrieval 接受可选 hard filter SQL clauses；与 TASK-075 rerank 同层但互不联动。

**Tech Stack:** Python 3.11、pydantic、sqlite3、httpx（OpenAI-compatible LLM HTTP）、cachetools（LRU+TTL）、unittest。

- task_id: `TASK-076`
- spec: [docs/superpowers/specs/2026-05-03-task-076-query-parser-design.md](../specs/2026-05-03-task-076-query-parser-design.md)
- worktree: `.worktrees/task-076-query-parser/`
- branch: `feature/task-076-query-parser`（base: `main` @ commit `d9f5c19`）

---

## 执行前置

1. **复用 TASK-075 Phase 0 的 vector 索引重建结果**：截至 2026-05-02 默认 DB `data/knowledge_steward.sqlite3` 有 v1 `1057` / v2 `627` 行 ollama bge-m3 1024 dim embeddings。后续会话开工前若被人为清掉或重建过 chunks 但没写 embeddings：

   ```bash
   ollama serve            # 后台起 daemon
   ollama pull bge-m3:latest
   cd backend
   set -a && . ./.env && set +a   # 关键：当前 backend/app/config.py 不自动加载 dotenv
   ../.conda/knowledge-steward/bin/python -m app.indexing.ingest --build-v2-index
   ```

2. base commit 在 `main @ d9f5c19`，`cd backend && ../.conda/knowledge-steward/bin/python -m unittest discover -s tests` 通过 `447 tests`（与 SES-20260502-02 验收期一致；TASK-076 实现期间不应回归）。

3. parser LLM provider 默认 fallback 到 ask LLM 配置；本机 deepseek-v4-flash 须可用（与 TASK-073 同环境）。如不可用，TDD-01 ~ TDD-17 仍可推进，TDD-18 真机 A/B 标 blocked。

4. 不并行做 TASK-075；TASK-075 推迟到本任务完成后启动 implementation。

---

## Task 列表（共 18 步）

### TDD-01：契约扩展（contracts/workflow.py + StructuredQuery 数据模型）

- 测试位置：`backend/tests/test_query_parser.py`（新文件）
- 行为：
  - `RetrievedChunkCandidate` 默认 `pre_boost_score=None / boost_factor=None / matched_signals=[]`，旧字段全部不变；JSON 反序列化既有 artifact 不报错。
  - `RetrievalSearchResponse` 默认 `structured_query=None / routing_decisions=None / query_parser_status="disabled" / query_parser_latency_ms=None`。
  - `ContextAssemblyMetadata` 默认 `query_parser_status="disabled" / multi_query_kind="none"`。
  - `RetrievalSearchRequest.metadata` 接受 `use_query_parser: bool` 与 `query_parser_model: str` 可选 keys（pydantic dict 不变，不强校验）。
  - 在新文件 `backend/app/retrieval/query_parser.py` 定义 pydantic 模型：`DateFilter`、`TagFilter`、`HardFilters`、`FuzzySignals`、`ExpansionQuery`、`StructuredQuery`、`FuzzyBoostDescriptor`、`ExecutionPlan`、自定义异常 `QueryParserError`。
  - 在 `backend/app/contracts/workflow.py` 定义 `RoutingDecisions`（与 `RetrievalSearchResponse` 同文件，因为它是响应契约的一部分）。
- 实现：
  - 修改 `backend/app/contracts/workflow.py`：在 `RetrievedChunkCandidate / RetrievalSearchResponse / ContextAssemblyMetadata` 类内追加上述字段；新增 `RoutingDecisions`；`StructuredQuery` 通过 forward reference 引入（`from typing import TYPE_CHECKING` + `if TYPE_CHECKING: from app.retrieval.query_parser import StructuredQuery`）；运行时用 `Any` 兜底，序列化由 pydantic 自动处理。
  - 创建 `backend/app/retrieval/query_parser.py` 顶部仅含数据模型 + `QueryParserError`，类与函数留到后续 task 扩。
- 验收：targeted test 通过；`tests.test_retrieval_strategy_adapter / tests.test_retrieval_fts / tests.test_retrieval_vector / tests.test_context_assembly` 不回归（默认值应保证既有路径不变）。
- 步骤：
  - [ ] 写 `test_query_parser.py::test_data_models_default_values` 与 `::test_retrieval_search_response_backward_compat`（断言旧 JSON 反序列化无错）
  - [ ] 跑 unittest，确认 fail（模型未导出）
  - [ ] 在 `query_parser.py` 写所有 pydantic 模型 + `QueryParserError`
  - [ ] 修改 `workflow.py` 加新字段（注意 import 顺序避免循环）
  - [ ] 跑 unittest，确认 pass
  - [ ] 跑既有 4 个相关 test 套件（`test_retrieval_strategy_adapter / test_retrieval_fts / test_retrieval_vector / test_context_assembly`），确认全 pass
  - [ ] commit：`feat(query-parser): add structured query contracts and parser data models`

### TDD-02：`QueryParserConfig` + Settings 接入 + fail-closed 校验

- 测试位置：`backend/tests/test_query_parser.py`、`backend/tests/test_config.py`（如不存在则新建）
- 行为：
  - `QueryParserConfig` dataclass（frozen, slots）字段与 spec §4.5 一致：`enabled / base_url / api_key / model / temperature / timeout_seconds / prompt_version / hard_filter_threshold / multi_query_threshold / paraphrase_n / sub_question_max_n / boost_weight_note_type / boost_weight_tags / boost_weight_date / per_query_top_k / cache_capacity / cache_ttl_seconds`。
  - 全部从环境变量解析（`KS_QUERY_PARSER_*`），默认值与 spec §4.5 一致。
  - **fallback 链**：`base_url / api_key / model` 在 `KS_QUERY_PARSER_*` 为空时回退到 `KS_LLM_*`（ask LLM 同名 env）。temperature 与 timeout 不 fallback。
  - **fail-closed 校验**：`Settings` 加载时如果 `enabled=true` 但 `base_url / api_key / model` 任一最终为空 → raise `RuntimeError("query parser enabled but config incomplete; check KS_QUERY_PARSER_* or KS_LLM_* envs")`。`enabled=false` 时不校验，配置可不全。
- 实现：
  - 在 `backend/app/config.py` 增加 `QueryParserConfig` dataclass + 把它作为 `Settings.query_parser` 字段。
  - `Settings.from_env()` 内部调 `_build_query_parser_config()` 实现 fallback + fail-closed。
- 验收：新测试 + 既有 settings 测试通过。
- 步骤：
  - [ ] 写测试：默认值正确、env 解析正确、fallback 链工作（base_url 走 KS_LLM_BASE_URL）、`enabled=true && base_url 空` 抛 RuntimeError、`enabled=false && base_url 空` 不抛
  - [ ] 跑 fail
  - [ ] 实现 `QueryParserConfig` + `_build_query_parser_config()` + Settings 集成
  - [ ] 跑 pass
  - [ ] commit：`feat(query-parser): add config dataclass with ask-llm fallback and fail-closed validation`

### TDD-03：`QueryParserProvider` 接口 + Mock provider

- 测试位置：`backend/tests/test_query_parser_provider.py`（新文件）
- 行为：
  - 抽象基类 `QueryParserProvider` 定义 `probe() -> bool`、`parse(prompt: str, query: str, *, timeout: float) -> dict`（返回 raw JSON dict，schema 由调用方校验）。
  - `MockQueryParserProvider` 注入预设 `dict` 或 `Exception`，便于上层测试。
  - 若 provider raise → 上层捕获并 raise `QueryParserError(reason)`。
- 实现：
  - 创建 `backend/app/retrieval/query_parser_provider.py`：包含 `QueryParserProvider` 抽象基类与 `MockQueryParserProvider` 实现。`HuggingFaceQueryParserProvider`（OpenAI-compatible HTTP 实现）留给 TDD-04。
- 验收：新测试通过。
- 步骤：
  - [ ] 写测试：mock 返回固定 dict、mock raise 异常、`probe()` 返回 True
  - [ ] 跑 fail
  - [ ] 实现 abstract 接口 + MockQueryParserProvider
  - [ ] 跑 pass
  - [ ] commit：`feat(query-parser): add provider interface and mock implementation`

### TDD-04：`OpenAICompatibleQueryParserProvider`（HTTP 实现，monkeypatch 测试）

- 测试位置：`backend/tests/test_query_parser_provider.py`（扩展）
- 行为：
  - 用 `httpx.Client` POST 到 `{base_url}/v1/chat/completions`，body 走 OpenAI-compatible chat schema（`messages=[{"role":"system","content":prompt}, {"role":"user","content":query}]`、`temperature`、`response_format={"type":"json_object"}`）。
  - 5xx / 4xx → raise `QueryParserError(f"provider http {status}")`。
  - 网络超时（`httpx.TimeoutException`）→ raise `QueryParserError("timeout")`。
  - 返回 `choices[0].message.content` 字符串，`json.loads` 成 dict；解析失败 raise `QueryParserError("json decode failed")`。
  - `probe()` 实现：发一个最小 query "ping"，1s timeout，成功 return True，失败 return False（不 raise）。
- 实现：
  - 在 `query_parser_provider.py` 加 `OpenAICompatibleQueryParserProvider` 类，构造接受 `base_url / api_key / model / temperature / timeout`。
  - 测试用 `unittest.mock.patch.object(httpx.Client, "post", ...)` 注入响应。
- 验收：分支测试全过；不允许测试中真实打外部 HTTP。
- 步骤：
  - [ ] 写测试：成功路径、5xx fail、4xx fail、timeout fail、JSON 解析失败 fail、probe success/failure
  - [ ] 跑 fail
  - [ ] 实现 HTTP client（构造、_post、parse、probe）
  - [ ] 跑 pass
  - [ ] commit：`feat(query-parser): add openai-compatible http provider with timeout and json parse handling`

### TDD-05：In-memory LRU + TTL cache 包装器

- 测试位置：`backend/tests/test_query_parser.py`（扩展）
- 行为：
  - 新增 `_QueryParserCache` 类，基于 `cachetools.TTLCache`（`maxsize=cache_capacity`, `ttl=cache_ttl_seconds`）。
  - cache key：`hash((parser_model, prompt_version, query))` 或直接 tuple 作 key。
  - 命中时不调 provider，直接返回 cached `StructuredQuery`。
  - 不同 model 或不同 prompt_version 不串 key。
  - 容量满或 TTL 过期 → cache miss。
- 实现：
  - 在 `query_parser.py` 加 `_QueryParserCache` 类，dependency 加 `cachetools` 到 `pyproject.toml` / `requirements.txt`。
- 验收：cache 命中、miss、TTL 过期、容量淘汰、cross-key 不串 全部 pass。
- 步骤：
  - [ ] 检查 `cachetools` 是否已在依赖中：`grep cachetools pyproject.toml requirements*.txt`；若无，加入
  - [ ] 写测试：命中、miss、TTL（用 `time.monotonic` mock 或直接构造小 TTL+sleep）、capacity eviction、不同 model 不串 key
  - [ ] 跑 fail
  - [ ] 实现 `_QueryParserCache`
  - [ ] 跑 pass
  - [ ] commit：`feat(query-parser): add in-memory lru cache with ttl for parsed structured queries`

### TDD-06：`QueryParser.parse` 主流程（prompt 加载 + provider 调用 + JSON 校验）

- 测试位置：`backend/tests/test_query_parser.py`（扩展）
- 行为：
  - `QueryParser.from_settings(settings) -> QueryParser`：构造时载入 prompt 模板（按 `settings.query_parser.prompt_version` 找文件）；prompt 文件不存在 → raise `QueryParserError`。
  - `QueryParser(provider, prompt, prompt_version, model, cache=None).parse(query: str) -> StructuredQuery`：
    1. 空 query 或 whitespace-only → raise `QueryParserError("empty query")`
    2. cache 命中 → 直接返回
    3. 调 provider.parse；任何异常包成 `QueryParserError`
    4. pydantic 严格 parse 成 `StructuredQuery`；`semantic_query` 空 → raise；`overall_confidence` 不在 `[0, 1]` → raise
    5. cache miss 时写入 cache
  - prompt 加载机制：从 `backend/app/retrieval/query_parser_prompts/{prompt_version}.md` 读取整个文件作 system prompt。
- 实现：
  - 在 `query_parser.py` 加 `QueryParser` 类与 `from_settings` 工厂。
  - 创建 `backend/app/retrieval/query_parser_prompts/` 目录与 `2026-05-03-v1.md` 占位（真实 few-shot 在 TDD-16 落实，这里先放骨架 prompt 让测试可加载）。
- 验收：parse 主流程分支全过；mock provider 注入下确定性输出。
- 步骤：
  - [ ] 写最小占位 prompt 文件 `query_parser_prompts/2026-05-03-v1.md` 含一行说明 + JSON schema 描述（few-shot 在 TDD-16 补全）
  - [ ] 写测试：from_settings 加载、空 query raise、JSON 解析、schema 校验失败 raise、cache 命中跳过 provider、`semantic_query` 空 raise、`overall_confidence` 越界 raise
  - [ ] 跑 fail
  - [ ] 实现 `QueryParser.from_settings / __init__ / parse`
  - [ ] 跑 pass
  - [ ] commit：`feat(query-parser): add query parser orchestration with cache and schema validation`

### TDD-07：`QueryRouter.route` 路由层

- 测试位置：`backend/tests/test_query_parser.py`（扩展）
- 行为：
  - 输入：`structured: StructuredQuery`、`config: QueryParserConfig`、`request_limit: int`
  - 输出：`ExecutionPlan`
  - 路由规则：
    1. 高 overall（`overall_confidence >= multi_query_threshold`）：保留所有字段；按 per-field threshold（`hard_filter_threshold`）路由 hard / fuzzy。
    2. 低 overall：**强制丢弃所有 hard filters**（`hard_filter_clauses` 全部为 `None`）；保留 fuzzy_signals。
    3. multi-query 触发条件叠加：
       - `overall_confidence < multi_query_threshold` → 取前 `paraphrase_n` 个 `kind="paraphrase"` 的 expansion
       - `query_type == "multi_intent"` → 取前 `min(N, sub_question_max_n)` 个 `kind="sub_question"` 的 expansion
       - 组合得到 `multi_query_kind ∈ {"none", "paraphrase", "sub_question", "both"}`
    4. `primary_query = structured.semantic_query`（不空时）或 fallback 到原 query
    5. `sub_queries = paraphrase_texts + sub_question_texts`（顺序：paraphrases 在前）
  - **决定性**：同 `(structured, config, limit)` 输入两次调用得到相同 `ExecutionPlan`（不允许内部随机）。
- 实现：
  - 在 `query_parser.py` 加 `QueryRouter.route` 静态方法（或 module-level 函数）。
- 验收：路由规则全分支测试通过；同输入两次调用结果完全相等。
- 步骤：
  - [ ] 写测试覆盖矩阵：
    - 高 overall + 全字段过阈值 → all hard filter
    - 高 overall + 全字段不过阈值 → all fuzzy
    - 高 overall + 混合
    - 低 overall + multi_intent → both
    - 低 overall + single → paraphrase
    - 高 overall + multi_intent → sub_question (no paraphrase)
    - 低 overall + single 但 expansion_queries 为空 → multi_query_kind="paraphrase" 但 sub_queries 空（fallback 到 primary only）
    - 决定性：同输入两次调用 `==`
  - [ ] 跑 fail
  - [ ] 实现 router
  - [ ] 跑 pass
  - [ ] commit：`feat(query-parser): add query router with confidence-based threshold routing`

### TDD-08：SQL hard filter compiler（`_compile_hard_filter_clauses`）

- 测试位置：`backend/tests/test_query_parser.py`（扩展）
- 行为：
  - 输入：`HardFilters` instance
  - 输出：`(sql_fragment: str, params: list)` —— 可以拼到既有 SQL 的 `WHERE` 子句之后（带前缀 `AND` 空格）
  - 维度：
    - `date.from_ / date.to`：`AND COALESCE(note.daily_note_date, note.updated_at) >= ? AND COALESCE(...) <= ?`
    - `note_type=[a, b]`：`AND note.note_type IN (?, ?)`
    - `tags(values=[t1, t2], match_mode="all")`：`AND EXISTS (... WHERE value=?) AND EXISTS (... WHERE value=?)`
    - `tags(values=[t1, t2], match_mode="any")`：`AND EXISTS (... WHERE value IN (?, ?))`
  - 全 None / 空 → 返回 `("", [])`，调用方原 SQL 不变。
  - SQL injection 防御：所有值都通过 params binding，绝不字符串拼接。
- 实现：
  - 在 `query_parser.py` 加 `_compile_hard_filter_clauses(filters: HardFilters | None) -> tuple[str, list]` 函数。
- 验收：所有维度组合输出 SQL 与 params 与预期完全一致；空过滤返回空字符串；纯字符串比较测试。
- 步骤：
  - [ ] 写测试：每个维度独立、组合、AND/OR tags、空过滤
  - [ ] 跑 fail
  - [ ] 实现 compiler
  - [ ] 跑 pass
  - [ ] commit：`feat(query-parser): add sql hard filter compiler with safe parameter binding`

### TDD-09：把 hard filter 接入 `sqlite_fts.py` 与 `sqlite_vector.py`

- 测试位置：`backend/tests/test_retrieval_fts.py`、`backend/tests/test_retrieval_vector.py`（扩展）
- 行为：
  - v1 与 v2 的 FTS / vector retrieval 内部 SQL 增加 optional `hard_filters: HardFilters | None`，调用 `_compile_hard_filter_clauses`，把片段拼到 `WHERE` 之后。
  - 零过滤时 SQL 与既有完全一致（用 `EXPLAIN QUERY PLAN` 或字符串 diff 验证）。
  - 过滤生效时返回正确子集。
- 实现：
  - 修改 `backend/app/retrieval/sqlite_fts.py`：在所有 v1/v2 FTS query 位置接受 `hard_filters` 参数（默认 None）。
  - 修改 `backend/app/retrieval/sqlite_vector.py`：同上。
  - 注意 SQL JOIN：必须 JOIN `note` 表才能引用 `note_type / tags_json / daily_note_date / updated_at`；若既有 v1 FTS 没 JOIN note 则补 JOIN（v1 FTS 现在已 JOIN note 取 note_path，复用即可）。
- 验收：
  - 零过滤时既有 FTS / vector 测试不回归
  - 新增过滤测试：日期范围命中、note_type 过滤、tag AND 过滤、tag OR 过滤
- 步骤：
  - [ ] 检查既有 v1/v2 FTS / vector SQL 是否 JOIN note 表（grep "FROM chunk JOIN note\|FROM note JOIN"）
  - [ ] 写测试：零过滤 = 既有；带过滤命中预期子集
  - [ ] 跑 fail
  - [ ] 修改 sqlite_fts.py 接受 hard_filters
  - [ ] 跑 pass
  - [ ] 修改 sqlite_vector.py 同上
  - [ ] 跑 pass
  - [ ] commit：`feat(query-parser): wire hard filter sql clauses into v1/v2 fts and vector retrieval`

### TDD-10：candidate metadata 透传（boost 需要的字段）

- 测试位置：`backend/tests/test_retrieval_strategy_adapter.py`（扩展）
- 行为：
  - v1 / v2 retrieval 候选构造时新增 SELECT 字段：`note.note_type`、`note.tags_json`、`note.daily_note_date`、`note.updated_at`；写入 `RetrievedChunkCandidate`（如已有字段就复用，没有则新增 optional 字段）。
  - 这些字段只在 boost 计算需要时被访问；既有 candidate 序列化、metric 计算不受影响。
- 实现：
  - 修改 `backend/app/retrieval/strategy.py` 与 `sqlite_fts.py / sqlite_vector.py` 的 candidate row → object 函数。
  - 如 `RetrievedChunkCandidate` 缺 `note_type / tags / daily_note_date / updated_at`，在 `contracts/workflow.py` 加 optional 字段（默认 None / 空 list）。
- 验收：
  - 新字段在 candidate 上正确存在
  - 既有 candidate 测试不回归（默认值兼容）
  - boost 函数（TDD-11）能从 candidate 取到这些字段
- 步骤：
  - [ ] 检查现有 `RetrievedChunkCandidate` 已有哪些 metadata 字段
  - [ ] 写测试：v1 / v2 candidate 携带四个字段；既有测试不回归
  - [ ] 跑 fail
  - [ ] 在 contracts 加 optional 字段；修改 SQL 与 candidate builder
  - [ ] 跑 pass
  - [ ] commit：`feat(query-parser): expose note metadata fields on retrieved candidates for fuzzy boost`

### TDD-11：fuzzy boost 应用层

- 测试位置：`backend/tests/test_query_parser.py`（扩展）
- 行为：
  - `apply_fuzzy_boost(candidates: list[RetrievedChunkCandidate], descriptors: list[FuzzyBoostDescriptor]) -> list[RetrievedChunkCandidate]`
  - 公式：`final_score = rrf_score * Π_d (1 + weight_d * confidence_d * match_strength_d)`
  - match_strength：
    - `note_type`: 1.0 if `candidate.note_type ∈ descriptor.value (list)` else 0.0
    - `tags`: `len(candidate.tags ∩ descriptor.value.values) / len(descriptor.value.values)`
    - `date`: 1.0 if `COALESCE(candidate.daily_note_date, candidate.updated_at)` 在 `[descriptor.value.from_, descriptor.value.to]` 闭区间 else 0.0；空区间任一端时只判另一端
  - 候选缺字段（None / 空）→ match_strength=0，boost=1
  - 写入 candidate：`pre_boost_score = score`，`boost_factor = 总倍数`，`matched_signals` 累加命中维度
  - 空 descriptors → 不修改 candidate（直接返回）
  - 输出按新 `score` 降序排序
- 实现：
  - 在 `query_parser.py` 加 `apply_fuzzy_boost` 函数。
- 验收：
  - 全维度命中：boost 等于 `1 + w*c*m` 三项乘积
  - 部分命中：只有匹配维度参与 boost
  - 零命中：boost=1，所有 `matched_signals=[]`
  - 缺字段防御：candidate 缺 tags / note_type 不抛
  - 排序正确
- 步骤：
  - [ ] 写测试：4-5 个分支
  - [ ] 跑 fail
  - [ ] 实现 boost 函数
  - [ ] 跑 pass
  - [ ] commit：`feat(query-parser): add fuzzy boost application with multiplicative score adjustment`

### TDD-12：Multi-query 融合（paraphrase RRF / sub_question quota / both）

- 测试位置：`backend/tests/test_query_parser.py`（扩展）
- 行为：
  - `fuse_multi_query(per_query_candidates: list[list[RetrievedChunkCandidate]], plan: ExecutionPlan) -> list[RetrievedChunkCandidate]`
  - `multi_query_kind == "none"`：返回 `per_query_candidates[0]`
  - `multi_query_kind == "paraphrase"`：跨路 RRF 融合（用 `rank` 字段，`k=60`）
  - `multi_query_kind == "sub_question"`：
    1. `per_query_candidates[0]` 是 primary，`per_query_candidates[1:]` 是 sub_questions
    2. 每个 sub_question 保底取 `floor(plan.requested_limit / plan.sub_question_count)` 条按 rank 选出
    3. 把 quota 选出的候选去重（按 chunk_id）合到 final list
    4. 剩余 `plan.requested_limit - len(quota_selected)` 个 slot 用 primary + sub_question 全集做全局 RRF 填空
  - `multi_query_kind == "both"`：先把 paraphrase 候选与 primary 跨路 RRF → enhanced_primary；再 enhanced_primary + sub_question 走 sub_question quota 流程
- 实现：
  - 在 `query_parser.py` 加 `fuse_multi_query` + 内部 helper `_rrf_merge` / `_quota_rrf_merge`
  - dedup：按 `(note_path, chunk_id, section_id)` 三元组。
- 验收：
  - 单路（none）原序返回
  - paraphrase RRF：高位次候选获更高融合分
  - sub_question quota：每个 sub_question 至少 quota 条候选
  - both：两阶段无重复
  - dedup：跨路同 chunk 不重复出现
- 步骤：
  - [ ] 写测试 4 种 kind + dedup
  - [ ] 跑 fail
  - [ ] 实现 RRF helper、quota 算法、both 两阶段
  - [ ] 跑 pass
  - [ ] commit：`feat(query-parser): add multi-query fusion with paraphrase rrf and sub-question quota`

### TDD-13：`strategy.py:search_retrieval` 集成（fail-soft + parser 路径）

- 测试位置：`backend/tests/test_retrieval_strategy_adapter.py`（扩展）
- 行为：
  - `_resolve_parser_enabled(request, settings)`：优先 `request.metadata["use_query_parser"]`；否则 `settings.query_parser.enabled`；默认 false。
  - `parser_enabled=False` → 既有路径，response 保持 `query_parser_status="disabled"`。
  - `parser_enabled=True`：
    1. 调 `QueryParser.from_settings(settings).parse(query)`
    2. 调 `QueryRouter.route(structured, settings.query_parser, request.limit)`
    3. 对 `[primary_query] + sub_queries` 每条独立调既有 hybrid retrieval（带 `plan.hard_filter_clauses`，limit=`per_query_top_k=50`）
    4. `fuse_multi_query` 融合多路结果
    5. `apply_fuzzy_boost` 用 `plan.fuzzy_descriptors`
    6. （未来）TASK-075 rerank 在 boost 之后接 - 当前未实现，留 TODO 注释
    7. `[:request.limit]` 截取
    8. 填充 response：`structured_query / routing_decisions / query_parser_status="ok" / query_parser_latency_ms`
  - 任何 `QueryParserError` → fail-soft 回退到既有路径，response 填 `query_parser_status="failed"`，trace 记 reason。
  - `metadata.use_query_parser=False` 强制关闭，即使全局启用也不调 parser。
  - `metadata.use_query_parser=True` + 全局禁用：调 parser；config 不全时 fail-soft（不抛 5xx）。
- 实现：
  - 修改 `backend/app/retrieval/strategy.py:search_retrieval`：增加分支与 `_search_with_plan` helper。
  - 共享 hybrid retrieval 入口：从 `strategy.py` 内现有 v1/v2 hybrid 调用提取小函数，每条 sub_query 复用。
- 验收：
  - parser_enabled=False 既有测试无回归
  - parser_enabled=True 路径正确执行 parse + route + multi-search + fuse + boost
  - mock parser raise → fail-soft 路径，响应字段填 `failed`
  - request override 双向都生效
- 步骤：
  - [ ] 写测试 4-5 分支（off-default、on-mock、fail-soft、metadata override 双向）
  - [ ] 跑 fail
  - [ ] 实现 `_resolve_parser_enabled` + `_search_with_plan` + `_search_without_parser`（重构既有 search_retrieval 主体）
  - [ ] 跑 pass，确认既有 strategy adapter 全部测试不回归
  - [ ] commit：`feat(query-parser): wire parser into strategy adapter with fail-soft fallback`

### TDD-14：Retrieval benchmark CLI + preflight + artifact

- 测试位置：`backend/tests/test_ask_retrieval_cli.py`、`backend/tests/test_ask_retrieval_preflight.py`、`backend/tests/test_ask_retrieval_benchmark.py`（扩展）
- 行为：
  - `eval/benchmark/run_retrieval_benchmark.py` 新增 flag：
    - `--with-query-parser`：单跑 parser-on
    - `--compare-query-parser`：同集 parser-off vs parser-on A/B
  - 互斥规则：`--compare-query-parser` 与 `--compare-strategies` / `--compare-rerank` 同时给 → argparse 报错
  - `--with-query-parser` 与 `--compare-query-parser` 同时给 → argparse 报错
  - `--with-query-parser` 或 `--compare-query-parser` 启用时调 `preflight_query_parser`：
    1. 检查 `KS_QUERY_PARSER_BASE_URL/API_KEY/MODEL`（fallback 链）解析得到
    2. 用 `"测试查询"` 实跑 parse（5s timeout）
    3. 校验 `StructuredQuery.semantic_query` 非空、schema 完整
    4. 任一步失败 → raise `QueryParserPreflightError`，benchmark 不开始
  - artifact 顶层增加：
    - `comparison_kind="query_parser_ab"`（A/B 模式）
    - `child_results.{parser_off, parser_on}`（按 spec §7.2）
    - `aggregate_deltas` 对 `Recall@10 / NDCG@10 / LocatorExact@10`
  - 每条 case record 增加：`query_parser_status / query_parser_latency_ms / structured_query / routing_decisions`（仅 parser_on）。
- 实现：
  - `eval/benchmark/run_retrieval_benchmark.py`：argparse 加 flag + 互斥校验 + CLI dispatch
  - `backend/app/benchmark/ask_retrieval_benchmark.py`：runner 接受 `with_query_parser` 参数，每条 case 调 retrieval 时传 `metadata={"use_query_parser": True}`
  - `backend/app/benchmark/ask_retrieval_preflight.py`：新增 `preflight_query_parser`
- 验收：CLI 测试 + preflight 测试 + benchmark unit 测试通过。
- 步骤：
  - [ ] 写测试：CLI flag 解析、互斥 fail、preflight 失败 fail-closed、artifact 字段
  - [ ] 跑 fail
  - [ ] 实现 CLI flag 与互斥校验
  - [ ] 实现 preflight_query_parser
  - [ ] 实现 benchmark runner with_query_parser 路径与 artifact builder
  - [ ] 跑 pass
  - [ ] commit：`feat(query-parser): add retrieval benchmark cli, preflight, and artifact for query parser ab`

### TDD-15：Answer benchmark CLI + preflight + artifact

- 测试位置：`backend/tests/test_ask_answer_benchmark_cli.py`、`backend/tests/test_ask_answer_benchmark.py`、`backend/tests/test_ask_answer_benchmark_judge.py`（扩展）
- 行为：
  - `eval/benchmark/run_answer_benchmark.py` 同样新增 `--with-query-parser` / `--compare-query-parser`
  - 互斥规则相同
  - preflight 复用 `preflight_query_parser`
  - artifact 在每条 case record 加 `query_parser_enabled / query_parser_status / query_parser_latency_ms / structured_query / routing_decisions`
  - aggregate 增加 `judge_correctness_by_multi_query_kind` 分布（按 `routing_decisions.multi_query_kind` 分桶）
- 实现：
  - `eval/benchmark/run_answer_benchmark.py`：CLI flag
  - `backend/app/benchmark/ask_answer_benchmark.py`：runner 接受 with_query_parser；ask service 调用时透传 metadata
  - `backend/app/benchmark/ask_answer_benchmark_variants.py`：variant 不变（hybrid / hybrid_assembly / vector_only），但走 parser 时仍用 strategy adapter 入口透传
  - `backend/app/benchmark/ask_answer_benchmark_preflight.py`：复用 `preflight_query_parser`
- 验收：CLI、preflight、artifact 测试通过；既有 answer benchmark 测试不回归（默认 with_query_parser=False）。
- 步骤：
  - [ ] 写测试 5-6 个
  - [ ] 跑 fail
  - [ ] 实现 CLI 与 runner 与 artifact 字段
  - [ ] 跑 pass
  - [ ] commit：`feat(query-parser): add answer benchmark cli, preflight, and artifact for query parser ab`

### TDD-16：Prompt 模板 + few-shot snapshot

- 测试位置：`backend/tests/test_query_parser.py`（扩展）
- 行为：
  - `backend/app/retrieval/query_parser_prompts/2026-05-03-v1.md` 写完整 prompt：
    1. System 描述：你是结构化查询解析器；只输出 JSON；禁止任何额外文本
    2. JSON schema 定义（spec §4.6）
    3. 5 个 few-shot 例子（按 spec §4.6 列出）
    4. 严格 enum 约束：`note_type` 只能是 `daily_note / summary_note / generic_note`
    5. `query_type` 只能是 `single / multi_intent`
    6. `expansion_queries.kind` 只能是 `paraphrase / sub_question`
    7. confidence 必须 `0.0-1.0` float
  - snapshot 测试：固定 prompt 文本字节序列；改 prompt 必须 bump `prompt_version` 并新增模板文件
  - 加载测试：`QueryParser.from_settings` 能找到此版本文件
- 实现：
  - 写完整 prompt 文件
  - 测试用 `hashlib.sha256(prompt_bytes).hexdigest()` 做 snapshot
- 验收：prompt 文件加载成功；snapshot 锁定。
- 步骤：
  - [ ] 写完整 prompt（system + schema + 5 few-shot + enum 约束）
  - [ ] 写 snapshot 测试（hash 锁定）
  - [ ] 跑 pass
  - [ ] commit：`feat(query-parser): add prompt template v1 with five few-shot examples and snapshot lock`

### TDD-17：Backend 全量回归

- 测试位置：所有 backend tests
- 行为：
  - 在 worktree 内 `cd backend && ../.conda/knowledge-steward/bin/python -m unittest discover -s tests`
  - 全部通过：既有 `447 tests` + 新增的 ~50-60 测试用例
- 实现：无（仅运行）。
- 验收：0 failure / 0 error。
- 步骤：
  - [ ] 跑全量
  - [ ] 若任何回归：定位、修复、再跑直到全过
  - [ ] commit（如修了任何回归）：`fix: resolve regression introduced by query parser integration`

### TDD-18：真机 A/B benchmark（best-effort）

- 测试位置：无测试，仅产出 artifact
- 行为：
  - 进 worktree 并 source env
  - 跑 retrieval A/B（38-case，v2_section_chunk）：
    ```bash
    set -a && . backend/.env && set +a
    python -m eval.benchmark.run_retrieval_benchmark \
      --chunking-strategy v2_section_chunk \
      --compare-query-parser
    ```
    artifact: `eval/results/task-076-query-parser-ab-YYYYMMDD-{model}.json`
  - 跑 answer A/B（50-case，hybrid variant）：
    ```bash
    python -m eval.benchmark.run_answer_benchmark \
      --chunking-strategy v2_section_chunk \
      --variant hybrid \
      --compare-query-parser
    ```
    artifact: `eval/results/task-076-query-parser-answer-ab-YYYYMMDD-{model}-judge.json`
  - 报告：
    - retrieval `Recall@10 / NDCG@10 / LocatorExact@10` parser-off vs parser-on delta
    - answer `judge_answer_correctness` parser-off vs parser-on delta
    - `multi_query_trigger_rate` 与 `judge_correctness_by_multi_query_kind` 分布
    - parser_failed_count
  - 解释门槛：
    - delta < 1% → negative result，不能宣称提质
    - delta ≥ 3% → 明显提质
- 实现：无代码，仅运行 + 落 artifact 路径登记。
- 验收：两份 artifact 落盘；如本机 LLM provider 不可用，artifact 标 blocked，acceptance 仅要求代码与单元测试通过。
- 步骤：
  - [ ] source env、确认 ollama daemon 与 deepseek provider 可用
  - [ ] 跑 retrieval A/B，等结果
  - [ ] 跑 answer A/B，等结果
  - [ ] 写一段 SES handoff 总结贴到 SESSION_LOG（TDD-handoff 的一部分）

---

## 收尾步骤（在 TDD-18 完成或 blocked 后）

1. `git status` 确认 worktree 干净（artifact 不入 git）
2. `git log --oneline` 检查 commit 链，每个 TDD task 一个 commit
3. 把 worktree 分支 push 到 main 或 merge（按治理流程）
4. 在 main 分支上写 `SES-20260503-XX` 收口 entry 到 SESSION_LOG（必须包含 12 个交接字段）
5. 更新 `docs/CURRENT_STATE.md`：把 `TASK-076` 移到「最近完成」，把默认下一任务切回 `TASK-075`
6. 更新 `docs/TASK_QUEUE.md`：把 `TASK-076.status` 改为 `completed`，回填 acceptance 实跑结果
7. **不**自动启动 TASK-075 implementation；用户显式确认后再开新会话

---

## Risk Register

| ID | 风险 | 触发条件 | 缓解 |
|---|---|---|---|
| R1 | parser schema drift | LLM 偶尔输出非合法 JSON | pydantic strict + prompt 强约束 + cache key 含 prompt_version + raw response artifact 字段 |
| R2 | multi_intent 误判率高 | parser 把单意图标 multi_intent | `SUB_QUESTION_MAX_N=4` 上限 + artifact 落 `multi_query_trigger_rate` + post-A/B 评估误判率 |
| R3 | boost 量级不当 | 无关 candidate 被 fuzzy boost 拉到顶 | 默认权重保守（最大 ~2.18x）+ `pre_boost_score / boost_factor` artifact 可观察 |
| R4 | parser model 与 ask model 风格漂移 | 独立配置时不同 model | 默认 fallback 同 ask；spec §9 R4 已声明风险自担 |
| R5 | cache stale | prompt 改了忘 bump version | cache key 含 `prompt_version`；prompt 改动 review |
| R6 | dotenv 静默失败 | shell 没 source `.env` | Settings 加载 fail-closed + preflight 显式探测 |
| R7 | 与 TASK-075 顺序假设 | rerank 接在 boost 之后 | TDD-13 留 TODO 注释，spec §4.3 已声明 boost 在 rerank 之前 |
| R8 | 真机 LLM provider 不可用 | deepseek-v4-flash 抖动 | TDD-18 fail-soft；acceptance 仅要求代码与单元测试通过 |

---

## File Structure 概览

| 文件 | 类型 | 责任 |
|---|---|---|
| `backend/app/retrieval/query_parser.py` | new | data models, QueryParser, QueryRouter, fuzzy boost, multi-query fusion, cache |
| `backend/app/retrieval/query_parser_provider.py` | new | abstract provider + Mock + OpenAI-compatible HTTP impl |
| `backend/app/retrieval/query_parser_prompts/2026-05-03-v1.md` | new | prompt template with 5 few-shot |
| `backend/app/contracts/workflow.py` | modify | extend `RetrievedChunkCandidate / RetrievalSearchResponse / ContextAssemblyMetadata`；新增 `RoutingDecisions` |
| `backend/app/config.py` | modify | add `QueryParserConfig` + Settings + fail-closed |
| `backend/app/retrieval/strategy.py` | modify | wire parser into `search_retrieval` with fail-soft |
| `backend/app/retrieval/sqlite_fts.py` | modify | accept optional `hard_filters` |
| `backend/app/retrieval/sqlite_vector.py` | modify | accept optional `hard_filters` |
| `backend/app/retrieval/hybrid.py` | modify (minor) | candidate metadata enrichment if not done by sqlite_fts/vector |
| `backend/app/benchmark/ask_retrieval_benchmark.py` | modify | parser-aware runner + artifact builder |
| `backend/app/benchmark/ask_retrieval_preflight.py` | modify | add `preflight_query_parser` |
| `backend/app/benchmark/ask_answer_benchmark.py` | modify | parser-aware runner + artifact builder |
| `backend/app/benchmark/ask_answer_benchmark_preflight.py` | modify | reuse `preflight_query_parser` |
| `eval/benchmark/run_retrieval_benchmark.py` | modify | CLI flags + mutex |
| `eval/benchmark/run_answer_benchmark.py` | modify | CLI flags + mutex |
| `backend/tests/test_query_parser.py` | new | parser, router, boost, fuse, cache, schema tests |
| `backend/tests/test_query_parser_provider.py` | new | provider HTTP tests |
| `backend/tests/test_retrieval_strategy_adapter.py` | modify | parser-on path tests |
| `backend/tests/test_retrieval_fts.py` | modify | hard filter tests |
| `backend/tests/test_retrieval_vector.py` | modify | hard filter tests |
| `backend/tests/test_ask_retrieval_benchmark.py` | modify | A/B artifact tests |
| `backend/tests/test_ask_retrieval_cli.py` | modify | CLI flag tests |
| `backend/tests/test_ask_retrieval_preflight.py` | modify | preflight tests |
| `backend/tests/test_ask_answer_benchmark.py` | modify | A/B artifact tests |
| `backend/tests/test_ask_answer_benchmark_cli.py` | modify | CLI flag tests |
| `backend/tests/test_config.py` | modify or new | QueryParserConfig env + fallback + fail-closed tests |
