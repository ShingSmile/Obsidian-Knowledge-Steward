# TASK-075 BGE Reranker — Implementation Plan

- task_id: `TASK-075`
- spec: [docs/superpowers/specs/2026-05-02-task-075-bge-rerank-design.md](../specs/2026-05-02-task-075-bge-rerank-design.md)
- worktree: `.worktrees/task-075-bge-rerank/`
- branch: `feature/task-075-bge-rerank`（base: `main` @ commit `9260331`）
- 工程语言：TDD，每条 task 先写测试再写实现，最后跑全量回归。

## 执行前置

1. `cd backend && ../.conda/knowledge-steward/bin/python -m unittest discover -s tests` 在 base commit 通过 `447 tests`（与 `SES-20260502-02` 验收期一致）。
2. 工作区 clean，`git status` 无未跟踪改动。
3. `BAAI/bge-reranker-v2-m3` 模型可在本机加载（HuggingFace cache 已 warm 或网络可用）。若不可用，仍可推进 task 1–10，task 11 真机 benchmark 标记 blocked。
4. 已确认本机 `ollama/bge-m3:latest` `all_embedding_providers_failed`；这是 retrieval benchmark 的已知阻塞，不影响 reranker 单元测试与 mock-provider 集成测试。

## Task 列表（共 11 步）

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
  - `Settings.rerank` 从 env 加载所有键，异常值抛出明确错误（`top_k <= 0`、`request_timeout_seconds <= 0`、`provider not in {huggingface, ollama}`）。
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

### TDD-06：`OllamaRerankProvider` stub

- 测试位置：`backend/tests/test_retrieval_rerank.py`
- 行为：
  - `probe()` 默认返回 `False`，并在 trace 中说明 "ollama rerank API not available"。
  - `score()` raise `NotImplementedError`，由调用方 fail-soft 捕获。
- 实现：同文件加 stub class。
- 验收：测试覆盖 probe + score 行为。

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

### TDD-09：Benchmark preflight

- 测试位置：`backend/tests/test_ask_retrieval_preflight.py`（扩展）
- 行为：
  - `--rerank` 启用 + provider probe 通过 → preflight 通过。
  - `--rerank` 启用 + provider probe 失败 → preflight fail-closed，明确报错。
  - `--rerank` 未启用 → preflight 不触发 rerank probe。
- 实现：`backend/app/benchmark/ask_retrieval_preflight.py` 增加 rerank probe 分支。
- 验收：preflight 测试通过。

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
