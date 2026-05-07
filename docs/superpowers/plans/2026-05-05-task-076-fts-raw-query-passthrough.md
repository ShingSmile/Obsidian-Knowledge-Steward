# TASK-076 FTS Raw Query Passthrough — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 让 FTS retrieval 路径使用**原始 raw_query**（保留日期/版本号 token），让 vector retrieval 路径继续使用 parser 剥离后的 **semantic_query**。这样 sqlite_fts 既有的 `_strip_query_hints` + `_extract_query_hints` + `_compute_hint_boost` 机制不被 parser 上游剥离绕过；vector embedding 仍享受 clean semantic_query 带来的 +0.18 NDCG 增益。预期 hybrid_rrf Recall@10 从 `0.9474` 回到 `≥ 0.97` baseline，并有机会净正向。

**Architecture:** 不改变 query_parser 的设计意图（它仍输出 semantic_query + hard_filters）。只做最小化的"signal preservation"plumbing：让 ExecutionPlan 多带一个 `raw_primary_query` 字段，让 retrieval call chain（strategy → v1/v2 → sqlite_fts）多接受一个 `raw_query_for_fts` 可选 kwarg，FTS 模块在 `_normalize_query` 入口择优使用 raw 而非 stripped。

**Tech Stack:** 同 TASK-076 主 plan。

- task_id: `TASK-076`（沿用，第三轮 follow-up）
- session_id: `SES-20260505-02`
- 主 spec: [docs/superpowers/specs/2026-05-03-task-076-query-parser-design.md](../specs/2026-05-03-task-076-query-parser-design.md)
- 上一轮 plan: [docs/superpowers/plans/2026-05-05-task-076-followup-fixes.md](2026-05-05-task-076-followup-fixes.md)（已执行完毕，7 commits 已合并 main）
- 本 plan 起源：SES-20260505-01 第二轮 retrieval A/B 数据分析（hybrid_rrf Recall@10 −0.026 vs baseline，FTS 18/38 case 因 date strip 受损）
- base commit: `main @ f6c934e`（task-076 worktree 已合并删除，本 plan 在 main 直接展开）

---

## 背景：为什么需要这一轮

### 上一轮（2026-05-05-followup-fixes）的产出

| 指标 | 修复前 (v1) | 修复后 (v2) |
|---|---|---|
| parser_failed | 12/38 | 0/38 ✓ |
| note_type 误抽硬过滤 | 19/38 | 1/38 ✓ |
| hybrid_rrf Recall@10 | 0.5789 | 0.9474 |
| vs baseline delta | −0.3947 | **−0.0263** |
| multi-query 触发 | 0 | 1 (sub_question) |

**接近持平 baseline**，但残留 −0.026 Recall@10 / −0.01 NDCG@10 来自单一根因。

### 残留根因（2026-05-05 case-level diagnosis）

`sqlite_fts._normalize_query` 早就内置了 hint 提取机制：

```python
# backend/app/retrieval/sqlite_fts.py:33-77
def _normalize_query(connection, raw_query, *, fts_table="chunk_fts"):
    stripped_query = _strip_query_hints(raw_query)        # 抽掉 date / version
    terms = QUERY_TERM_RE.findall(stripped_query.strip())
    ...

def _extract_query_hints(raw_query: str) -> list[str]:
    return _deduplicate_terms(
        DATE_RE.findall(raw_query) + VERSION_RE.findall(raw_query),
        casefold=True,
    )
```

提取出来的 date / version hints 被作为 `query_hints` 单独走 `_query_hint_rows`，再通过 `_compute_hint_boost` 给候选**加分**——这就是 parser_off 路径下 ask_case_007 的 target chunk 拿到 score=108 的来源。

QueryParser 在上游把 date 剥到 `hard_filters` → 传给 retrieval 的是已无 date 的 `semantic_query` → `_normalize_query` 拿到的 raw 已经无 date → `_extract_query_hints` 返回空 → **hint 加分机制完全旁路**。

