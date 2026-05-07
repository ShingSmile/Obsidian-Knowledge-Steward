# TASK-075 BGE Reranker After Hybrid Coarse Ranking — Design

- task_id: `TASK-075`
- session_id: `SES-20260502-03`
- status: `draft (registered, awaiting implementation)`
- depends_on: `TASK-070` (统一 retrieval adapter), `TASK-072` (retrieval benchmark A/B), `TASK-074` (v2 sizing / local heading)
- 主线: `2026-04-30 v2 section-aware chunking`

## 1. Context

`TASK-072` retrieval A/B 在 38-case headline 上把 `hybrid_rrf` evidence `Recall@10` 推到 `0.9737`（v1/v2 同分），同时暴露 `LocatorExact@10=0.8158` 的 v2 heading metadata 漂移；`TASK-073` answer A/B 在 50-case full set 上让 `v2_section_chunk + hybrid` judge correctness 达到 `0.8400`，但 `hybrid_assembly` 反而退到 `0.8050`；`TASK-074` 已修复 v2 local heading metadata，但因本机 `ollama/bge-m3:latest` `all_embedding_providers_failed` 未出新 retrieval artifact。

当前 hybrid retrieval 的"粗排"步骤是 [backend/app/retrieval/hybrid.py:155](../../../backend/app/retrieval/hybrid.py) 中的 `_fuse_candidates`：把 FTS 与 vector 两路按 reciprocal-rank fusion 合并、按 fused score 排序、`[:limit]` 截断。RRF 仅基于位置融合，没有引入 query-document 语义相关性的二次判定。

业界与现有 evidence-recall 数字共同提示：在 RRF 之后接一个跨编码器（cross-encoder）reranker，可以在不改 indexing 与 chunking 的前提下，把候选集中真正与 query 语义匹配的项提到 top-N。本任务负责把这个能力作为可选阶段接入 hybrid pipeline，并在 retrieval benchmark 中以同集 case 跑加 / 不加重排的 A/B，给后续默认策略决策提供新一组数据点。

## 2. Goals

- 在保持 v1 / FTS-only / vector-only 等所有非 hybrid 模式默认行为不变的前提下，让 hybrid retrieval 在 RRF 粗排之后可选调用 `bge-reranker-v2-m3` 重排前 `K` 个候选。
- 把 reranker 作为 `backend/app/retrieval/rerank.py` 独立模块，不污染 strategy resolver 的对外接口；hybrid 是唯一调用方。
- 在 retrieval benchmark CLI 增加 `--rerank` 与 `--compare-rerank`，复用 `TASK-058` 的 38-case headline subset，输出 baseline / +rerank A/B artifact。
- 配置默认关闭，提供环境变量与 request override；rerank provider 不可用时 fail-soft 回到原 RRF 排序。

## 3. Non-Goals

- 不切换 `KS_RETRIEVAL_RERANK_ENABLED` 默认为 `true`；默认策略决策另开任务。
- 不修改 v1 / v2 chunking、indexing、schema、parser 任何逻辑。
- 不进入 answer benchmark / judge / runtime ask 链路（Phase 2 单独任务）。
- 不修改 `eval/benchmark/ask_benchmark_cases.json` 或 case selection 规则。
- 不优化 reranker 推理 latency；仅落 trace 字段，调优另开 small。
- 不引入 ANN 库或更换 embedding provider。

## 4. Recommended Approach

### 4.1 模块布局（用户确认 Solution C）

新增 `backend/app/retrieval/rerank.py`，包含：

