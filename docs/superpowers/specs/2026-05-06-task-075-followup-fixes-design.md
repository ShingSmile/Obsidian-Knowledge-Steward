# TASK-075 Follow-up Fixes — Design

- task_id: `TASK-075` (derived follow-up; close TASK-075 收尾内)
- parent_spec: [docs/superpowers/specs/2026-05-02-task-075-bge-rerank-design.md](2026-05-02-task-075-bge-rerank-design.md)
- session_id: `SES-20260506-01` (待分配)
- date: 2026-05-06
- status: `draft (awaiting implementation plan)`
- 主线: `2026-04-30 v2 section-aware chunking`

## 1. Context

`TASK-075` Phase 1 实现已合 `feature/task-075-bge-rerank` 分支（HEAD `5b005a1`，9 commits，522 tests OK）。2026-05-05 真机 v2 dataset A/B 暴露关键退化与代码层缺陷：

**v2 dataset A/B（38-case）实测**：

| Strategy | Metric | Baseline | +Rerank | Delta |
|---|---|---|---|---|
| v1_heading | NDCG@10 | 0.6360 | 0.7058 | **+11.0%** ✅ |
| v1_heading | Recall@10 | 0.8947 | 0.8684 | -2.9% |
| v2_section_chunk | Recall@10 | 0.8947 | 0.7895 | **-11.8%** ❌ |
| v2_section_chunk | NDCG@10 | 0.6605 | 0.6040 | **-8.6%** ❌ |
| v2_section_chunk | LocatorExact@10 | 0.1316 | 0.1842 | +40.0% |

[code-reviewer 报告](../../../eval/results/task-075-rerank-ab-v2-20260505-v2dataset.json) 经全量代码审查后定位 3 阻塞 + 4 重要 + 3 建议级问题。最强嫌疑根因：**v2 section-aware chunk 喂给 BGE reranker 的 document text 仅含 chunk 正文，未拼 heading 上下文**——v1 chunk 自带 heading 在文中，v2 不含，导致跨编码器在无标题段落上语义漂移。叠加 FlagReranker 默认 `max_length=512` 静默截断，长 v2 chunk 命中位置可能被截掉。

本 follow-up 专门修复审查暴露问题、用真机 A/B 闭环验证 heading 假设，并把治理文档（spec / plan）与代码事实对齐。

## 2. Goals

- 修复 3 阻塞问题：reranker doc 拼 heading；HF provider 测试加 `TRANSFORMERS_OFFLINE=1` 防线；治理文档 ollama Literal 与代码同步（删 ollama 从 `KS_RERANK_PROVIDER` 可选值）
- 修复 4 重要问题：可配 `max_length` 字符级截断 + 截断率计数；`use_fp16` 暴露；删除 `fail_soft` dead config；CLI mutex 上提到 argparse 层
- 修复 3 建议级问题：删 `top_k=0` dead branch；`HuggingFaceRerankProvider.model_name` public property；artifact `score` 字段量纲切换文档
- 真机 v2 A/B 验证 heading + 截断假设是否解释 v2 退化
- spec / plan / SESSION_LOG / TASK_QUEUE 治理文档同步

## 3. Non-Goals

- 不切换 `KS_RETRIEVAL_RERANK_ENABLED` 默认为 `true`（与 parent spec §3 一致）
- 不实现 `OllamaRerankProvider`（spec §9 明确推迟到 ollama issue #3368 落地后开 follow-up）
- 不进入 ask runtime / answer benchmark 链路
- 不调整 v1 / v2 chunking、indexing、schema 任何逻辑
- 不优化 reranker 推理 latency
- 不引入 `RetrievedChunkCandidate.score` 字段语义变更（仅在文档层面注明量纲切换）

## 4. Recommended Approach

### 4.1 Heading-aware document construction（阻塞 1 修复）

新增纯函数 `_build_rerank_documents(candidates: list[RetrievedChunkCandidate]) -> list[str]`：

```python
def _build_rerank_documents(candidates):
    docs = []
    for c in candidates:
        heading = c.local_heading_path or c.heading_path
        if heading:
            docs.append(f"{heading}\n\n{c.text}")
        else:
            docs.append(c.text)
    return docs
```