具体 case 验证：
```
ask_case_007 query: "2023-10-18 的总结里，复盘会给了什么提醒？"
parser_off fts top-10:  3 chunks 全部命中 target note，score 108/108/100
parser_on  fts top-10:  0 candidates（FTS MATCH 在剥离 date 后无法定位 target）
```

SQL `hard_filter date='2023-10-18'` 虽然把候选缩到 1 个 daily note，但**只缩候选不参与 score 排序**。BM25 是 corpus-wide IDF 计算，target chunk 在剥离 date 后不一定排进 top-10。

### Fix 思路（最小改动，不破坏 spec 设计意图）

semantic_query 仍由 parser 产出（vector 受益）；同时把**原始 raw_query 也透传到 FTS 路径**，让 sqlite_fts 既有的 hint 机制继续工作。SQL hard_filter 仍按 parser 抽出的 date/note_type/tags 应用，**双信号互补不冲突**。

预期效果（基于 2026-05-05 数据外推）：

| mode | parser_off | parser_on (现) | parser_on (修后预期) |
|---|---|---|---|
| fts_only NDCG@10 | 0.8368 | 0.4337 | ~0.83 (恢复) |
| vector_only NDCG@10 | 0.4794 | 0.6654 | 0.6654 (保留增益) |
| **hybrid_rrf NDCG@10** | **0.7766** | 0.7658 | **~0.83+ (净正向)** |

---

## 执行前置

1. base commit `main @ f6c934e`（task-076 第二轮已合并），`cd backend && ../.conda/knowledge-steward/bin/python -m unittest discover -s tests` 全过
2. `data/knowledge_steward.sqlite3` vector 索引就绪（v1 1057 / v2 627 行 ollama bge-m3）
3. `KS_CLOUD_*` env 配置（deepseek-v4-flash 可用，本机 hop 可达）；新启 shell 仍要 `set -a && . backend/.env && set +a`
4. **不开新 worktree**，直接在 main 分支推 commits（前一轮已合并，没有隔离工作流的必要）。如希望隔离也可新开 `feature/task-076-fts-raw-passthrough` worktree，按治理流程二选一即可
5. **不并行做 TASK-075**（仍排队中）

---

## Task 列表（共 6 步：实现 3 步 + 验收 3 步）

### TDD-01：ExecutionPlan 增加 `raw_primary_query` 字段；Router 接收并填充

- 测试位置：`backend/tests/test_query_parser.py`（扩展 `QueryRouter` 块）
- 行为：
  - `backend/app/retrieval/query_parser.py:ExecutionPlan` 新增字段：

    ```python
    class ExecutionPlan(BaseModel):
        primary_query: str         # 既有：semantic_query (clean for vector)
        raw_primary_query: str     # 新增：用户原始 raw query (for FTS hint extraction)
        sub_queries: list[str]
        # raw_sub_queries 不需要——sub_queries 已是 LLM 生成的 clean rewrite，无 metadata 可剥
        ...（其他字段不变）
    ```

  - `QueryRouter.route` 签名加 `raw_query: str` 参数；在 `ExecutionPlan` 构造时 `raw_primary_query=raw_query`
  - 默认值兼容：旧测试调用 `Router.route(structured, config, limit)` 不带 raw_query 会抛 TypeError → 旧 router 单测必须同时更新
- 实现步骤：
  - [ ] 写测试 `test_router_carries_raw_primary_query`：传入 raw_query="2023-06-05 工作任务" + structured.semantic_query="工作任务"，断言 plan.raw_primary_query="2023-06-05 工作任务"，plan.primary_query="工作任务"
  - [ ] 跑 fail
  - [ ] 修改 ExecutionPlan + Router.route 签名 + 实现
  - [ ] 修改 `QueryRouter.route` 既有测试：所有调用点加 raw_query 参数（mirror primary 或显式给 raw query 字符串）
  - [ ] 跑 pass
  - [ ] commit：`feat(query-parser): carry raw_primary_query in execution plan for fts hint preservation`

### TDD-02：retrieval call chain 透传 `raw_query_for_fts`，sqlite_fts 优先用它做 hint 提取

