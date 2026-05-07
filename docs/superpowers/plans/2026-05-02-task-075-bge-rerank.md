# TASK-075 BGE Reranker — Implementation Plan

- task_id: `TASK-075`
- spec: [docs/superpowers/specs/2026-05-02-task-075-bge-rerank-design.md](../specs/2026-05-02-task-075-bge-rerank-design.md)
- worktree: `.worktrees/task-075-bge-rerank/`
- branch: `feature/task-075-bge-rerank`（base: `main` @ commit `9260331`）
- 工程语言：TDD，每条 task 先写测试再写实现，最后跑全量回归。

## 执行前置

1. **重建默认 DB 的 vector 索引（硬前置）**：截至 2026-05-02 已在 SES-20260502-03 完成一次（v1 `1057` / v2 `627` 行 ollama bge-m3 1024 dim）。后续会话开工前若 `data/knowledge_steward.sqlite3` 又被人为清掉或重建过 chunks 但没写 embeddings，按下面流程再来一次：

   ```bash
   ollama serve            # 后台起 daemon
   ollama pull bge-m3:latest
   cd backend
   set -a && . ./.env && set +a   # 关键：当前 backend/app/config.py 不自动加载 dotenv，必须先 source 才能让 KS_LOCAL_EMBEDDING_MODEL 等进环境
   ../.conda/knowledge-steward/bin/python -m app.indexing.ingest --build-v2-index
   # 验证：
   ../.conda/knowledge-steward/bin/python -c "import sqlite3; c=sqlite3.connect('../data/knowledge_steward.sqlite3'); print('v1:', c.execute('SELECT COUNT(*) FROM chunk_embedding').fetchone()[0], 'v2:', c.execute('SELECT COUNT(*) FROM chunk_embedding_v2').fetchone()[0])"
   ```

   v1 / v2 行数都应 > 0 才能进入 TDD-07 之后的集成测试与 TDD-11 真机 benchmark。**没有 `set -a; source .env; set +a` 的话 ingest 会静默 disable embedding sync 但照写 chunks**，这是 TASK-075 derived small 已登记要修的设计缺陷。