- `RerankConfig` (Pydantic BaseModel)：`enabled / provider / model / top_k / request_timeout_seconds / fail_soft`
- `RerankRequestItem` / `RerankResult` 数据结构
- `RerankProvider` 抽象接口：`probe() -> bool`、`score(query: str, documents: list[str]) -> list[float]`
- `HuggingFaceRerankProvider` 实现：基于 `FlagEmbedding.FlagReranker` 加载 `BAAI/bge-reranker-v2-m3`，惰性加载 + 单进程缓存
- ~~`OllamaRerankProvider` 实现~~：**[2026-05-06 修订] 已删除**。Ollama 当前不支持 cross-encoder rerank runtime（[issue #3368](https://github.com/ollama/ollama/issues/3368)），v1 仅 huggingface 单路径。Ollama 支持后单独开 follow-up，不留 stub 避免误用
- `rerank_candidates(query, candidates, *, config, provider) -> list[RetrievedChunkCandidate]`：纯函数，不读写 sqlite

### 4.2 Hybrid 集成

`backend/app/retrieval/hybrid.py:_fuse_candidates` 在 `sort` 之后、`[:limit]` 之前插入：

```text
if config.rerank.enabled:
    pre_window = fused_candidates[:config.rerank.top_k]
    reranked = rerank_candidates(query, pre_window, config=config.rerank, provider=...)
    fused_candidates = reranked + fused_candidates[len(pre_window):]
return fused_candidates[:limit]
```

为避免重复实现 fail-soft，`rerank_candidates` 内部捕获 provider 异常，记录 `rerank_status=failed`，返回原序候选并附 `rerank_score=None`。

### 4.3 Contract 扩展

`RetrievedChunkCandidate` 新增两个可选字段：

- `rerank_score: float | None = None`：reranker 输出的相关性分数；rerank 关闭或失败时为 `None`
- `pre_rerank_score: float | None = None`：rerank 启用时记录原 fused score，便于 trace 与诊断

`score` 字段语义保持"最终用于排序的分数"：rerank 启用时被赋值为 rerank score；关闭时维持 fused score。这样下游 context assembly / metric 的排序逻辑不需要变。

`RetrievalSearchResponse` 新增 `rerank_status: str | None`，取值 `ok / failed / disabled`，用于 benchmark artifact 与诊断。

### 4.4 配置

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `KS_RETRIEVAL_RERANK_ENABLED` | `false` | 全局默认开关 |
| `KS_RETRIEVAL_RERANK_TOP_K` | `50` | 粗排取 top-K 进 reranker；rerank 后取 `[:limit]` |
| `KS_RERANK_MODEL` | `bge-reranker-v2-m3` | reranker 模型名（HF 路径推断为 `BAAI/bge-reranker-v2-m3`） |
| `KS_RERANK_PROVIDER` | `huggingface` | 仅支持 `huggingface`；保留为可扩展字段，但本任务不接入其他 provider |
| `KS_RERANK_TIMEOUT_SECONDS` | `8.0` | 单次 rerank 调用超时；超时计入 `failed` 并 fail-soft |

Request 级 override：`RetrievalSearchRequest.metadata.use_rerank: bool | None`。

### 4.5 Provider 选择策略（基于 2026-05-02 现查证据）

1. **嵌入模型走 ollama 没问题，但 reranker 走 ollama 不行。** ollama 官方 library 仅收录 `bge-m3` 等嵌入模型；`bge-reranker-*` 只在社区 namespace 出现，且**统一被 ollama 标为 "embedding" 模型**，仅给出 `/api/embed` 用法示例（参见 [ollama qllama/bge-reranker-v2-m3](https://ollama.com/qllama/bge-reranker-v2-m3) 与 [ollama issue #3368](https://github.com/ollama/ollama/issues/3368)）。Cross-encoder 的正确用法是 `(query, document)` 拼对、走 classification head 输出单一 score；ollama 的 GGUF runtime 没有这层，调 `/api/embed` 只能拿到隐藏层的池化向量，不是相关性分数。
2. **结论**：本任务的 reranker provider **只实现 `huggingface`** 一条路径，基于 `FlagEmbedding.FlagReranker`（或等价的 `transformers.AutoModelForSequenceClassification`），本地推理。`KS_RERANK_PROVIDER` 仅接受 `huggingface`；其他取值在 `RerankConfig` validator 处 fail-closed。
3. **不实现 OllamaRerankProvider stub**（之前 spec 草案的写法已作废）。理由：留 stub 容易让未来读者误以为切到 ollama 就能省 HF 依赖；事实上 ollama 路径目前必然返回不可信分数。等 ollama 主仓 `#3368` 合并 native rerank 端点后，再单独开 follow-up task 评估。
4. `HuggingFaceRerankProvider.probe()` 在 hybrid 第一次调用时执行；缺少 `FlagEmbedding` 依赖、缺模型文件或加载失败时返回 `False`，调用方按 spec §6 fail-soft；结果缓存到模块级变量，避免每个 query 反复探测。

### 4.6 Vector index 前置（基于 2026-05-02 实测）

实测发现 `data/knowledge_steward.sqlite3` 当前 `chunk_embedding=0 / chunk_embedding_v2=0` rows，即"粗排"链路里 vector 半边目前实际是空的，hybrid 退化为 FTS-only。这说明：

1. **TASK-075 reranker A/B 不能在空 vector 索引上跑**。否则 baseline 的 hybrid 与 +rerank 的 hybrid 都拿到的是 FTS-only top-K，A/B delta 衡量的是 reranker 在"伪 hybrid"上的表现，不是真实价值。
2. **本任务 acceptance 必须在 vector 索引非空的前提下才允许 PASS**。spec §8 增加一条硬约束：retrieval benchmark preflight 必须验证 `chunk_embedding`（v1）与 `chunk_embedding_v2`（v2）行数 > 0；若空则 fail-closed。
3. **vector 索引重建本身不在 TASK-075 scope 内**：执行 plan 之前先 `ollama serve` + `ollama pull bge-m3:latest` + `python -m app.indexing.ingest --build-v2-index` 重建一次默认 DB。这是前置要求，不是任务交付物。

### 4.6 Benchmark CLI

`eval/benchmark/run_retrieval_benchmark.py`：

- 新增 `--rerank` flag：在 `--strategy` 选定的单条 strategy 上启用 rerank。
- 新增 `--compare-rerank` flag：在选定的 strategy 上同集跑 baseline / +rerank 两路，artifact 顶层加 `comparison_kind=rerank_ab`。
- 与 `--compare-strategies` 互斥（首版不支持四向 cell；strategy × rerank 各两值要分两次跑或各自落 artifact）。
- artifact 字段扩展：`rerank_enabled / rerank_provider / rerank_model / rerank_top_k / rerank_status`。

### 4.7 Preflight

`backend/app/benchmark/ask_retrieval_preflight.py` 新增：当 CLI 启用 `--rerank` 或 `--compare-rerank` 时，启动 rerank provider probe；不可用则 fail-closed（与 embedding preflight 一致）。

## 5. Data Model

### 5.1 RerankConfig

```python
class RerankConfig(BaseModel):
    enabled: bool = False
    provider: Literal["huggingface"] = "huggingface"
    model: str = "bge-reranker-v2-m3"
    top_k: int = 50
    request_timeout_seconds: float = 8.0
    fail_soft: bool = True
```

`provider` 字段保留为 Literal 单值，便于未来扩展，但本任务不接入其他 provider。设置 `KS_RERANK_PROVIDER` 为 `huggingface` 以外的值时，`Settings` 加载层 fail-closed。

### 5.2 Settings 接入

`backend/app/config.py` 新增 `Settings.rerank: RerankConfig`，env-driven 加载：

- `KS_RETRIEVAL_RERANK_ENABLED` -> `enabled`
- `KS_RETRIEVAL_RERANK_TOP_K` -> `top_k`
- `KS_RERANK_MODEL` -> `model`
- `KS_RERANK_PROVIDER` -> `provider`
- `KS_RERANK_TIMEOUT_SECONDS` -> `request_timeout_seconds`

## 6. Error Handling and Edge Cases

| 场景 | 处理 |
| --- | --- |
| `RerankConfig.enabled=False` | 不调用 provider；`rerank_status=disabled`；候选保持 RRF 排序 |
| Provider probe 失败 | `rerank_status=failed`；候选保持 RRF 排序；记录 reason；不抛出 |
| `top_k > len(candidates)` | rerank 全部候选 |
| `top_k < limit` | 仍按 `top_k` rerank；`limit` 截断对未 rerank 的尾部不影响 |
| 单次 score 调用超时 | `rerank_status=failed`；候选保持 RRF 排序 |
| Provider 返回 score 数量与输入不匹配 | `rerank_status=failed`；fail-soft |
| Request override `use_rerank=True` 但全局 provider 不可用 | `rerank_status=failed`；fail-soft（不 fail-closed，因 ask runtime 不应被 reranker infra 故障打断） |
| Benchmark CLI `--rerank` 但 provider 不可用 | preflight 阶段 fail-closed（benchmark 不允许静默吞掉 rerank 结果） |

## 7. Testing Strategy

- `backend/tests/test_retrieval_rerank.py`（新文件）：
  - `RerankConfig` 默认值 / env 加载
  - `rerank_candidates` 在 mock provider 下：reorder 行为、top_k 边界、score 数量不匹配 fail-soft、超时 fail-soft、empty input
  - HF provider 的 lazy load + probe（用 monkeypatch 替换 FlagReranker，避免实际下载模型）
- `backend/tests/test_retrieval_strategy_adapter.py`（扩展）：
  - rerank disabled 时 candidate field 完全向后兼容
  - rerank enabled + mock provider 下 `score / rerank_score / pre_rerank_score / rerank_status` 字段写入正确
  - request `metadata.use_rerank` override
  - v1 / FTS-only / vector-only 默认不调用 rerank
- `backend/tests/test_ask_retrieval_benchmark.py`（扩展）：
  - `--rerank` 与 `--compare-rerank` artifact 字段
  - `--compare-strategies` 与 `--compare-rerank` 互斥
- `backend/tests/test_ask_retrieval_cli.py`（扩展）：
  - CLI 解析两个新 flag
- `backend/tests/test_ask_retrieval_preflight.py`（扩展）：
  - rerank provider 不可用 + `--rerank` -> preflight fail-closed
- 全量 backend `unittest discover -s tests` 通过。
- 真机 benchmark：在 `BAAI/bge-reranker-v2-m3` 可加载的前提下，分别跑 `v1_heading` 与 `v2_section_chunk` 各一次 `--compare-rerank`，artifact 落到 `eval/results/task-075-rerank-ab-YYYYMMDD-bge-reranker-v2-m3.json`（或两个 strategy 各一份）。

## 8. Acceptance Criteria

参见 [docs/TASK_QUEUE.md TASK-075](../../TASK_QUEUE.md) 的 `acceptance_criteria` 字段。spec 这里只列 spec-level 不可让步项：

1. v1 / FTS-only / vector-only 默认行为零变化（contract / metric / artifact 顶层字段保持 backward-compatible）。
2. rerank 关闭时不引入任何 model 加载或 HTTP 调用。
3. rerank 失败一律 fail-soft（除 benchmark preflight），不抛出阻塞 ask 主链路。
4. benchmark A/B 必须使用同一 selected case IDs 集；不一致即 fail-closed。
5. retrieval benchmark preflight 必须验证 `chunk_embedding`（v1）与 `chunk_embedding_v2`（v2）行数 > 0；空 vector 索引时 fail-closed，artifact 不允许产出。
6. provider 仅允许 `huggingface`；`KS_RERANK_PROVIDER` 取其他值时 `Settings` 加载层 fail-closed。

## 9. Decided Non-Goals (基于 2026-05-02 现查证据)

- **不实现 OllamaRerankProvider**。证据：[ollama issue #3368](https://github.com/ollama/ollama/issues/3368) 自 2024-03-27 跟踪 reranker 支持，截至 2026-05-02 没有 native rerank 端点；社区 reranker 模型（如 `qllama/bge-reranker-v2-m3`）仅能通过 `/api/embed` 调用，输出非 cross-encoder 相关性分数。等 ollama 合并 native rerank 后另开 follow-up。
- **不在本任务重建 vector 索引**。重建本身（`ollama serve` + `ollama pull bge-m3:latest` + `python -m app.indexing.ingest --build-v2-index`）是 TASK-075 的执行前置，不算交付物。

## 10. Open Questions

- Q1: HuggingFace 模型首次加载需要从远端下载约 600MB；是否需要在本仓库提供 cache 目录或预下载脚本？暂定让用户自管 `~/.cache/huggingface`，spec 不强制。
- Q2: rerank 是否需要并发 batch？首版串行单 query 即可，benchmark 跑 38 条 case × 50 个候选 ≈ 1900 次 cross-encoder forward，估算单条 ~50ms，总耗时 < 2 min，可接受。
- Q3: 默认 DB embedding 表清空的根因（2026-05-02 06:41 的 ingest 是否在 ollama 已经挂掉的状态下静默清表）值得另开 small task 复盘，避免 TASK-076+ 再重复踩。

## 11. Rollout Plan

- Phase 0 (执行前置，独立操作；2026-05-02 已完成一次)：`ollama serve` + `set -a && source backend/.env && set +a` + `python -m app.indexing.ingest --build-v2-index` 重建 `data/knowledge_steward.sqlite3` 的 v1 / v2 vector 索引。**source `backend/.env` 是必要步骤**：当前 `backend/app/config.py` 不自动加载 dotenv，没有 source 时 `KS_LOCAL_EMBEDDING_MODEL` 走默认空字符串、ingest 静默 disable embedding sync 但仍会照写 chunks。该静默行为已登记为本任务 derived `small`（dotenv 自动加载 / 显式 disabled_reason 提示）。
- Phase 1 (本任务)：retrieval 层接入 + benchmark A/B；默认关闭。
- Phase 2 (后续单独 task)：把 rerank 接入 answer benchmark；评估对 judge correctness 的影响。
- Phase 3 (后续单独 task)：基于 Phase 1 + Phase 2 数据，决定是否切默认 `KS_RETRIEVAL_RERANK_ENABLED=true`。