- 测试位置：`backend/tests/test_retrieval_fts.py`（扩展）+ `backend/tests/test_retrieval_strategy_adapter.py`（扩展）
- 行为：
  - **sqlite_fts.py**：`search_chunks` 与 `_query_candidates` 新增可选 kwarg `raw_query_for_fts: str | None = None`
    - 当非 None 时：用它代替 `query` 作为 `_normalize_query` 的输入（即 `_strip_query_hints` / `_extract_query_hints` 都看 raw_query_for_fts）
    - 当 None 时：行为与现有完全一致，回退到 `query`
  - **strategy.py**：所有 v1/v2 retrieval 函数（`_search_v1` / `_search_v1_hybrid_once` / `_search_v2_fts` / `_search_v2_hybrid_once` 等）签名扩展 `raw_query_for_fts: str | None = None`，**仅 FTS 分支** 透传到 sqlite_fts；vector 分支不需要这个 kwarg
  - **`_dispatch_retrieval`** 也加 `raw_query_for_fts: str | None = None` kwarg，透传给 v1/v2
  - **`_search_with_parser`** 在循环内：
    - primary 调用：`raw_query_for_fts=plan.raw_primary_query`
    - sub_queries 调用：`raw_query_for_fts=None`（sub_queries 已 clean，无 metadata 可提）
  - parser_off 路径（既有）调用：`raw_query_for_fts=None`，行为完全不变
- 实现步骤：
  - [ ] 写测试：
    - `test_fts_uses_raw_query_for_hint_when_provided`：mock connection，传 `query="工作任务"` + `raw_query_for_fts="2023-06-05 工作任务"`，断言 `_normalize_query` 收到 "2023-06-05 工作任务"（用 patch monkey on `_normalize_query`）
    - `test_fts_falls_back_to_query_when_raw_is_none`：raw=None，断言 `_normalize_query` 收到 "工作任务"，既有行为不变
    - `test_strategy_adapter_threads_raw_query_to_fts`：在 `_search_with_parser` 路径上 mock parser 返回 plan.raw_primary_query="raw"、primary_query="semantic"，断言 v1/v2 的 fts 路径函数被调用时收到 raw_query_for_fts="raw"
    - `test_strategy_adapter_vector_branch_unchanged_by_raw_query`：mock vector 调用，断言 raw_query_for_fts 参数不影响 vector 路径
  - [ ] 跑 fail
  - [ ] 改 sqlite_fts.py：`search_chunks` / `_query_candidates` 加 kwarg + 在 `_normalize_query` 入口 `effective_raw = raw_query_for_fts or query`
  - [ ] 改 strategy.py：v1/v2 fts 入口、hybrid 内部 fts 分支、`_search_v1` / `_search_v2` 入口、`_dispatch_retrieval` 全链路加 kwarg；vector 分支不动
  - [ ] 改 `_search_with_parser`：primary 调用传 `plan.raw_primary_query`；sub_queries 调用传 None
  - [ ] 跑既有 fts / strategy / context_assembly / 全套 unittest 不回归
  - [ ] 跑 pass
  - [ ] commit：`feat(query-parser): thread raw_query_for_fts through retrieval chain to preserve hint extraction`

### TDD-03：5-case smoke A/B 验证（决策门）

- 目标：在跑 38-case 全集前快速验证修复方向是否正确
- case 选择（沿用 2026-05-05-followup TDD-24 的 5 case）：
  - 1 个含日期前缀且 v1 受损的 metadata_filter case：`ask_case_007`（"2023-10-18 的总结里，复盘会给了什么提醒？"）
  - 1 个含日期前缀的 single_hop case：`ask_case_001`（"2023-06-05 的工作任务里..."）
  - 1 个 multi_hop（sub_question 触发候选）：`ask_case_032`
  - 1 个 single_hop + 模糊时间：`ask_case_010`（"v6.3.0 迭代总结..."，无显式日期）
  - 1 个 abstain_or_no_hit
