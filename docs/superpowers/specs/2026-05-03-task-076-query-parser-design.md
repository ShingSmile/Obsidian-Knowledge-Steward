# TASK-076 LLM-based Query Parser with Structured Filters, Fuzzy Boost & Multi-Query — Design

- task_id: `TASK-076`
- session_id: `SES-20260503-01`
- status: `draft (registered, awaiting implementation)`
- priority: `P1`
- depends_on: `TASK-070` (统一 retrieval adapter), `TASK-072` (retrieval benchmark A/B), `TASK-073` (answer benchmark A/B), `TASK-074` (v2 sizing / local heading)
- 主线: `2026-04-30 v2 section-aware chunking`
- 与 `TASK-075` 关系: 本任务排在 `TASK-075` 之前；`TASK-075` 推迟到本任务完成后再启动 implementation

## 1. Context

`TASK-072 / TASK-073` 跑出的 v1/v2 retrieval/answer A/B 已经把 `hybrid_rrf` evidence `Recall@10` 推到 `0.9737`、`v2_section_chunk + hybrid` judge correctness 达到 `0.8400`。但 residual miss taxonomy 显示两类常见失败仍未解决：

1. **multi-hop / 多对比 query** 的检索召回散落在多条 note 上，单路 hybrid 无法同时召回所有支撑证据
2. **隐含元数据约束的 query**（如"上周的 daily note"、"summary 类笔记里关于 X 的"）当前 retrieval 完全靠语义命中，无法利用 `note.note_type / tags_json / created_at / updated_at / daily_note_date` 这些既有字段做精确过滤

当前 retrieval 入口 [backend/app/retrieval/strategy.py:search_retrieval](../../../backend/app/retrieval/strategy.py) 只接受原始 query 字符串与 chunking_strategy / mode，下游 FTS / vector / hybrid 在 SQL 层完全不消费 note 元数据；hybrid 内部 RRF 融合也只基于位置，不引入 query 改写或子意图分解。

业界共识与项目数据共同提示：在 retrieval 之前加一层 LLM 解析，把自然语言 query 拆成「语义内容 + 高置信硬过滤 + 低置信模糊偏好 + 等价/子意图改写」四类信号，可以在不改 indexing 与 chunking 的前提下，从 query 层提升 retrieval 命中并直接降低 multi-hop case 的失败率。本任务负责把这个能力作为可选阶段接入 retrieval pipeline，并在 retrieval + answer 两层 benchmark 中以同集 case 跑加 / 不加 parser 的 A/B，给后续默认策略决策与 prompt 调优提供数据点。

## 2. Goals

- 在保留 ask runtime 默认行为（parser 关闭）的前提下，新增可选 `QueryParser` 模块：把 query 解析为 `StructuredQuery`（语义内容 + per-field confidence-graded 字段 + multi-query 改写）
- 提供路由层 `QueryRouter`：按字段 confidence 把字段路由到「硬过滤」或「模糊信号」；按整体 confidence 路由到 multi-query 触发
- 让 retrieval 层（FTS / vector / hybrid）按 `HardFilters` 在 SQL 层裁剪候选；按 `FuzzySignals` 在 RRF 融合后做候选 score boost
- 实现「等价改写」+「意图分解」双轨 multi-query：paraphrase 通过 RRF 跨路融合，sub_question 通过 per-bucket quota + RRF 融合
- 在 retrieval / answer 两层 benchmark CLI 增加 `--with-query-parser` / `--compare-query-parser`，复用 `TASK-072` 的 38-case headline 与 `TASK-073` 的 50-case full set，输出 parser-off vs parser-on A/B artifact
- 配置默认关闭，独立 LLM 配置，运行时 fail-soft，benchmark fail-closed

## 3. Non-Goals

