# TASK-076 Query Parser Follow-Up Fixes — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 修复 SES-20260504-01 retrieval A/B 暴露的 13 个 bug（hybrid_rrf Recall@10 −0.3947），让 parser-on 至少持平 parser-off baseline；不切默认开关，不修改 spec 设计原则。

**Architecture:** 同 TASK-076 主 plan；本 plan 只在既有模块上做修复 + prompt 重写 + A/B 重跑。

**Tech Stack:** 同主 plan。

- task_id: `TASK-076`（沿用，不开新 task）
- session_id: `SES-20260505-01`
- 主 spec: [docs/superpowers/specs/2026-05-03-task-076-query-parser-design.md](../specs/2026-05-03-task-076-query-parser-design.md)
- 主 plan: [docs/superpowers/plans/2026-05-03-task-076-query-parser.md](2026-05-03-task-076-query-parser.md)
- 本 plan 起源：SES-20260504-01 retrieval A/B negative result（Recall@10 −0.3947）的 code review
- worktree: `.worktrees/task-076-query-parser/`（沿用）
- branch: `feature/task-076-query-parser`（在 implementation commit `e6616cd` 之后追加 P0/P1/P2 commits）

---

## 问题摘要（来自 SES-20260505-01 code review）

13 个 bug 按对 retrieval Recall 的贡献排序：

**CRITICAL（主因）**：
- **C1**：prompt few-shot 教 LLM 输出高 confidence（0.6–0.95），与 `hard_filter_threshold=0.7` 组合导致 19/26 ok case 把 note_type 上硬过滤、15/26 上 date 硬过滤
- **C2**：LLM 把 query 关键词误抽为 metadata
  - "总结/复盘/迭代" → `note_type=summary_note`（DB 仅 3 条 summary，196 条 daily → 干掉 97% 候选）
  - "工作任务"等 → `tags=[...]`（多数笔记 tags_json=[] → SQL `EXISTS json_each` 全部 False）
- **C3**：multi_query 0/38 触发——LLM 永远高 overall，paraphrase trigger 永远不满足
- **C4**：12/38 parser failed，但 failure_reason 不写 artifact，无法诊断

**MAJOR**：
- **M5**：`_normalize_llm_output` 写 dead `hard_filters.date`（display 误导）
- **M6**：date hard filter 字符串比较类型不匹配（`COALESCE(daily_note_date, updated_at)` 单天范围对所有 `updated_at='YYYY-MM-DD HH:MM:SS'` 笔记永远 False）
- **M7**：`_search_with_parser` 跳过 `_dispatch_retrieval` 的 response 标准化（丢失 `effective_strategy_config / vector_branch_status / effective_mode`）
- **M8**：parser_on/off 候选池基数不同（parser_on 100 unique vs parser_off 20 unique；**本 bug 对 parser_on 有利，不解释当前退化，但 A/B 不公平**）

**MINOR**：
- **N9**：Settings 在 import time 冻结 env（`os.getenv` 求值在 dataclass field 默认值）
- **N10**：`MockQueryParserProvider` 队列空 raise IndexError 而非 QueryParserError
- **N11**：probe docstring 与代码不一致
- **N12**：`apply_fuzzy_boost` 直接 mutate candidate
- **N13**：低 overall 时 fuzzy_descriptors 仍生效 boost（spec 上有歧义，但与"低 overall 不可信"语义矛盾）

---

## 执行前置

1. 进 worktree：`cd .worktrees/task-076-query-parser`
2. 确认 base：`git log --oneline -1` 应在 `e6616cd fix(query-parser): transform LLM fields output to StructuredQuery format`
3. backend 全量 `643 tests` 在 base 通过（已在 SES-20260505-01 验证）
4. 默认 DB vector 索引已就绪（v1 1057、v2 627，bge-m3 1024 dim）；新启 shell 仍要 `set -a && . backend/.env && set +a`
5. `KS_QUERY_PARSER_*` env 与 `KS_CLOUD_*` fallback 配置可用（验证：`echo $KS_CLOUD_BASE_URL` 非空）

---

## Task 列表（共 11 步：P0 5 步 / P1 3 步 / P2 1 步 / 验收 2 步）

### P0：必须修，A/B 重跑才能改善