- 步骤：
  - [ ] 进 main 工作树（worktree 已合并），`set -a && . backend/.env && set +a`
  - [ ] 跑：

    ```bash
    /Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/.conda/knowledge-steward/bin/python -m eval.benchmark.run_retrieval_benchmark \
      --chunking-strategy v2_section_chunk \
      --compare-query-parser \
      --branch-pool-size 50 \
      --case-limit 5
    ```

  - [ ] 检查 artifact（路径会按 benchmark CLI 自动命名）：
    - `parser_on fts_only` 在 `ask_case_007 / ask_case_001` 上的 `hit_at_10` 应 ≥ parser_off（**核心证据：FTS hint 已恢复**）
    - `parser_on hybrid_rrf` 在所有 5 case 上的 `Recall@10` 应 ≥ parser_off
    - `parser_status="failed"` 数量 ≤ 1
  - [ ] **决策**：
    - 5/5 通过且 fts_only 看到 hint 恢复 → 进 TDD-04
    - 任一不通过 → 检查 `_normalize_query` 是否真的拿到 raw_query（用 print debug 或写更具体的 mock 测试）；问题极可能在 plumbing 某段没接对
  - [ ] **不 commit**（artifact 不入 git）

### TDD-04：38-case full retrieval A/B（必跑）

- 目标：完整验证 hybrid_rrf Recall@10 与 NDCG@10 是否回到 baseline 或超过
- 步骤：
  - [ ] 跑：

    ```bash
    /Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/.conda/knowledge-steward/bin/python -m eval.benchmark.run_retrieval_benchmark \
      --chunking-strategy v2_section_chunk \
      --compare-query-parser \
      --branch-pool-size 50
    ```

  - [ ] artifact 落 `eval/results/task-076-query-parser-ab-fts-raw-20260505-deepseek-v4-flash.json`（CLI 自动命名时如不带 fts-raw 后缀，手动 rename）
  - [ ] 关键指标对比表（写到收尾 SESSION_LOG）：

    | mode | baseline | parser_on (followup-fixes) | parser_on (本轮) | delta vs baseline |
    |---|---|---|---|---|
    | fts_only NDCG@10 | 0.8368 | 0.4337 | ? | ? |
    | vector_only NDCG@10 | 0.4794 | 0.6654 | ? | ? |
    | hybrid_rrf Recall@10 | 0.9737 | 0.9474 | ? | ? |
    | hybrid_rrf NDCG@10 | 0.7766 | 0.7658 | ? | ? |

  - [ ] 验收门槛：
    - **必过**：hybrid_rrf Recall@10 与 baseline 差距 ≤ 0.005（实际持平）
    - **理想**：fts_only 恢复到 0.80+，hybrid_rrf 净正向（>0.78 NDCG）
    - **失败**：若 hybrid_rrf 仍 < baseline，回头看 case-level 哪些没救回来；可能是 sub_queries 路径也需 raw 透传（当前设计 sub_queries 不带 raw）
  - [ ] **不 commit**

### TDD-05（可选）：50-case answer benchmark A/B

- 仅当 TDD-04 retrieval 持平或正向才跑（避免在已知 retrieval 退化时浪费 judge cost）
- 步骤：
  - [ ] 跑：

    ```bash
    /Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/.conda/knowledge-steward/bin/python -m eval.benchmark.run_answer_benchmark \
      --chunking-strategy v2_section_chunk \
      --variant hybrid \
      --compare-query-parser
    ```

  - [ ] artifact 落 `eval/results/task-076-query-parser-answer-ab-fts-raw-20260505-deepseek-judge.json`
  - [ ] 检查 `judge_correctness_by_multi_query_kind` 分布；与 baseline `0.8400` 比较

### TDD-06：SESSION_LOG handoff + 治理 docs 更新