- 不切换 `KS_QUERY_PARSER_ENABLED` 默认为 `true`；默认策略决策另开任务
- 不修改 v1 / v2 chunking、indexing、schema、parser 任何逻辑（不动 `backend/app/indexing/`）
- 不接入 ingest related retrieval、ask read-only tools (`search_notes / find_backlinks / get_note_outline / search_related_notes`)
- 不实现持久化 cache（仅 in-memory LRU）
- 不实现 prompt selector / 自适应阈值 / per-query 动态调权
- 不做 parser × strategy 或 parser × rerank 的 2x2 矩阵 compare（v1 强制单维 compare）
- 不切换默认开关；不改 `eval/benchmark/ask_benchmark_cases.json`
- 不修改 plugin contract（`structured_query` 不暴露给 plugin）
- 不引入新的 LLM provider 抽象（复用 ask 现有 OpenAI-compatible client 模式）
- 不与 `TASK-075` rerank 联合 compare（rerank 在本任务完成后才进入 implementation）

## 4. Recommended Approach

### 4.1 模块布局

```
backend/app/retrieval/
├── query_parser.py                    ← 新增（QueryParser / QueryRouter / fuzzy boost / multi-query 融合）
├── query_parser_provider.py           ← 新增（OpenAI-compatible HTTP client）
├── query_parser_prompts/              ← 新增（prompt 模板按版本归档）
│   └── 2026-05-03-v1.md
├── strategy.py                        ← 改（search_retrieval 入口前置调 parser）
├── hybrid.py                          ← 改（fuse 后插入 fuzzy boost 阶段）
├── sqlite_fts.py                      ← 改（接受可选 hard filters）
└── sqlite_vector.py                   ← 改（接受可选 hard filters）
```

### 4.2 数据契约

**新增（`query_parser.py`）：**

```python
from typing import Literal
from pydantic import BaseModel, Field

class DateFilter(BaseModel):
    from_: str | None = Field(default=None, alias="from")  # ISO8601
    to: str | None = None                                   # ISO8601, 闭区间
    field_priority: Literal["daily_then_updated"] = "daily_then_updated"

class TagFilter(BaseModel):
    values: list[str]
    match_mode: Literal["all", "any"] = "all"

class HardFilters(BaseModel):
    date: DateFilter | None = None
    note_type: list[Literal["daily_note", "summary_note", "generic_note"]] | None = None
    tags: TagFilter | None = None

class FuzzySignals(BaseModel):
    date: tuple[DateFilter, float] | None = None       # (signal, confidence)
    note_type: tuple[list[str], float] | None = None
    tags: tuple[TagFilter, float] | None = None

class ExpansionQuery(BaseModel):
    kind: Literal["paraphrase", "sub_question"]
    text: str
    focus: str | None = None
    confidence: float

class StructuredQuery(BaseModel):
    semantic_query: str
    query_type: Literal["single", "multi_intent"]
    hard_filters: HardFilters
    fuzzy_signals: FuzzySignals
    expansion_queries: list[ExpansionQuery] = Field(default_factory=list)
    overall_confidence: float
    parser_model: str
    parser_prompt_version: str

class FuzzyBoostDescriptor(BaseModel):
    dimension: Literal["date", "note_type", "tags"]
    value: object
    confidence: float
    weight: float

class ExecutionPlan(BaseModel):
    primary_query: str
    sub_queries: list[str]
    multi_query_kind: Literal["none", "paraphrase", "sub_question", "both"]
    hard_filter_clauses: HardFilters
    fuzzy_descriptors: list[FuzzyBoostDescriptor]
    sub_question_focuses: list[str]
    paraphrase_count: int
    sub_question_count: int
    requested_limit: int
```

**扩展（`backend/app/contracts/workflow.py`）：**

```python
class RetrievedChunkCandidate(BaseModel):
    # ... 现有字段不动 ...
    pre_boost_score: float | None = None
    boost_factor: float | None = None
    matched_signals: list[str] = Field(default_factory=list)

class RetrievalSearchResponse(BaseModel):
    # ... 现有字段不动 ...
    structured_query: StructuredQuery | None = None
    routing_decisions: "RoutingDecisions | None" = None
    query_parser_status: Literal["ok", "failed", "disabled"] = "disabled"
    query_parser_latency_ms: float | None = None

class RoutingDecisions(BaseModel):
    applied_hard_filter_dimensions: list[str]
    applied_fuzzy_boost_dimensions: list[str]
    multi_query_kind: Literal["none", "paraphrase", "sub_question", "both"]
    sub_query_count: int

class ContextAssemblyMetadata(BaseModel):
    # ... 现有字段不动 ...
    query_parser_status: Literal["ok", "failed", "disabled"] = "disabled"
    multi_query_kind: Literal["none", "paraphrase", "sub_question", "both"] = "none"
```