#### TDD-19：重写 prompt → `2026-05-05-v2.md`，confidence 校准 + 反例

- 目标：解决 C1（confidence 过高）+ C2（语义关键词误抽 metadata）
- 测试位置：`backend/tests/test_query_parser.py`（snapshot 测试）
- 行为：
  - 新增 `backend/app/retrieval/query_parser_prompts/2026-05-05-v2.md`，**保留** v1 文件作为历史
  - 在 v2 prompt 中实现以下结构（不要修改 schema 形式，只改 examples 与 constraints）：
    1. **Output Schema**（保持不变）
    2. **5 个 positive examples，confidence 重新校准**（详见下方"prompt v2 内容草案"）
    3. **3 个 negative examples**（首次引入）
    4. **Extraction Rules section**（首次引入，semantic_query 与 metadata 边界）
    5. **Constraints section**（强化 v1 的约束，加 3 条新约束）
  - 默认 `prompt_version` 从 `2026-05-03-v1` 切到 `2026-05-05-v2`：改 `backend/app/config.py:34` 的 default
  - snapshot 测试：用 `hashlib.sha256(prompt_bytes).hexdigest()` 锁 v2 文件内容；改 prompt 必须重 bump version
- 实现步骤：
  - [ ] 写 v2 prompt 文件（按下方草案）
  - [ ] 改 `config.py` 默认版本号
  - [ ] 写新 snapshot test 锁 v2 hash
  - [ ] 跑 `python -m unittest tests.test_query_parser -v`，确认 v2 文件可加载且 hash 锁定
  - [ ] commit：`fix(query-parser): rewrite prompt v2 with calibrated confidence and negative examples`

##### prompt v2 内容草案（完整可粘贴）

```markdown
You are a structured query parser. Output ONLY valid JSON matching the provided schema. Do NOT include markdown formatting, code fences, or any text outside the JSON object.

## Output Schema

```json
{
  "semantic_query": "the core question with metadata constraints stripped",
  "query_type": "single | multi_intent",
  "fields": {
    "date": {"value": {"from": "YYYY-MM-DD or null", "to": "YYYY-MM-DD or null"}, "confidence": 0.0} | null,
    "note_type": {"value": ["daily_note | summary_note | generic_note"], "confidence": 0.0} | null,
    "tags": {"value": ["tag1"], "match_mode": "all | any", "confidence": 0.0} | null
  },
  "expansion_queries": [
    {"kind": "paraphrase | sub_question", "text": "reformulated query", "focus": "specific focus or null", "confidence": 0.0}
  ],
  "overall_confidence": 0.0
}
```

## Extraction Rules

1. **`semantic_query` rule**：保留 query 中除"明确 metadata 约束"以外的所有内容。
   - "明确 metadata 约束" 指：具体日期短语（"2023-06-05"、"上周"）、明确的 note 类型词（"daily note / 日记 / 日报"）、显式 tag 标记（`#tag`）
   - 其余所有内容（包括"总结"、"复盘"、"工作任务"、"v6.4.0 迭代"等领域词）必须**保留在 semantic_query 中**
   - 如果 query 没有 metadata 约束，semantic_query = 原 query 不删词

2. **`note_type` 抽取规则**：仅当 query 显式使用以下词时抽取：
   - "daily note / 日报 / 日记 / 每日笔记" → `daily_note`（confidence ≥ 0.85）
   - "周报 / weekly summary / summary note / 总结报告" → `summary_note`（confidence ≥ 0.85）
   - **不要**从 "总结 / 复盘 / 迭代 / 记录 / 文档 / 笔记" 等通用词抽 note_type（这些是语义关键词）

3. **`tags` 抽取规则**：仅当 query 中出现 `#tag` 显式标记或明确的 "标签 X" 表述时抽取。**不要**把 query 中的领域名词、术语、动词当作 tag。tag 必须是用户在 YAML frontmatter 中真实写过的标签。

4. **`date` 抽取规则**：
   - 单天精确日期 → `from = to = YYYY-MM-DD`（confidence ≥ 0.9）
   - 模糊时间词（"上周"、"最近"、"比较新"）→ `from / to` 范围（confidence ≤ 0.5）
   - 范围日期 → `from / to` 端点