- 步骤：
  - [ ] 在 main 写 `SES-20260505-02` 收口 entry 到 `docs/SESSION_LOG.md`，包含 12 个交接字段，重点：
    - Implementation 摘要（2 个 commits）
    - retrieval A/B 三轮对比表（v1 / v2 followup-fixes / v2 fts-raw）
    - 是否跑了 answer A/B + 结果
    - **结论**：parser 是否真正持平/超过 baseline，是否值得切默认（当前默认仍 false）
  - [ ] 更新 `docs/CURRENT_STATE.md`：
    - "默认下一任务" 切回 `TASK-075`（如本轮成功收口）
    - "最近完成" 加 TASK-076 fts-raw fix 行
    - 若 hybrid 净正向，spec §14 后注一条"建议下一阶段评估默认开关切换"
  - [ ] 更新 `docs/TASK_QUEUE.md`：把 TASK-076 实际验收数字回填 acceptance（最终 hybrid Recall / NDCG）
  - [ ] 更新 `docs/superpowers/specs/2026-05-03-task-076-query-parser-design.md`：
    - 在 §14 Post-Implementation Findings 加一节"§14.3 FTS hint preservation findings"，记录"semantic_query 不能完全替代 raw_query 给 FTS"的设计 lesson
  - [ ] commit：`docs: close ses-20260505-02 task 076 fts raw query passthrough with retrieval ab artifact`

---

## 收尾步骤

1. `git status` 在 main 干净
2. `git log --oneline main..HEAD` 检查 commit 链：TDD-01、TDD-02、TDD-06 共 3 commits
3. 决定：
   - 若 hybrid 净正向 → 把 TASK-076 完整收口（status=completed，回填数字），切下一任务为 TASK-075
   - 若 hybrid 持平但未超过 → 同上，但 derived small 加一条"评估 sub_queries 也透传 raw 的可行性"
   - 若 hybrid 仍退化 → 回头看 fts_only 是否真的恢复（可能 plumbing 有遗漏），不收口 TASK-076

---

## Risk Register

| ID | 风险 | 触发条件 | 缓解 |
|---|---|---|---|
| R1 | sub_queries（paraphrase / sub_question）也需要 raw query 才能 FTS hit | 多 query 场景下日期 token 仍丢失 | 当前设计假设 LLM 生成的 sub_queries 已 clean，无 metadata；TDD-04 看 ask_case_032/047 等 sub_question 触发 case 是否回升；如不回升加 derived small |
| R2 | hybrid 内部 FTS 分支与 vector 分支共享 limit / pool；raw_query 影响 FTS branch 但不影响 vector branch，可能让 RRF 融合权重偏向 FTS | 如果 FTS 突增大量 hit，vector 的相对贡献被稀释 | 已有 `--branch-pool-size 50` 保证 fts/vector 各自独立池；RRF 融合 k=60 是位置-rank-based，不被 score 量级影响 |
| R3 | 改动接触面广（v1/v2/hybrid 全链路），既有测试可能漏改 | 测试用 `_dispatch_retrieval` / `_search_v1` 等 helper 调用时不带 raw_query_for_fts kwarg | 默认值 None 保证向后兼容；测试漏改时单测仍跑过，但 strategy adapter 路径单测会暴露（TDD-02 第 3 个测试 `test_strategy_adapter_threads_raw_query_to_fts`） |
| R4 | parser_off 路径误用 raw_query_for_fts | strategy.py 漏判或 default 错误 | parser_off 路径根本不传 raw_query_for_fts 参数（默认 None），行为完全不变；既有 fts 单测覆盖 |
| R5 | 实测发现 fts_only 部分恢复但仍低于 baseline | 某些 case 不仅靠 date hint，还靠 query 中其他被剥离的词 | 看 case-level diagnosis；若是 prompt 把过多词剥到 metadata（不只 date），可能需要回到 prompt 调整（不在本 plan 范围） |

---

## 预期产出

- 2 个实现 commit（TDD-01 contract + TDD-02 plumbing）+ 1 个 docs commit（TDD-06 handoff）= **3 commits**
- 1 份 retrieval A/B artifact（TDD-04）
- 0 或 1 份 answer A/B artifact（TDD-05 可选）
- 1 份 SESSION_LOG handoff entry
- 治理 docs 同步更新

预期 retrieval Recall@10 区间：
- **乐观**：parser_on ≈ 0.98（净正向，超过 baseline）—— 通过 prompt + parser 双增强
- **中性**：parser_on ≈ 0.97（持平 baseline，FTS 恢复 + vector 增益相互平衡）
- **悲观**：parser_on ≈ 0.95（fts 部分恢复但 sub_queries 路径仍丢分）

无论哪种结果，本 plan 完成后**不切换默认开关**；切默认是独立决策任务。