**`RetrievalSearchRequest.metadata`** 新增可选 keys：`use_query_parser: bool`、`query_parser_model: str`（不破坏现有契约）。

### 4.3 Pipeline 集成

`retrieval/strategy.py:search_retrieval` 入口分流：

```python
def search_retrieval(request, *, connection, settings):
    parser_enabled = _resolve_parser_enabled(request, settings)
    if not parser_enabled:
        return _search_without_parser(request, connection, settings)
    
    started = time.perf_counter()
    try:
        structured = QueryParser.from_settings(settings).parse(request.query)
        plan = QueryRouter.route(structured, settings.query_parser_config, request.limit)
    except QueryParserError as exc:
        return _search_without_parser(
            request, connection, settings,
            parser_status="failed", parser_failure_reason=str(exc),
        )
    
    response = _search_with_plan(request, plan, connection, settings)
    response.structured_query = structured
    response.routing_decisions = _build_routing_decisions(plan)
    response.query_parser_status = "ok"
    response.query_parser_latency_ms = (time.perf_counter() - started) * 1000
    return response
```

`_search_with_plan` 编排：

1. 构造 `queries = [primary_query] + sub_queries`，每条独立调既有 hybrid retrieval（带 `hard_filter_clauses` 转译为 SQL WHERE，`limit = settings.query_parser_config.per_query_top_k`，默认 50）
2. 多路结果按 `multi_query_kind` 融合：
   - `none`：直接用 primary 结果
   - `paraphrase`：跨路 RRF（k=60）
   - `sub_question`：每个 sub_question 保底 `floor(top_k / N)` 条，剩余名额 RRF 全局填空
   - `both`：先把 paraphrases 跨 primary RRF 合并为 enhanced_primary，再走 sub_question quota 流程
3. fuzzy boost 应用：`final_score = rrf_score * Π_d (1 + weight_d * confidence_d * match_strength_d)`
   - `note_type` match: 1.0 if candidate 所属 note 的 `note_type ∈ signal.value`（signal.value 是 list）else 0.0
   - `tags` match: candidate 所属 note 命中 signal.tags.values 的数量 / signal.tags.values 总数（match_mode 不影响 boost，仅影响 hard filter 的 SQL 形态）
   - `date` match: 1.0 if `COALESCE(daily_note_date, updated_at)` 在区间内 else 0.0
   - 描述符 `value` 的具体类型按 `dimension` 而定：date → DateFilter；note_type → list[str]；tags → TagFilter
4. （未来）TASK-075 rerank 在 boost 之后接（boost 影响 rerank top-K=50 视野；rerank 用 cross-encoder 决定最终序）
5. `[:request.limit]` 截取

### 4.4 SQL hard filter 翻译

`sqlite_fts.py` / `sqlite_vector.py` 新增辅助 `_compile_hard_filter_clauses(filters: HardFilters) -> tuple[str, list]`：

- `date` → `AND COALESCE(note.daily_note_date, note.updated_at) >= ? AND COALESCE(...) <= ?`
- `note_type` → `AND note.note_type IN (?, ?, ...)`
- `tags match_mode="all"` → 每个 tag 一个 `AND EXISTS (SELECT 1 FROM json_each(note.tags_json) WHERE value = ?)`
- `tags match_mode="any"` → 单个 `AND EXISTS (SELECT 1 FROM json_each(note.tags_json) WHERE value IN (?, ?, ...))`

零过滤时返回空字符串 + 空 params，既有 SQL 行为不变。

### 4.5 Configuration

新增 `QueryParserConfig` dataclass（`backend/app/config.py`）+ env 变量：