5. **`query_type` 抽取规则**：
   - `multi_intent` 当 query 同时问 ≥ 2 个**互不依赖**的子问题（"比较 A 和 B 在 X 与 Y 上的差别"）
   - 否则 `single`
   - **`multi_intent` 不影响 overall_confidence**（多意图问题可以非常清晰）

6. **`overall_confidence` 校准**：
   - 高（≥ 0.85）：query 表达清楚、没有歧义
   - 中（0.5–0.85）：query 部分清晰，部分需要扩写
   - 低（< 0.5）：query 含糊、需要 paraphrase 才能 retrieval

7. **`expansion_queries` 触发规则**：
   - `overall_confidence < 0.5` → 提供 2–3 个 paraphrase
   - `query_type == "multi_intent"` → 提供 2–4 个 sub_question（每个 sub_question 聚焦一个子意图）
   - 其他情况 expansion_queries = `[]`

## Positive Examples

### Example 1 — 高置信全字段（中文）

User query: 上周写的关于 RAG 的 daily note

Output:
```json
{
  "semantic_query": "RAG",
  "query_type": "single",
  "fields": {
    "date": {"value": {"from": "2026-04-27", "to": "2026-05-03"}, "confidence": 0.95},
    "note_type": {"value": ["daily_note"], "confidence": 0.95},
    "tags": null
  },
  "expansion_queries": [],
  "overall_confidence": 0.95
}
```

### Example 2 — 低置信含糊 query

User query: 最近那个事情

Output:
```json
{
  "semantic_query": "最近那个事情",
  "query_type": "single",
  "fields": {
    "date": null,
    "note_type": null,
    "tags": null
  },
  "expansion_queries": [
    {"kind": "paraphrase", "text": "最近发生的重要事情", "focus": null, "confidence": 0.3},
    {"kind": "paraphrase", "text": "近期的事件和变化", "focus": null, "confidence": 0.3}
  ],
  "overall_confidence": 0.2
}
```

### Example 3 — 多意图（保持高 overall）

User query: 比较 RAG 和 fine-tuning 在成本和准确率上的差别

Output:
```json
{
  "semantic_query": "比较 RAG 和 fine-tuning 在成本和准确率上的差别",
  "query_type": "multi_intent",
  "fields": {
    "date": null,
    "note_type": null,
    "tags": null
  },
  "expansion_queries": [
    {"kind": "sub_question", "text": "RAG 的成本如何", "focus": "RAG 成本", "confidence": 0.85},
    {"kind": "sub_question", "text": "RAG 的准确率如何", "focus": "RAG 准确率", "confidence": 0.85},
    {"kind": "sub_question", "text": "fine-tuning 的成本如何", "focus": "fine-tuning 成本", "confidence": 0.85},
    {"kind": "sub_question", "text": "fine-tuning 的准确率如何", "focus": "fine-tuning 准确率", "confidence": 0.85}
  ],
  "overall_confidence": 0.9
}
```

### Example 4 — 模糊时间 + 弱 note_type 信号（fuzzy 区间）

User query: 比较新的 summary 类笔记里关于 LangGraph 的内容

Output:
```json
{
  "semantic_query": "LangGraph 的内容",
  "query_type": "single",
  "fields": {
    "date": {"value": {"from": "2026-04-04", "to": null}, "confidence": 0.4},
    "note_type": {"value": ["summary_note"], "confidence": 0.5},
    "tags": null
  },
  "expansion_queries": [],
  "overall_confidence": 0.7
}
```

### Example 5 — 纯语义无 metadata

User query: what is vector embedding

Output:
```json
{
  "semantic_query": "what is vector embedding",
  "query_type": "single",
  "fields": {
    "date": null,
    "note_type": null,
    "tags": null
  },
  "expansion_queries": [],
  "overall_confidence": 0.95
}
```

## Negative Examples（不要这样做）

### Negative Example 1 — "总结"是语义关键词，不是 note_type

User query: 2023-10-18 的总结里，复盘会给了什么提醒？

❌ WRONG output（v1 实际行为，造成 -0.39 Recall）：
```json
{
  "semantic_query": "复盘会给了什么提醒",
  "fields": {
    "date": {"value": {"from": "2023-10-18", "to": "2023-10-18"}, "confidence": 0.95},
    "note_type": {"value": ["summary_note"], "confidence": 0.95}
  }
}
```