- v2 优先使用 `local_heading_path`（更细粒度，section 级），缺失时回退到 `heading_path`
- v1_heading chunk 同样受益（heading 显式拼接比"自然在文中"更稳定）
- 替换 [rerank.py:128](../../../backend/app/retrieval/rerank.py:128) 原 `[c.text for c in to_rerank]`

### 4.2 字符级截断 + 截断计数（重要 #4 修复）

`RerankConfig` 新增：

| 字段 | 默认 | env |
|---|---|---|
| `max_length` | `1024` | `KS_RERANK_MAX_LENGTH` |
| `use_fp16` | `False` | `KS_RERANK_USE_FP16` |

新增函数 `_truncate_documents(docs: list[str], max_length: int) -> tuple[list[str], int]`：

- 字符级粗截断阈值 = `max_length * 4`（中文 token≈char/1.5，英文≈char/4，留余量）
- 超阈值时截断到该长度，截断计数 +1
- log warn `"truncated {count} of {total} rerank documents (max_length={max_length})"`
- 截断率写入 `RetrievalSearchResponse.rerank_truncation_count: Optional[int] = None`（新增可选字段，向后兼容）

字符级而非 token 级的理由：避免在 retrieval 层引入 transformers tokenizer 依赖；`max_length=1024` 与 `*4` 对中英文都有 ~30% 余量，fail-safe。

### 4.3 HF provider `use_fp16` + 测试 OFFLINE 防线（阻塞 2 修复）

- `HuggingFaceRerankProvider.__init__(self, model_name, use_fp16=False)`：传给 `FlagReranker(model_name, use_fp16=use_fp16)`
- 新建/扩展 `backend/tests/conftest.py`：`os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")` 在测试 session 起点设置
- 不在 production code path 强制 OFFLINE（不影响 ask runtime 真实加载）

### 4.4 治理文档与代码同步（阻塞 3 修复）

- `specs/2026-05-02-task-075-bge-rerank-design.md` §4.4 §5.1 §9 的 `Literal["huggingface", "ollama"]` → `Literal["huggingface"]`
- `plans/2026-05-02-task-075-bge-rerank.md` TDD-06 状态由"实现 stub class"改"已删除（无 stub），替代行动 = config 负向校验"
- code 层 [config.py:17](../../../backend/app/config.py:17) 已是 `Literal["huggingface"]`，无需改

### 4.5 Dead code & API 清理（重要 #5 / 建议 #1 #2）

- 删除 `RerankConfig.fail_soft`（runtime 始终 fail-soft 是代码语义不应可配；benchmark fail-closed 在 preflight 层强制）
- 删除 [rerank.py:119](../../../backend/app/retrieval/rerank.py:119) `if config.top_k == 0` dead branch（pydantic `gt=0` 已禁，永远走不到）
- `HuggingFaceRerankProvider.model_name` public property，preflight [ask_retrieval_preflight.py:168](../../../backend/app/benchmark/ask_retrieval_preflight.py:168) 改用 public name

### 4.6 CLI mutex 上提（重要 #8 修复）

`eval/benchmark/run_retrieval_benchmark.py` 把 `--rerank` / `--compare-rerank` 改进 argparse mutex group（与 `--compare-strategies` 同机制），删除 preflight 之后的 if 块——避免用户两 flag 同时给时无谓做 HF probe 再报错。

### 4.7 Artifact 字段语义文档（建议 #3）

`eval/benchmark/ask_benchmark_spec.md` 加注释：
- `RetrievedChunkCandidate.score`：baseline artifact 是 fused RRF score (0~0.05)；+rerank artifact 是 normalized rerank score (0~1)
- `RetrievedChunkCandidate.pre_rerank_score`：始终为 fused RRF score（rerank 启用时才有值）
- `RetrievalSearchResponse.rerank_truncation_count`：rerank 启用时该 case 被字符截断的 doc 数

## 5. Contract Changes

新增（向后兼容，旧 artifact 反序列化不破坏）：

- `RerankConfig.max_length: int = 1024`
- `RerankConfig.use_fp16: bool = False`
- `RetrievalSearchResponse.rerank_truncation_count: Optional[int] = None`