```
KS_QUERY_PARSER_ENABLED              (bool, default false)
KS_QUERY_PARSER_BASE_URL             (str, fallback ask LLM base_url)
KS_QUERY_PARSER_API_KEY              (str, fallback ask LLM api_key)
KS_QUERY_PARSER_MODEL                (str, fallback ask LLM model)
KS_QUERY_PARSER_TEMPERATURE          (float, default 0.0)
KS_QUERY_PARSER_TIMEOUT_SECONDS      (float, default 5.0)
KS_QUERY_PARSER_PROMPT_VERSION       (str, default "2026-05-03-v1")
KS_QUERY_PARSER_HARD_FILTER_THRESHOLD (float, default 0.7)
KS_QUERY_PARSER_MULTI_QUERY_THRESHOLD (float, default 0.5)
KS_QUERY_PARSER_PARAPHRASE_N         (int, default 3)
KS_QUERY_PARSER_SUB_QUESTION_MAX_N   (int, default 4)
KS_QUERY_PARSER_BOOST_WEIGHT_NOTE_TYPE (float, default 0.30)
KS_QUERY_PARSER_BOOST_WEIGHT_TAGS    (float, default 0.40)
KS_QUERY_PARSER_BOOST_WEIGHT_DATE    (float, default 0.20)
KS_QUERY_PARSER_PER_QUERY_TOP_K      (int, default 50)
KS_QUERY_PARSER_CACHE_CAPACITY       (int, default 256)
KS_QUERY_PARSER_CACHE_TTL_SECONDS    (int, default 3600)
```

Settings 加载校验：`enabled=true && (base_url=空 or api_key=空 or model=空)` → **fail-closed**（不允许"静默 disable"，与 SES-20260502-03 暴露的 dotenv 静默失败教训对齐）。

### 4.6 Prompt 模板

`backend/app/retrieval/query_parser_prompts/2026-05-03-v1.md`：

- **System prompt**：定义严格 JSON schema、temperature=0、禁止 markdown 包装、禁止字段以外输出
- **路由由 Python 层做**：parser 不输出 hard / fuzzy 区分，只输出 `(value, confidence)` per dimension；Router 按阈值切
- **few-shot**：5 例覆盖
  1. 高置信全字段（"上周写的关于 RAG 的 daily note"）
  2. 低置信触发 paraphrase（"最近那个事情"）
  3. multi_intent 触发 sub_question（"比较 RAG 和 fine-tuning 在成本和准确率上的差别"）
  4. 混合（"比较新的 summary 类笔记里关于 LangGraph 的内容"）
  5. 纯语义无结构（"什么是 vector embedding"）
- **输出 schema**：

```json
{
  "semantic_query": "...",
  "query_type": "single|multi_intent",
  "fields": {
    "date":      { "value": {"from": "...", "to": "..."}, "confidence": 0.0-1.0 } | null,
    "note_type": { "value": ["daily_note"], "confidence": 0.0-1.0 } | null,
    "tags":      { "value": ["..."], "match_mode": "all|any", "confidence": 0.0-1.0 } | null
  },
  "expansion_queries": [
    { "kind": "paraphrase|sub_question", "text": "...", "focus": "...", "confidence": 0.0-1.0 }
  ],
  "overall_confidence": 0.0-1.0
}
```

prompt 改动必须 bump 版本号（`2026-05-03-v1` → `2026-05-XX-v2`），版本号写到 `StructuredQuery.parser_prompt_version` 与 cache key 中。

## 5. Routing Logic

### 5.1 字段路由

```
for dim in {date, note_type, tags}:
    field = parser_output.fields[dim]
    if field is None:
        skip
    elif field.confidence >= hard_filter_threshold (default 0.7):
        → HardFilters.{dim} = field.value
    else:
        → FuzzySignals.{dim} = (field.value, field.confidence)
```

### 5.2 Multi-query 触发

```
if structured.query_type == "multi_intent":
    keep first min(N, sub_question_max_n) sub_question expansions
    multi_query_kind ⊇ "sub_question"
if structured.overall_confidence < multi_query_threshold (default 0.5):
    keep first paraphrase_n paraphrase expansions
    multi_query_kind ⊇ "paraphrase"
multi_query_kind ∈ {"none", "paraphrase", "sub_question", "both"}
```

注意：低 overall_confidence 也意味着 hard filters 不可信。Router 在低 overall 路径上**强制丢弃所有 hard filters**，只保留 fuzzy_signals + multi-query。

### 5.3 Fuzzy boost 应用

仅当未通过 hard filter 阈值但保留为 fuzzy signal 的字段才进入 boost 描述符。零描述符时跳过 boost 阶段。