✅ CORRECT output：
```json
{
  "semantic_query": "总结里复盘会给了什么提醒",
  "query_type": "single",
  "fields": {
    "date": {"value": {"from": "2023-10-18", "to": "2023-10-18"}, "confidence": 0.95},
    "note_type": null,
    "tags": null
  },
  "expansion_queries": [],
  "overall_confidence": 0.9
}
```

理由："总结" 是 query 的核心语义内容，必须保留在 semantic_query 中，不能转化为 note_type 硬过滤。note_type 只有在 query 显式说 "daily note" / "日报" / "周报" 等才能抽。

### Negative Example 2 — query 关键词不是 tag

User query: 2023-06-05 的工作任务里有哪些还没完成的事项？

❌ WRONG output：
```json
{
  "semantic_query": "还没完成的事项",
  "fields": {
    "tags": {"value": ["工作任务"], "match_mode": "all", "confidence": 0.9}
  }
}
```

✅ CORRECT output：
```json
{
  "semantic_query": "工作任务里有哪些还没完成的事项",
  "query_type": "single",
  "fields": {
    "date": {"value": {"from": "2023-06-05", "to": "2023-06-05"}, "confidence": 0.95},
    "note_type": null,
    "tags": null
  },
  "expansion_queries": [],
  "overall_confidence": 0.9
}
```

理由："工作任务" 是 query 的领域名词，是 retrieval 命中关键，必须保留在 semantic_query；tag 只有在 query 显式用 `#工作任务` 或 "标签为工作任务" 时才能抽。

### Negative Example 3 — "迭代"不是 note_type

User query: v6.3.0 迭代总结里提到的过程特征有哪些？

❌ WRONG output：
```json
{
  "semantic_query": "过程特征",
  "fields": {
    "note_type": {"value": ["summary_note"], "confidence": 0.7}
  }
}
```

✅ CORRECT output：
```json
{
  "semantic_query": "v6.3.0 迭代总结里提到的过程特征",
  "query_type": "single",
  "fields": {
    "date": null,
    "note_type": null,
    "tags": null
  },
  "expansion_queries": [],
  "overall_confidence": 0.85
}
```

理由："v6.3.0 迭代总结" 是版本号 + 业务术语，retrieval 主要靠 FTS / vector 命中文件名或 heading；不要硬过滤 note_type。

## Constraints