删除：

- `RerankConfig.fail_soft`（dead config，未被任何 caller 使用，删除安全）

`HuggingFaceRerankProvider.model_name` 由 `_model_name` 私有访问改为 public property（preflight 已是唯一外部 caller，已知点改一处）。

## 6. Failure Modes

| 场景 | 行为 |
|---|---|
| `max_length` env 非法值（`<=0`） | pydantic validation fail-closed |
| `use_fp16=True` 但模型不支持 fp16 | FlagReranker 内部 fallback 或 raise；HuggingFaceRerankProvider 维持现有 fail-soft 包裹 |
| 测试环境 `TRANSFORMERS_OFFLINE=1` 但 cache 缺失 | monkeypatch FlagReranker 整个类（与 parent spec TDD-05 一致）；不会真触发下载 |
| 字符级截断切到 token 中间 | BGE tokenizer 自动处理 boundary（中文 char-level 切分本就常见）；不引入新失败模式 |
| heading 拼接后 v2 A/B 仍退化超 -5% | F07 标 fail；不强 merge；单独开诊断 task 排查 BGE 与 section-aware chunking 的根本不兼容 |

## 7. Test Plan

完整任务拆分见对应 implementation plan（`plans/2026-05-06-task-075-followup-fixes.md`，由 writing-plans 阶段产出）。验收要点：

- 全量回归 `>= 528 tests`（522 + 至少 6 新 case）OK
- 真机 v2 A/B 验收阈值：
  - Recall@10 delta 由 -11.8% **改善到 ≤ -3%**
  - NDCG@10 delta 由 -8.6% **改善到 ≥ 0%**
  - v1 NDCG@10 +11% 不回退
- 真机 artifact 落 `eval/results/task-075-followup-rerank-ab-{v1,v2}-YYYYMMDD.json`，不入 git

## 8. Risks

| Risk | 触发条件 | 缓解 |
|---|---|---|
| heading 拼接不解决 v2 退化 | 真根因是 BGE 与 section-aware chunking 的模型不匹配（与训练分布差异） | F07 fail 不强 merge；单独开诊断 task；可考虑 fp16 / max_length 调参或换 reranker 模型（如 `bge-reranker-large`） |
| `max_length=1024` 字符级估算切错位 | 中文 token 密度 > 估算 | `rerank_truncation_count` 暴露真实截断率，事后调参；不阻塞合并 |
| `TRANSFORMERS_OFFLINE` 误伤 production | conftest 设置泄露到 production code path | conftest scope 仅作用于 test discovery；ask runtime 不读这个环境变量分支 |
| 删除 `fail_soft` 字段破坏既有 env 配置 | 用户已设 `KS_RERANK_FAIL_SOFT=...` | pydantic ignore extra env vars；不会 crash 但不再生效；CHANGELOG 注明 breaking config field 移除 |

## 9. Open Questions

无（设计期决策已在 brainstorming 阶段全部解决：`max_length=1024` / 截断字符级 / TASK 编号 derived in TASK-075 / A/B 阈值如 §7）。

## 10. References

- 父 spec：[2026-05-02-task-075-bge-rerank-design.md](2026-05-02-task-075-bge-rerank-design.md)
- 父 plan：[2026-05-02-task-075-bge-rerank.md](../plans/2026-05-02-task-075-bge-rerank.md)
- 真机 v2 A/B artifact：[eval/results/task-075-rerank-ab-v2-20260505-v2dataset.json](../../../eval/results/task-075-rerank-ab-v2-20260505-v2dataset.json)
- 真机 v1 A/B artifact：[eval/results/task-075-rerank-ab-v1-20260505-v2dataset.json](../../../eval/results/task-075-rerank-ab-v1-20260505-v2dataset.json)
- BGE 模型：[BAAI/bge-reranker-v2-m3](https://huggingface.co/BAAI/bge-reranker-v2-m3) (max_length 8192 但 FlagReranker 默认 512)
- Ollama rerank 现状：[ollama/ollama#3368](https://github.com/ollama/ollama/issues/3368)