## 6. Failure Handling

| 场景 | Runtime 行为 | Benchmark 行为 |
|---|---|---|
| `enabled=false` | 既有路径，零延迟 | parser-off 路径正常跑 |
| Settings 校验失败（enabled=true 但配置不全） | 启动时 fail-closed | 启动时 fail-closed |
| Provider 5xx / 网络失败 | fail-soft 回退到既有路径，trace 记 `failed` | preflight 探测，失败 fail-closed；运行中失败该 case 标 `failed` |
| Timeout（>5s） | 同上 | 同上 |
| JSON schema 解析失败 | 同上 | 同上 |
| `StructuredQuery.semantic_query` 空字符串 | 视为解析失败，fail-soft | 同上 |

cache 命中时不计 latency；cache 未命中或过期时调 provider。

## 7. Benchmark Integration

### 7.1 CLI 扩展

```bash
# Retrieval benchmark
python -m eval.benchmark.run_retrieval_benchmark \
  --chunking-strategy v2_section_chunk \
  --with-query-parser            # 单跑 parser-on
python -m eval.benchmark.run_retrieval_benchmark \
  --chunking-strategy v2_section_chunk \
  --compare-query-parser         # 同集 parser-off vs parser-on

# Answer benchmark
python -m eval.benchmark.run_answer_benchmark \
  --chunking-strategy v2_section_chunk \
  --variant hybrid \
  --compare-query-parser \
  --case-limit 5                 # smoke
```

CLI 互斥：`--compare-query-parser` 与 `--compare-strategies` / `--compare-rerank` 互斥（v1 强制单维 compare）。

### 7.2 Artifact schema 增量

retrieval artifact 新增：

```json
{
  "comparison_kind": "query_parser_ab",
  "selected_case_ids": [...],
  "child_results": {
    "parser_off": { "metrics": {...}, "query_parser_status_distribution": {"disabled": 38} },
    "parser_on":  {
      "metrics": {...},
      "query_parser_status_distribution": {"ok": 36, "failed": 2},
      "hard_filter_usage_rate": 0.42,
      "fuzzy_boost_usage_rate": 0.71,
      "multi_query_trigger_rate": {"none": 25, "paraphrase": 8, "sub_question": 4, "both": 1}
    }
  },
  "aggregate_deltas": { "Recall@10": +0.0X, "LocatorExact@10": +0.0X },
  "per_case": [{
    "case_id": "...",
    "parser_off": {...},
    "parser_on":  {
      "structured_query": {...},
      "routing_decisions": {...},
      "query_parser_latency_ms": ...,
      "hits": [...]
    }
  }]
}
```

answer artifact 在每条 case record 增量：`query_parser_enabled / query_parser_status / query_parser_latency_ms / structured_query / routing_decisions`。

aggregate 增加：`judge_correctness_by_multi_query_kind` 分布（直接观察 sub_question 是否对 multi_hop 有 lift）。

artifact 路径：`eval/results/task-076-query-parser-ab-YYYYMMDD-{model}.json`、`eval/results/task-076-query-parser-answer-ab-YYYYMMDD-{model}-judge.json`。

### 7.3 Preflight

`backend/app/benchmark/ask_retrieval_preflight.py` 与 answer 对应文件新增 `preflight_query_parser`：

1. 检查 `KS_QUERY_PARSER_BASE_URL/API_KEY/MODEL` 三件套解析得到（fallback 链通过即可）
2. 用 sample query `"测试查询"` 实跑一次 `parse`（5s timeout）
3. 校验返回 `StructuredQuery` schema 完整、`semantic_query` 非空
4. 任一步失败 → raise `QueryParserPreflightError`，整个 benchmark 不开始跑

不可用 → fail-closed；artifact 不生成。

### 7.4 Case selection

- retrieval：仍固定 `TASK-058` 的 38-case headline 子集（`bucket in {single_hop, multi_hop, metadata_filter}` 且 `allow_tool=false`）
- answer：仍固定 `TASK-073` 的 50-case full set
- selected case IDs 不一致 → fail-closed
- 不允许 parser-off / parser-on 用不同 case 集

### 7.5 与 TASK-075 rerank 解耦