- `note_type` 的 value 只能从 `["daily_note", "summary_note", "generic_note"]` 中取
- `query_type` 只能是 `"single"` 或 `"multi_intent"`
- `expansion_queries[].kind` 只能是 `"paraphrase"` 或 `"sub_question"`
- 所有 confidence 必须是 `0.0–1.0` 浮点数
- `date.value.from` 与 `date.value.to` 必须是 `YYYY-MM-DD` 格式或 `null`
- `semantic_query` 必须非空且不删除领域关键词（即使日期/类型已抽到 fields）
- 当 query 没有显式 metadata 约束时，**所有 fields 设为 null** 而不是低置信度抽取
- 严格禁止把 query 关键词当 tag（除非显式 `#tag` 标记）
- 严格禁止把语义类型词（"总结"、"复盘"、"迭代"）当 note_type
```

##### 关于 example 3 的设计原则（不要降 overall_confidence）

`multi_intent` 触发 `sub_question` 不依赖 overall_confidence。spec §5.2 规定：
- `overall < multi_query_threshold` → paraphrase
- `query_type == "multi_intent"` → sub_question

两者**独立触发**。multi_intent example 必须保持 `overall ≥ 0.85`，否则 LLM 学到"多意图等于不自信"，破坏 query_type 信号。

#### TDD-20：删除 `_normalize_llm_output` 中的 dead `hard_filters.date` + 低 overall 时清空 fuzzy_descriptors

- 目标：解决 M5（dead data 误导诊断）+ N13（低 overall 时 fuzzy boost 仍生效）
- 测试位置：`backend/tests/test_query_parser.py`（扩展）
- 行为：
  - 修改 `query_parser.py:147-164` `_normalize_llm_output`：删除 `hard_date / hard_filters` 写入逻辑，强制 `hard_filters: dict[str, object] = {}`（始终空）；router 完全决定硬过滤
  - 修改 `query_parser.py:443-452` `QueryRouter.route`：当 `overall_low=True` 时，**同时清空** `fuzzy_descriptors`（不只是丢硬过滤）
- 实现步骤：
  - [ ] 写测试：
    - `test_normalize_output_never_seeds_hard_filters`：传入 LLM raw 含 `fields.date.value`，断言 normalized `hard_filters={"date": None, ...}`
    - `test_router_low_overall_clears_fuzzy_descriptors`：低 overall 输入，断言 `plan.fuzzy_descriptors == []` 且 `plan.hard_filter_clauses` 全空
  - [ ] 跑 fail
  - [ ] 修改 `_normalize_llm_output` 删除 line 153-164
  - [ ] 修改 `QueryRouter.route` 在 `overall_low=True` 路径不再 append fuzzy_descriptors
  - [ ] 跑 pass
  - [ ] commit：`fix(query-parser): drop dead hard_filters seed and clear fuzzy on low overall`

#### TDD-21：date hard filter SQL 用 `substr(updated_at, 1, 10)` 截前 10 字符

- 目标：解决 M6（字符串比较类型不匹配）
- 测试位置：`backend/tests/test_query_parser.py`（`_compile_hard_filter_clauses` 块）+ `backend/tests/test_retrieval_fts.py` 集成
- 行为：
  - `query_parser.py:346` 改：
    ```python
    date_field = "COALESCE(note.daily_note_date, substr(note.updated_at, 1, 10))"
    ```
  - 这样 daily 笔记走 daily_note_date（10 chars），非 daily 笔记走 substr(updated_at, 1, 10)（也 10 chars），两端都是 'YYYY-MM-DD' 格式，字符串比较正确。
- 实现步骤：
  - [ ] 写测试 `test_compile_hard_filter_date_uses_substr_for_updated_at`：mock SQL fragment 包含 `substr(note.updated_at, 1, 10)`
  - [ ] 写集成测试 `test_fts_date_filter_matches_non_daily_note_in_range`：插入一条 `daily_note_date=NULL, updated_at='2023-06-05 14:32:11'` 笔记，单天日期范围 `[2023-06-05, 2023-06-05]` 应命中
  - [ ] 跑 fail
  - [ ] 改 `_compile_hard_filter_clauses` 一行
  - [ ] 跑 pass
  - [ ] commit：`fix(query-parser): truncate updated_at to date before hard filter range compare`

#### TDD-22：`RetrievalSearchResponse.query_parser_failure_reason` + 标准化 `_search_with_parser` response

- 目标：解决 C4（failed silent）+ M7（response 缺诊断字段）
- 测试位置：`backend/tests/test_retrieval_strategy_adapter.py`（扩展）
- 行为：
  - `contracts/workflow.py:RetrievalSearchResponse` 新增 `query_parser_failure_reason: str | None = None`（默认 None）
  - `strategy.py:198-213` 改：

    ```python
    except QueryParserError as e:
        response = _dispatch_retrieval(...)
        return response.model_copy(update={
            "query_parser_status": "failed",
            "query_parser_failure_reason": str(e)[:200],
        })
    ```

  - `strategy.py:_search_with_parser` 改：用 primary query 的 `_dispatch_retrieval` response 作为 base，model_copy 加 parser 字段：

    ```python
    primary_response = _dispatch_retrieval(connection, plan.primary_query, ..., limit=per_query_top_k, hard_filters=plan.hard_filter_clauses, chunking_strategy=chunking_strategy)
    
    # 仍然为剩余 sub_queries 跑 dispatch；但 base response 用 primary_response
    per_query_candidates = [primary_response.candidates]
    for q in plan.sub_queries:
        resp = _dispatch_retrieval(...)
        per_query_candidates.append(resp.candidates)
    
    fused = fuse_multi_query(per_query_candidates, plan)
    boosted = apply_fuzzy_boost(fused, plan.fuzzy_descriptors)
    truncated = boosted[:limit]
    tagged = [c.model_copy(update={"chunking_strategy": chunking_strategy.value, "rank": rank}) for rank, c in enumerate(truncated, start=1)]
    
    return primary_response.model_copy(update={
        "candidates": tagged,
        "structured_query": structured,
        "routing_decisions": _build_routing_decisions(plan),
        "query_parser_status": "ok",
        "query_parser_latency_ms": latency_ms,
    })
    ```

- 实现步骤：
  - [ ] 写测试 `test_failed_response_carries_failure_reason`：mock parser raise `QueryParserError("json decode failed")`，断言 response.query_parser_status="failed" 且 query_parser_failure_reason="json decode failed"
  - [ ] 写测试 `test_parser_on_response_preserves_strategy_diagnostics`：mock parser 返回 trivial structured_query，断言 response 含 `effective_strategy_config / chunking_strategy / vector_branch_status` 字段
  - [ ] 跑 fail
  - [ ] 改 contracts + strategy.py
  - [ ] 跑 pass
  - [ ] commit：`fix(query-parser): propagate parser failure reason and standardize response shape`

#### TDD-23：multi-query trigger 加 OR 条件（LLM 显式给 paraphrase 也触发）

- 目标：解决 C3（multi-query 0/38 触发）
- 测试位置：`backend/tests/test_query_parser.py`（QueryRouter 块）
- 行为：
  - `query_parser.py:472-484` `QueryRouter.route` 改：

    ```python
    has_paraphrase_trigger = (
        overall_low
        or any(eq.kind == "paraphrase" for eq in structured.expansion_queries)
    )
    has_sub_question_trigger = structured.query_type == "multi_intent"
    ```

  - 不改 `multi_query_threshold` 默认值（保持 0.5）
  - 触发后仍受 `paraphrase_n` 与 `sub_question_max_n` 上限节流
- 实现步骤：
  - [ ] 写测试 `test_paraphrase_trigger_fires_when_llm_emits_paraphrase_with_high_overall`：overall=0.9 + expansion_queries 含 1 个 paraphrase → multi_query_kind="paraphrase"
  - [ ] 写测试 `test_paraphrase_trigger_fires_on_low_overall_without_llm_paraphrase`（既有行为不回归）
  - [ ] 跑 fail
  - [ ] 改 router 一行
  - [ ] 跑 pass
  - [ ] commit：`fix(query-parser): trigger paraphrase fusion when llm emits expansion queries`

### P0 验收 gate：5-case smoke A/B

#### TDD-24：5-case smoke retrieval A/B（决策门）

- 目标：在跑 38-case 前快速验证 P0 修复有效，避免一头扎进大跑
- 测试位置：手动运行（不入 unittest）
- case 选择：从 50-case dataset 中挑 5 个覆盖典型场景：
  - 1 个 `single_hop` + date 约束（如 ask_case_001）
  - 1 个 `metadata_filter`（如 ask_case_007）
  - 1 个 `multi_hop`（如 ask_case_032）
  - 1 个 `single_hop` + 模糊时间（如 v6.x 类）
  - 1 个 `abstain_or_no_hit`
- 步骤：
  - [ ] 进 worktree、source `.env`
  - [ ] 在 backend 跑：

    ```bash
    cd backend
    set -a && . ./.env && set +a
    cd ..
    /Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/.conda/knowledge-steward/bin/python -m eval.benchmark.run_retrieval_benchmark \
      --chunking-strategy v2_section_chunk \
      --compare-query-parser \
      --case-limit 5
    ```

  - [ ] 检查 artifact：
    - `parser_on hybrid_rrf Recall@10 ≥ parser_off`（不能继续负向）
    - `multi_query_trigger_rate` 至少有 1 case 触发 paraphrase 或 sub_question（C3 修复证据）
    - `applied_fuzzy_boost_dimensions` 非空（C1 修复证据）
    - `query_parser_status="failed"` 数量 < 2（C4 间接证据）
  - [ ] **决策**：
    - 5/5 通过 → 进 TDD-25
    - 任一不通过 → 回到 TDD-19 调 prompt（看 LLM 实际输出哪里仍出错）
  - [ ] **不 commit**（artifact 不入 git）

### P1：可比性与公平性

#### TDD-25：候选池基数对齐（公平 A/B）

- 目标：解决 M8（parser_on 100 unique vs parser_off 20 unique 的不公平）
- 决策方向：**不改 `_search_with_parser`**（parser_on 池子保持 50），而是给 retrieval benchmark 加显式 `--branch-pool-size` 参数，让 parser_off 与 parser_on 都用同一池子
- 测试位置：`backend/tests/test_ask_retrieval_cli.py`（扩展）
- 行为：
  - `eval/benchmark/run_retrieval_benchmark.py` 加 flag `--branch-pool-size INT`（default `None`，None 时不改 baseline 行为）
  - 当显式给定时，把它透传到 `RetrievalSearchRequest`（或者 benchmark runner 内部 hard-code `limit=branch_pool_size`，最后再客户端截到 metric 用的 K=10）
  - **简化方向**（推荐）：benchmark CLI 加 `--branch-pool-size 50` 时，调 retrieval 的 `limit=50`，metric 仍按 K=5/10 计算（因为 metric 看 retrieved 列表的前 K 项，更大池只是先期更广）
- 实现步骤：
  - [ ] 写 CLI flag 解析测试 + flag 透传到 `_dispatch_retrieval(limit=...)` 测试
  - [ ] 跑 fail
  - [ ] 改 CLI + runner
  - [ ] 跑 pass
  - [ ] commit：`feat(query-parser): add --branch-pool-size to align parser-off and parser-on candidate pools`

### P2：鲁棒性（一锅端 commit）

#### TDD-26：P2 杂项修复合一（5 条小改动）

- 测试位置：相关既有测试文件扩展
- 行为：
  - **N9 Settings env reload**：`config.py` 把 `os.getenv` 默认值改为 `field(default_factory=lambda: os.getenv(...))`
    - 验收：`importlib.reload(app.config)` 后改 env 能反映；`Settings()` 构造时取 fresh env
    - 注意：`@lru_cache` 仍 cache 了一次 `Settings()`；测试要 `app.config.get_settings.cache_clear()` 才能拿到 fresh
  - **N10 Mock 队列空**：`query_parser_provider.py:80` 改 `raise QueryParserError("mock queue exhausted")`，与正常 provider 失败接口对齐
  - **N11 probe docstring**：删除 "Uses a 1-second timeout" 措辞，改为 "Uses the configured timeout"
  - **N12 boost 不可变**：`query_parser.py:550-564` 改用 `model_copy(update={...})` 替代直接 mutate；matched_signals 用列表拼接而非 `.append()`
- 实现步骤：
  - [ ] 写 5 个对应测试（每个一行）
  - [ ] 跑 fail
  - [ ] 5 处一并改
  - [ ] 跑 pass
  - [ ] commit：`fix(query-parser): minor robustness fixes (env reload, mock error class, immutable boost, docstring)`

### 验收：完整 A/B + handoff

#### TDD-27：38-case retrieval A/B（必跑）

- 步骤：
  - [ ] 在 worktree source env
  - [ ] 跑：

    ```bash
    /Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/.conda/knowledge-steward/bin/python -m eval.benchmark.run_retrieval_benchmark \
      --chunking-strategy v2_section_chunk \
      --compare-query-parser \
      --branch-pool-size 50
    ```

  - [ ] artifact 落 `eval/results/task-076-query-parser-ab-fixed-YYYYMMDD-deepseek-v4-flash.json`
  - [ ] 检查指标：
    - `parser_on hybrid_rrf Recall@10` 对 baseline 的 delta（理想 ≥ 0；可接受范围 ≥ −0.02）
    - `multi_query_trigger_rate` 分布（期望 paraphrase + sub_question 至少触发 ≥ 5/38）
    - `hard_filter_usage_rate` 分布（期望比 v1 显著下降，note_type 误判 < 5/38）
    - `query_parser_status="failed"` 数量（期望 < 5/38）
  - [ ] 写一份简要报告（贴到 SESSION_LOG）

#### TDD-28（可选）：50-case answer A/B

- 仅当 TDD-27 retrieval delta ≥ 0 时才跑（避免在已知 retrieval 退化时浪费 judge cost）
- 步骤：
  - [ ] 跑：

    ```bash
    /Users/qi/PycharmProjects/Obsidian-Knowledge-Steward/.conda/knowledge-steward/bin/python -m eval.benchmark.run_answer_benchmark \
      --chunking-strategy v2_section_chunk \
      --variant hybrid \
      --compare-query-parser
    ```

  - [ ] artifact 落 `eval/results/task-076-query-parser-answer-ab-fixed-YYYYMMDD-deepseek-judge.json`
  - [ ] 检查 `judge_correctness_by_multi_query_kind` 分布（看 sub_question 是否对 multi_hop case 有 lift）

### 收尾

#### TDD-29：SESSION_LOG handoff 与治理 docs 更新

- 步骤：
  - [ ] 在 main 分支（不在 worktree）写 `SES-20260505-XX` 收口 entry 到 `docs/SESSION_LOG.md`，至少包含：
    - 12 个交接字段
    - 修复列表（C1–C4、M5–M8、N9–N13）
    - retrieval A/B before/after delta
    - answer A/B 是否跑、结果
    - 残留风险与已知不足（如 prompt v2 仍可能在某些 query 上误抽）
  - [ ] 更新 `docs/CURRENT_STATE.md`：
    - "默认下一任务" 切回 `TASK-075` 或保持 TASK-076 P3（取决于 A/B 结果）
    - 在 "最近完成" 加 TASK-076 fix 行
    - 当前风险更新（去掉已修复项）
  - [ ] 更新 `docs/TASK_QUEUE.md`：
    - TASK-076 status 改 `completed`
    - 在 acceptance 实跑结果回填 fixed A/B 数字
  - [ ] 更新 `docs/superpowers/specs/2026-05-03-task-076-query-parser-design.md`：
    - 在 spec 末尾加一节 `## 14. SES-20260505-01 Post-Implementation Findings`，记录原 spec 设计假设与实际 LLM 行为的偏差，以及 prompt v2 的修正方向
  - [ ] 不修改 spec §4.6 的 schema description（保持向后引用）；改默认 prompt_version 即可
  - [ ] commit：`docs: close ses-20260505-01 task 076 follow-up fixes with retrieval ab artifact`