2. `cd backend && ../.conda/knowledge-steward/bin/python -m unittest discover -s tests` 在 base commit 通过 `447 tests`（与 `SES-20260502-02` 验收期一致）。
3. 工作区 clean，`git status` 无未跟踪改动。
4. `BAAI/bge-reranker-v2-m3` 模型可在本机加载（HuggingFace cache 已 warm 或网络可用）。若不可用，仍可推进 TDD-01 ~ TDD-10，TDD-11 真机 benchmark 标记 blocked。
5. **ollama rerank 路径不实现**（spec §4.5 / §9 已固定）。如未来 ollama 合并 [issue #3368](https://github.com/ollama/ollama/issues/3368) 的 native rerank 端点，再单独开 follow-up。

## Task 列表（共 11 步；TDD-06 因 ollama 不可用降为占位说明）

### TDD-01：扩展 `RetrievedChunkCandidate` 与 `RetrievalSearchResponse`

- 测试位置：`backend/tests/test_retrieval_rerank_contract.py`（新文件，可后续合并入 `test_retrieval_rerank.py`）
- 行为：
  - `RetrievedChunkCandidate` 默认 `rerank_score=None / pre_rerank_score=None`，旧字段全部不变。
  - `RetrievalSearchResponse` 默认 `rerank_status=None`；旧 artifact 反序列化保持 backward-compatible。
- 实现：在 `backend/app/contracts/workflow.py` 添加两个可选字段 + `rerank_status`。
- 验收：targeted test 通过，且既有 `tests.test_retrieval_strategy_adapter / tests.test_retrieval_fts / tests.test_retrieval_vector` 不回归。

### TDD-02：`RerankConfig` + Settings 接入

- 测试位置：`backend/tests/test_retrieval_rerank.py`
- 行为：
  - `RerankConfig` 默认值与 spec §4.4 一致。
  - `Settings.rerank` 从 env 加载所有键，异常值抛出明确错误（`top_k <= 0`、`request_timeout_seconds <= 0`、`provider != "huggingface"` fail-closed）。
  - `provider` 字段使用 `Literal["huggingface"]`，pydantic validation 直接拒绝其他取值。
- 实现：`backend/app/config.py` 新增 `RerankConfig` 与 `Settings.rerank`。
- 验收：`tests.test_settings`（如存在）+ 新测试通过。

### TDD-03：`RerankProvider` 接口 + Mock provider

- 测试位置：`backend/tests/test_retrieval_rerank.py`
- 行为：
  - 抽象基类 `RerankProvider` 定义 `probe()` 与 `score(query, documents)`。
  - `MockRerankProvider` 用于测试，可注入预设 score 与异常。
- 实现：`backend/app/retrieval/rerank.py` 新建，定义接口与 Mock。
- 验收：新测试通过。

### TDD-04：`rerank_candidates` 纯函数

- 测试位置：`backend/tests/test_retrieval_rerank.py`
- 行为（覆盖以下分支）：
  - 正常路径：候选按 mock score 重排，`rerank_score / pre_rerank_score / score` 字段值正确。
  - `top_k > len(candidates)`：rerank 全部。
  - `top_k = 0`：不调用 provider；返回原序，`rerank_score=None`。
  - Provider raise：fail-soft，原序返回，`rerank_score=None`，`status=failed`。
  - Provider 返回 score 数量不匹配：fail-soft。
  - Empty candidates：直接返回，不调用 provider。
- 实现：`backend/app/retrieval/rerank.py:rerank_candidates`。
- 验收：分支测试全过。

### TDD-05：`HuggingFaceRerankProvider`（带 lazy load + monkeypatch 测试）

- 测试位置：`backend/tests/test_retrieval_rerank.py`
- 行为：
  - `probe()` 第一次调用尝试 import `FlagEmbedding`；缺失时返回 `False`。
  - `score()` 调用 `FlagReranker.compute_score(pairs, normalize=True)`；测试用 monkeypatch 替换 `FlagReranker`，避免真实下载。
  - 模块级 cache：同一 process 内只加载一次。
- 实现：`backend/app/retrieval/rerank.py:HuggingFaceRerankProvider`。
- 验收：mock 测试通过；不允许在测试中真实下载模型。

### TDD-06：（已删除）OllamaRerankProvider 不实现

- 原计划：在 rerank 模块中新增 `OllamaRerankProvider` stub。
- 决策更新（2026-05-02 现查证据 + 2026-05-06 follow-up 确认）：spec §9 已确定不实现 ollama 路径；`KS_RERANK_PROVIDER` 仅接受 `huggingface`，pydantic Literal 在配置层直接拒绝其他取值。**本步骤永久删除，不留 stub class，避免给后续 contributor 误导**。
- 替代行动：在 TDD-02 的 Settings 测试里加一条 `provider="ollama"` 应抛 validation error 的负向测试（已在 `backend/tests/test_retrieval_rerank.py:test_invalid_provider_env_fail_closed` 落地）。

### TDD-07：Hybrid 集成

- 测试位置：`backend/tests/test_retrieval_strategy_adapter.py`（扩展）
- 行为：
  - `KS_RETRIEVAL_RERANK_ENABLED=false` 时 hybrid 行为零变化（既有测试不回归）。
  - `enabled=true` + Mock provider：候选按 mock score 重排；`rerank_status=ok`。
  - `enabled=true` + provider probe 失败：fail-soft，candidate 顺序不变，`rerank_status=failed`，候选 `rerank_score=None`。
  - `metadata.use_rerank=False` override：即使全局启用也不调用 provider。
  - `metadata.use_rerank=True` + 全局禁用：调用 provider。
  - `top_k=50` 与 `limit=10`：rerank 仅作用于前 50；超过 50 的候选保持原序，最终取 top-10 后的顺序符合 rerank 结果。
  - v1_heading hybrid 与 v2_section_chunk hybrid 都能复用同一 rerank 路径。
  - FTS-only / vector-only 默认 **不** 调用 rerank；除非显式从 strategy adapter 入口外注入（首版不暴露此入口）。
- 实现：
  - 修改 `backend/app/retrieval/hybrid.py:_fuse_candidates` 调用 `rerank_candidates`。
  - 在 `backend/app/retrieval/strategy.py` 把 `RerankConfig` 与 metadata override 透传给 hybrid。
  - 新增 `effective_rerank_status` 写到 `RetrievalSearchResponse`。
- 验收：strategy adapter 全套测试 + 新增分支通过。

### TDD-08：Benchmark CLI `--rerank` / `--compare-rerank`

- 测试位置：`backend/tests/test_ask_retrieval_cli.py`（扩展）
- 行为：
  - `--rerank` 单独使用：在选定 strategy 下启用 rerank，artifact `rerank_enabled=true`、`rerank_status` 落字段。
  - `--compare-rerank`：在选定 strategy 下跑 baseline / +rerank 两路，顶层 `comparison_kind=rerank_ab`，`strategy_results` 数组长度 2，selected case IDs 一致。
  - `--compare-strategies` 与 `--compare-rerank` 同时给 → argparse 直接报错。
  - `--rerank` 与 `--compare-rerank` 同时给 → argparse 报错（避免歧义）。
- 实现：
  - `eval/benchmark/run_retrieval_benchmark.py` 增加 flag 与 mutex 校验。
  - `backend/app/benchmark/ask_retrieval_benchmark.py` 增加 rerank-aware artifact builder。
- 验收：CLI 测试 + benchmark unit 测试通过。

### TDD-09：Benchmark preflight（rerank probe + vector index 非空）

- 测试位置：`backend/tests/test_ask_retrieval_preflight.py`（扩展）
- 行为：
  - **Rerank 维度**：
    - `--rerank` 启用 + provider probe 通过 → preflight 通过。
    - `--rerank` 启用 + provider probe 失败 → preflight fail-closed，明确报错。
    - `--rerank` 未启用 → preflight 不触发 rerank probe。
  - **Vector index 维度（spec §4.6 / §8.5 约束）**：
    - 任何 retrieval benchmark 运行（无论 rerank 是否启用）：v1 路径需 `chunk_embedding` 行数 > 0；v2 路径需 `chunk_embedding_v2` 行数 > 0。
    - 行数为 0 时 fail-closed，错误信息明确给出"请重建 vector 索引"提示与命令模板。
    - 已存在的 `embedding_provider` preflight 不被替换；新检查只补充"DB 是否真有 vector 行"。
- 实现：`backend/app/benchmark/ask_retrieval_preflight.py` 增加 rerank probe 分支与 `_assert_vector_index_populated(connection, chunking_strategy)` 工具函数。
- 验收：preflight 测试通过；既有 preflight 测试不回归。

### TDD-10：Backend 全量回归

- 命令：`cd backend && ../.conda/knowledge-steward/bin/python -m unittest discover -s tests`
- 期望：`>= 447 tests` 通过（新增至少 ~12 条 rerank 相关测试，预期 `>= 459`）。
- 同时跑：`git diff --check` 通过；`backend/.ruff_cache` 等不入库。

### TDD-11：真机 benchmark A/B（best-effort）

- 命令模板：

```bash
cd backend
KS_RETRIEVAL_RERANK_ENABLED=true KS_RERANK_PROVIDER=huggingface \
  ../.conda/knowledge-steward/bin/python ../eval/benchmark/run_retrieval_benchmark.py \
  --strategy v1_heading --compare-rerank \
  --output ../eval/results/task-075-rerank-ab-v1-$(date +%Y%m%d).json
KS_RETRIEVAL_RERANK_ENABLED=true KS_RERANK_PROVIDER=huggingface \
  ../.conda/knowledge-steward/bin/python ../eval/benchmark/run_retrieval_benchmark.py \
  --strategy v2_section_chunk --compare-rerank \
  --output ../eval/results/task-075-rerank-ab-v2-$(date +%Y%m%d).json
```

- 期望：两份 artifact 都包含 `comparison_kind=rerank_ab / strategy_results / aggregate_deltas / rerank_status=ok`。若 `BAAI/bge-reranker-v2-m3` 在本机加载失败，记录 `rerank_status=failed`，TDD-11 标记 `blocked`，仍可视为 acceptance 软约束（spec §8 已声明：provider 不可用时只要求代码与单元测试通过）。
- 不强制最小数值阈值；artifact 文件本身就是验收交付物。

## 收尾步骤

1. 在 worktree 内提交 commits（小步、每条 TDD task 一条）。
2. 切回 main，按 governor Level 2 更新 `docs/SESSION_LOG.md / docs/TASK_QUEUE.md / docs/CURRENT_STATE.md`，并视情况更新 `docs/CHANGELOG.md`（属于"功能新增"，建议升一条 patch / minor 条目）。
3. 用 `superpowers:requesting-code-review` 走一遍 review；review 通过后再合回 main。
4. 真机 benchmark artifact（如已产出）落到 `eval/results/`，但默认 **不** 入 git（与 TASK-073 / 074 一致）。

## Risk Register

| Risk | 触发条件 | 缓解 |
| --- | --- | --- |
| HF transformers 首次下载失败 | 本机无网 / 权限 | TDD-11 标 blocked；TDD-01 ~ TDD-10 仅依赖 mock，不受影响 |
| 模型加载吃显存 / 内存 | 大模型机器配置低 | `bge-reranker-v2-m3` 本体约 600MB；HF 默认 fp32 推理可吃 ~2.5 GB；如内存吃紧考虑 `use_fp16=True` |
| 测试中误触发真实 download | monkeypatch 漏掉某个路径 | TDD-05 必须 monkeypatch `FlagReranker` 整个类，并在测试启动前 `os.environ["TRANSFORMERS_OFFLINE"]="1"` |
| rerank 引入 ask 主链路阻塞 | runtime 中 reranker 失败未 fail-soft | spec 明确 ask runtime 路径 fail-soft；benchmark preflight 是 fail-closed |
| benchmark artifact 字段冲突 | `--compare-rerank` 与 `--compare-strategies` 同时给 | argparse 互斥 + 单元测试覆盖 |