v1 不做 parser × rerank 联合 compare（避免 2x2 = 4 条 artifact 爆炸）。两者的相对顺序（rerank 在 boost 之后）由本 spec 与 TASK-075 spec 一同约束，但两份 A/B 数据是独立产出的；联合矩阵 compare 留给后续 derived task。

## 8. Testing Strategy

### 8.1 单元测试覆盖

| 模块 | 覆盖分支 |
|---|---|
| `QueryParser.parse` | mock provider；高置信全字段、低置信触发 paraphrase、multi_intent 触发 sub_question、JSON 失败 raise、timeout raise、空 query 防御 |
| `QueryRouter.route` | 字段过阈值 → hard filter；不过 → fuzzy；overall 过 → 不 multi-query；overall 不过 → paraphrase + 强制丢弃 hard filters；query_type=multi_intent → sub_question；混合 both |
| `_apply_fuzzy_boost` | 全维度命中、部分命中、零命中、boost 上限、`pre_boost_score / boost_factor / matched_signals` 写入正确 |
| `_fuse_multi_query` | paraphrase RRF、sub_question quota+RRF 填空、both 两阶段融合、空候选防御 |
| `query_parser_provider` | OpenAI-compat HTTP、超时、5xx fail-soft、JSON schema strict 校验、cache 命中/过期/不串 key |
| `sqlite_fts.py / sqlite_vector.py` 改动 | 新增 hard filter clause：date 范围、note_type IN、tags AND/OR；零过滤时既有 SQL 行为不变 |
| `strategy.py: search_retrieval` | parser_enabled=False 既有路径不变；True 调路径正确；fail-soft 静默回退；request metadata override；`structured_query / routing_decisions` 落 response |
| Settings 加载 | `enabled=true` 但配置不全 → fail-closed；fallback 到 ask LLM 配置生效；env 解析正确 |
| benchmark CLI | flag 解析；compare 维度互斥 fail-closed |
| benchmark preflight | 配置缺失 / smoke 失败 / schema 不全 fail-closed |
| benchmark artifact | parser-off / parser-on child_results、aggregate_deltas、selected_case_ids 一致性 |

预计新增/扩展 ~50-60 条用例。

### 8.2 Integration smoke

不入 unittest，但接受验收时手动跑：

```bash
set -a && . backend/.env && set +a
python -m eval.benchmark.run_retrieval_benchmark \
  --chunking-strategy v2_section_chunk \
  --compare-query-parser \
  --case-limit 5
```

验证 artifact 字段、parser_status 分布、structured_query 形态正常。

### 8.3 Mock 策略

- 所有 LLM 调用必须 mock：`QueryParser.parse` 单测用注入 mock provider
- 测试启动时强制 `KS_QUERY_PARSER_BASE_URL=http://test.invalid`，触发 mock 路径
- 防止误打真实 API

### 8.4 Backward compat

- backend 全量 `../.conda/knowledge-steward/bin/python -m unittest discover -s tests` 通过
- 既有 ask / retrieval / context assembly / hybrid 测试无修改即通过
- TASK-072 / TASK-073 / TASK-074 已落地的 benchmark / context / parser / store 测试无回归

## 9. Risks & Open Questions

### 9.1 Risks

- **R1 parser schema drift**：LLM 偶尔返回非合法 JSON。缓解：pydantic strict、prompt 强约束、failed 状态可观测、artifact 留 raw response 字段供 debug
- **R2 multi_intent 误判**：parser 把单意图标成 multi_intent，触发 4x retrieval。缓解：`SUB_QUESTION_MAX_N=4` 上限、artifact 落 `multi_query_trigger_rate`、A/B 后看是否 > 20% 误触发
- **R3 boost 量级失衡**：fuzzy 信号 boost 把无关 candidate 拉到顶。缓解：默认权重保守（最大 ~2.18x）、`pre_boost_score` 与 `score` 都落 artifact、A/B 时检查序变
- **R4 parser model 与 ask model 不一致漂移**：默认 fallback 同模型，独立配置时风险自担
- **R5 cache stale**：prompt 改了忘 bump version。缓解：cache key 包含 `prompt_version + model`；prompt 改动走 review
- **R6 dotenv 静默失败重演**：与 SES-20260502-03 教训。缓解：Settings 加载 fail-closed；preflight 显式探测
- **R7 与 TASK-075 rerank 顺序假设**：本 spec 假设 boost 在 rerank 之前。TASK-075 implementation 时需校对截断点位