---

## 收尾步骤

1. `git status` 在 worktree 与 main 都干净
2. `git log --oneline` 检查 commit 链：每个 TDD 一个 commit，无 squash
3. 决定：保留 worktree（继续未来 P3 优化）or 合并 main + 删 worktree
4. 不自动启动 TASK-075；按用户决策再开新会话

---

## Risk Register

| ID | 风险 | 触发条件 | 缓解 |
|---|---|---|---|
| R1 | prompt v2 仍诱导 LLM 过自信 | LLM 跨模型行为偏差 | TDD-24 5-case smoke 提前发现；如 smoke 不过回到 TDD-19 调 prompt |
| R2 | substr(updated_at, 1, 10) 在某些 SQLite 版本 NULL 处理不同 | 边缘 sqlite 版本 | 测试覆盖 daily_note_date NULL + updated_at NULL 的双 NULL 边界 case |
| R3 | multi-query OR 触发让所有 case 都 fan-out 4×，benchmark 时间翻倍 | LLM 习惯性给 paraphrase | TDD-19 prompt rule 7 明确"非低 overall 不主动给 paraphrase"，监控 `multi_query_trigger_rate` |
| R4 | 修复后仍达不到 baseline | C1–C4 之外有未识别 bug | TDD-27 失败时回头看 12 个 failed_reason 分布 + 跑 5 case 详细 trace |
| R5 | answer benchmark 与 retrieval 结论不一致 | 装配层 / answer prompt 与 parser 交互 | TDD-28 改可选；不强行追求 answer A/B 也正向 |

---

## 预期产出

- ~9 个 commit（TDD-19 ~ TDD-26 + TDD-29，TDD-27/28 不入 git）
- 2 个 artifact：retrieval A/B + 可选 answer A/B
- 1 份 SESSION_LOG handoff
- 治理 docs 同步更新

预期 retrieval Recall@10 区间：
- **乐观**：parser_on ≈ 0.97（持平 baseline）+ multi_hop case 轻微 lift
- **中性**：parser_on ≈ 0.93–0.95（接近持平）
- **悲观**：仍 < 0.90 → 必有未识别 bug，需要 C5 调查

无论结果，本 plan 完成后**不切换默认开关**——`KS_QUERY_PARSER_ENABLED=false` 仍为 v1 默认。
