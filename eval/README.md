# Eval Baseline

> 说明（2026-12-18）：本文讲的是早期问答功能的评测。它依赖的题库（`eval/benchmark/ask_benchmark_cases*.json`）、评测结果（`eval/results/` 顶层的 json）和示例库 `sample_vault/` 已从仓库移除（里面抄着作者真实笔记的原文），`eval/golden/` 里直接跑示例库的 4 条 case 也一并删了。
> 因此下面的命令不能照着跑；正文保留原样，作为当时的记录。

当前目录用于存放：

- `golden/`：golden set 样本
- `results/`：每次评估输出

其中 `eval/golden/` 仍然是回归层，负责固定的 eval 回归样本；`eval/benchmark/` 是新的 benchmark 数据层，负责维护可增量扩展的 ask benchmark 数据集和 review backlog。

当前已落地的是“interview-first P0 baseline”，而不是先凑满固定 30 条样本再开始回归。

当前 baseline 的关键事实：

- golden set 已扩到 18 条 case
- 结果文件当前为 `schema_version=1.2`
- 每条 case 会输出最小 `quality_metrics`
- 全局结果会聚合 `metric_overview`
- 样本继续混合真实 `sample_vault` 回归与 deterministic fixture bad case

当前真实覆盖面包括：

- ask：retrieval-only、metadata filter fallback、hybrid retrieval、编号越界、合法 grounded answer、semantic overclaim 的 `unsupported_claim`
- governance / proposal：`INGEST_STEWARD` waiting proposal、no-proposal fallback、retrieval-backed analysis evidence
- digest / proposal：structured digest、empty-index fallback、waiting proposal
- resume / writeback：reject、writeback success、writeback failure

执行入口为 [eval/run_eval.py](/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/eval/run_eval.py)，每次运行会向 `results/` 落一份带时间戳的 JSON 结果文件。

当前最小指标包括：

- `faithfulness`
- `relevancy`
- `context_precision`
- `context_recall`

当前 baseline 仍然刻意限制在“本地、可解释、可重复”的范围内：

- 不依赖在线 judge 或外部评测平台
- 不把本轮扩成分场景 benchmark 或 dashboard
- 不把离线指标直接接进 ask runtime gate

## Operator Entry Points

`eval/run_eval.py` 仍然是 regression baseline runner，用来跑整套 eval 回归，不替代 benchmark 数据层。

`eval/benchmark/run_retrieval_benchmark.py` 是 retrieval-only benchmark 入口，只跑 ask retrieval benchmark；它支持 `--output` 显式指定结果文件，也支持 `--dataset` 覆盖数据集路径做 smoke test。`--output` 省略时，结果会落到 `eval/results/` 下的默认时间戳文件。

`eval/benchmark/run_answer_benchmark.py` 是 answer benchmark 入口，只跑 ask answer benchmark；它支持 `--mode smoke|full`、`--output`、`--dataset`、`--case-limit`、`--variant hybrid|hybrid_assembly|hybrid_assembly_gate`，以及 `--chunking-strategy v1_heading|v2_section_chunk` 或 `--compare-strategies` 同 case A/B。运行前会先做 cloud provider / canonical model / 数据集 / smoke subset 的 preflight 检查，失败会直接退出，不会发起 benchmark。judge 默认关闭；显式传 `--judge enabled` 时会在 answer 生成后追加 judge score，不会进入 ask runtime，也不会影响 `eval/run_eval.py`。answer 生成模型走普通 provider 配置；judge 可用 `KS_JUDGE_BASE_URL / KS_JUDGE_API_KEY / KS_JUDGE_MODEL` 或 `--judge-base-url / --judge-api-key / --judge-model` 独立覆盖。

`eval/benchmark/judge_answer_benchmark_artifact.py` 是 answer benchmark artifact replay 入口，用于对已有 `ask_answer` 或 `chunking_strategy_ab` artifact 离线补跑 judge，不重新生成答案。judge 失败会写入每条记录的非 scored `judge_score`，不会覆盖 deterministic rule score。

2026-04-30 当前 `TASK-062` 的最新 `hybrid` judge 口径为：answer model 使用 `qwen3.6-flash`，judge model 使用 `qwen3.6-max-preview`；历史 full artifact 是 `/tmp/task-062-full-hybrid-v2-judge-20260429.json`，35 条定向重跑 artifact 是 `/tmp/task-062-rerun-35-hybrid-qwen36flash-v2-judge-20260430.json`。当前 `judge_answer_correctness=0.805` 是原 full artifact 与定向 rerun artifacts 的合成统计，不是单一 fresh full artifact；若要对外发布严格结果，应重新跑一次完整 full `hybrid`。

示例：

```bash
/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/.conda/knowledge-steward/bin/python eval/benchmark/run_retrieval_benchmark.py --output /tmp/retrieval-benchmark.json
```

```bash
set -a; source backend/.env; set +a
./.conda/knowledge-steward/bin/python eval/benchmark/run_answer_benchmark.py --mode smoke --output /tmp/task-059-smoke.json
./.conda/knowledge-steward/bin/python eval/benchmark/run_answer_benchmark.py --mode full --output /tmp/task-059-full.json
```

```bash
set -a; source backend/.env; set +a
./.conda/knowledge-steward/bin/python eval/benchmark/run_answer_benchmark.py \
  --mode smoke \
  --compare-strategies \
  --variant hybrid \
  --variant hybrid_assembly \
  --case-limit 5 \
  --judge enabled \
  --judge-model deepseek-v4-pro \
  --output /tmp/task-073-smoke-ab-judged.json

./.conda/knowledge-steward/bin/python eval/benchmark/judge_answer_benchmark_artifact.py \
  --input /tmp/task-073-smoke-ab.json \
  --output /tmp/task-073-smoke-ab-judged.json \
  --judge-model deepseek-v4-pro
```

## Ask Benchmark Dataset Workflow

`eval/benchmark/` 目录下的 operator 入口是：

```bash
/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/.conda/knowledge-steward/bin/python eval/benchmark/manage_ask_benchmark.py validate
```

生成候选批次：

```bash
/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/.conda/knowledge-steward/bin/python eval/benchmark/manage_ask_benchmark.py generate-batch --count 5 --output /tmp/ask_batch.json
```

应用 review 结果：

```bash
/Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/.conda/knowledge-steward/bin/python eval/benchmark/manage_ask_benchmark.py apply-review --batch /tmp/ask_batch.json --review /tmp/ask_review.json
```

`apply-review` 支持 partial review 文件：只会处理 `--review` 中出现的 case，其余 batch 条目会被跳过，并在成功输出里显式报告 skipped 数量。

review 文件的校验是严格的：每个被 review 的 candidate 或 backlog item 都必须提供非空的
`expected_relevant_paths`、`expected_relevant_locators` 和 `expected_facts`，并且每个 locator 的
`note_path` 必须出现在 `expected_relevant_paths` 中。

路径覆盖参数 `--dataset`、`--backlog`、`--vault-root` 都可用于临时副本或 smoke test，不会强制写入正式文件。

后续如需继续扩样本，优先补齐：

- `TASK-040`：把当前结果正式切成治理 vs 问答的分场景 benchmark
- 新增 workflow 的高风险 bad case
- groundedness 规则最容易误判的中文样本
- 写回 / 恢复 / scoped ingest 相关回归，而不是先机械追求样本条数