### 9.2 Decided non-goals (locked)

- **不做 parser × rerank 矩阵 compare**（v1 强制单维 compare）
- **不做 multi-dim CLI compare**（`--compare-strategies` 与 `--compare-query-parser` 互斥）
- **不接 ingest related retrieval / ask read-only tools**

### 9.3 Open questions

无 open question 留给 implementation 阶段；所有路由阈值、boost 权重、模块边界均已在 §4 / §5 锁定。

## 10. Out-of-Scope Boundaries

- 不接入 ingest related retrieval (`backend/app/services/ingest_proposal.py`)
- 不接入 ask read-only tools (`search_notes / find_backlinks / get_note_outline / search_related_notes`)
- 不接入 digest 链路
- 不实现持久化 cache（仅 in-memory LRU + TTL）
- 不实现 prompt selector / 自适应阈值
- 不修改默认 `KS_QUERY_PARSER_ENABLED=false`
- 不暴露 plugin contract 字段
- 不改 v1 / v2 chunking、indexing、schema
- 不与 TASK-075 联动 compare

## 11. Rollout Plan

### Phase 1（本任务，必交付）

1. 实现 `query_parser.py` + `query_parser_provider.py` + prompt 模板
2. 改 `strategy.py` 接入 parser；改 `sqlite_fts.py / sqlite_vector.py` 接 hard filter；改 `hybrid.py` 接 boost
3. 扩 `Settings` + env vars + fail-closed 校验
4. 扩 retrieval / answer benchmark CLI + preflight + artifact
5. 单元测试 + backend 全量回归
6. 在本机 ollama-bge-m3 vector 索引重建后跑 retrieval + answer 两层 A/B artifact
7. 默认关闭，不修改生产行为

### Phase 2（独立任务，不在本任务范围）

- 根据 Phase 1 结果决定是否切默认
- 加 plugin 端 structured_query 暴露
- 接入 ingest related retrieval / ask read-only tools 的可行性评估

### Phase 3（独立任务）

- query parser × rerank 联合矩阵 A/B
- query rewriting（HyDE）、query embedding cache、persistent cache 评估

## 12. Acceptance Criteria

1. 新增 `backend/app/retrieval/query_parser.py` 与 `query_parser_provider.py`，承载 `QueryParser / QueryRouter / FuzzyBoostDescriptor / ExecutionPlan / StructuredQuery`
2. `RetrievalSearchRequest.metadata` 新增可选 keys（`use_query_parser / query_parser_model`）；不破坏既有契约
3. `RetrievedChunkCandidate` 新增 `pre_boost_score / boost_factor / matched_signals` 字段；rerank 关闭/启用、parser 关闭/启用所有四种组合下向后兼容
4. `RetrievalSearchResponse` 新增 `structured_query / routing_decisions / query_parser_status / query_parser_latency_ms`
5. `ContextAssemblyMetadata` 新增 `query_parser_status / multi_query_kind`
6. parser 通过 env vars 配置；`enabled=true` 但配置不全时启动 fail-closed
7. parser provider 失败 / timeout / JSON 解析失败时 runtime fail-soft，trace 记 `failed`
8. SQL hard filter 翻译正确支持 date 范围、note_type IN、tags AND/OR；零过滤时 SQL 不变
9. fuzzy boost 公式按 §4.3 实现；`pre_boost_score / boost_factor / matched_signals` 落 candidate
10. multi-query 融合按 §4.3：paraphrase RRF、sub_question quota+RRF、both 两阶段
11. Router 在 `overall_confidence < multi_query_threshold` 时强制丢弃所有 hard filters，仅保留 fuzzy_signals + multi-query expansion；同 query 在两次以上调用中得到相同 ExecutionPlan（决定性）
12. in-memory LRU 缓存实现：key 至少包含 `parser_model + prompt_version + query`；命中时不调 provider；容量满 / TTL 过期正确淘汰；不同 model / version 不串 key
13. retrieval / answer benchmark CLI 增加 `--with-query-parser / --compare-query-parser`；CLI 互斥规则按 §7.1；artifact schema 按 §7.2
14. preflight `preflight_query_parser` 实现；不可用时 fail-closed
15. 在本机环境（ollama bge-m3 vector 索引已重建、deepseek-v4-flash 可用）下，跑出 `v2_section_chunk + hybrid` 的 retrieval baseline / +parser artifact 与 50-case answer baseline / +parser judge artifact
16. 默认 `chunking_strategy` 仍为 `v1_heading`；默认 `KS_QUERY_PARSER_ENABLED=false`；ask runtime 在默认配置下零行为变化
17. 单元测试覆盖 §8.1 全部分支；backend 全量 `../.conda/knowledge-steward/bin/python -m unittest discover -s tests` 通过；既有 TASK-072 / TASK-073 / TASK-074 测试无回归

## 14. Post-Implementation Findings

### 14.1 Overall trajectory (3 rounds)

| Round | Plan | hybrid_rrf Recall@10 delta | parser failed | note_type mis-extract |
|-------|------|--------------------------|--------------|----------------------|
| Main impl | 2026-05-03-task-076 | −0.3947 | 12/38 | 19/26 |
| followup-fixes | 2026-05-05-followup | −0.0263 | 0/38 | 1/38 |
| fts-raw passthrough | 2026-05-05-fts-raw | **+0.0263** | 0/38 | 1/38 |

Final v2 dataset results: `hybrid_rrf Recall@10: parser_off=0.8684, parser_on=0.8947, delta=+0.0263`（net positive, first time exceeding baseline）；`hybrid_rrf NDCG@10: parser_off=0.6755, parser_on=0.6858, delta=+0.0103`.

### 14.2 Key lessons

- **Prompt v2 was the highest-leverage change.** Adding 7 extraction rules + 5 positive examples + 3 negative examples reduced note_type mis-extraction from 19→1 and parser failures from 12→0.
- **Confidence calibration is critical.** v1 prompt's `medium`/`high` labels were systematically overconfident, causing incorrect SQL hard filters. v2 recalibrated to `low`(0.2)/`medium`(0.5)/`high`(0.8) with explicit calibration rules.
- **SQL date filter needed defensive normalization.** `COALESCE(daily_note_date, updated_at)` mixed 10-char and 19-char date strings, breaking string comparison. Fix: `substr(updated_at, 1, 10)`.

### 14.3 FTS hint preservation findings

**Problem:** `sqlite_fts._normalize_query` has a built-in hint extraction mechanism (`_strip_query_hints` + `_extract_query_hints` + `_compute_hint_boost`) that extracts date/version tokens from the raw query and gives bonus scores to matching chunks. The query parser strips these tokens into `hard_filters` (SQL WHERE) but passes only `semantic_query` to retrieval — silently bypassing the hint mechanism.

**Fix:** Minimal "signal preservation" plumbing — `ExecutionPlan` carries `raw_primary_query` alongside `primary_query`; retrieval call chain threads `raw_query_for_fts: str | None = None` through FTS branches only; `sqlite_fts` uses raw query for hint extraction when available. Vector branch continues to use clean `semantic_query` (preserving +0.17 NDCG gain).

**Result:** fts_only metrics did NOT recover (−0.3947 delta unchanged between followup-fixes and fts-raw rounds). However, hybrid_rrf Recall@10 improved from −0.0263 to +0.0263. Investigation suggests the RRF fusion benefited from hint-boosted FTS scores even though pure FTS top-10 recall didn't change.

**Design lesson:** `semantic_query` alone cannot fully substitute `raw_query` for keyword search. Future retrieval pipelines that introduce upstream query rewriting should preserve the original query for downstream keyword/hint mechanisms.

## 13. References

- `TASK-058` retrieval benchmark baseline 与 38-case headline selection
- `TASK-072` retrieval A/B framework
- `TASK-073` answer benchmark A/B framework
- `TASK-074` v2 local heading metadata（candidate 携带元数据是 boost 的前提）
- `TASK-075` BGE rerank（本任务完成后启动）
- SES-20260502-03 §14 dotenv 静默失败教训（fail-closed 设计依据）
