"""线上分析一篇新笔记（W6b）：同步线上索引 → 召回 → 方案 B（有生效的规范时是 B+）判断 → 查证（E3b2）
→ 编译成提案 → 存进产品库。

照着离线回放 `eval/relations/build_pairs.py::build_pairs_v2` + `eval/relations/run_judges.py` 写，去掉
`checkout`、谱系和抽样；判断的输入用同一份代码造（`app.relations.live_inputs`），判断用同一个
`BJudge`、同一份提示词，召回用同一组常量（规则 1）。规则编号指 W6b 卡“任务方案与取舍”第 2 节。

线上数据目录（`Settings.relation_live_dir`，默认 `data/runtime/relation/`）的布局：

    index.sqlite3            章节索引（`snapshot.sync_index` 建，只在这里，规则 5）
    embed_cache.sqlite3      向量缓存
    judge_cache.sqlite3      判断缓存和每篇笔记第一次见到时的入库时间（E4a，`app.relations.judge_cache`；删掉只是多花钱）
    guide/guide.json         生效的知识库规范（E3b0 的 `vault_guide.sh approve` 写；这里只读）
    runs/<job_id>/ledger.jsonl   这次分析的每一次模型调用（规则 2；含查证的每一步；E4b1 接着做的任务接着往后追加）
    runs/<job_id>/traces.jsonl   方案 B 每次调用的完整消息和回复（含原文，规则 6）
    runs/<job_id>/trajectories.jsonl   查证的每一对的过程，一行一对（含原文，E3b2）
    shared/newnote-parse/    解析新笔记时的临时文件，解析完就删（见下）

几处要先知道的：
- `candidates.parse_new_note_stable`（`recall_sections` 里也调它）把新笔记写到
  `relation_paths.shared_dir()/newnote-parse/` 下再解析，`shared_dir()` 跟着环境变量 `KS_REPLAY_DIR`，
  默认是 `data/private/replay/shared`（回放的冻结数据旁边）。线上分析期间把 `KS_REPLAY_DIR` 临时指到
  线上数据目录，这份临时文件就落在 `shared/newnote-parse/` 下（规则 6），结束后还原。改环境变量是进程级的，
  所以整次分析拿一把进程内的锁：同一进程里同时只跑一次分析（同一个索引库本来也不能两边同时同步）。
- `deps` 换掉的是配置的来源（环境变量）、价格表和提案号；真正的网络调用仍然只走 `llm.chat` 和
  `CachedEmbedder`（规则 2）。测试里不联网的做法和 relation 现有测试一样：用 `mock.patch` 换掉
  `app.relations.snapshot.embed_texts` 和 `app.relations.llm.urllib_request.urlopen`，两个入口照常记账。
- 异常里不放笔记内容：`AnalyzeRejected` / `AnalyzeFailed` 的消息只有原因短名和阶段名。`AnalyzeFailed`
  链着原始异常（`__cause__`），原始异常的消息可能带原文，调用方不要把它写进日志或返回给界面。
- 方案 B 的输入里两篇笔记都带“入库时间”（`NoteVersion.first_add_time`）。回放里这是笔记第一次进库的时间；
  线上取文件的创建时间（`st_birthtime`，macOS 有），平台不给时才退回修改时间（`first_add_time_of`，
  W6b 卡 2.5 第 1 条）。修改时间会被任何一次编辑刷新，包括批准后写进去的标记，不能用来比谁新谁旧。
  E4a：判断缓存开着时，这个值再过一下缓存文件里的另一张表（路径 → 第一次见到时取到的入库时间，
  `JudgeCache.first_seen`）：以前见过的路径用记下的值，没见过的记下这次的值；新笔记和候选笔记都这样，改名算新笔记。
  这样在没有创建时间的平台上，笔记被改过之后请求里的入库时间也不变。开关关着时照旧直接用 `first_add_time_of`。
- 互链的四条规则（W11，`app.writeback.link_rules`）在去重之后、编译之前：被规则去掉的互链不建条目，
  只在计数里记一笔（`links_*`）。门槛来自 `KS_RELATION_LINK_MIN_CONFIDENCE`（空着是 0.6）。
  P4“同一篇旧笔记只留一条”也看以前的提案：这次被去重拦下的互链（这两篇之间已经提过一条互链，待审、批准过、
  写进去、拒绝过都算，而且那两节没变）所在的旧笔记，这次的互链一条都不留（`_proposed_link_old_notes`）。
- 互链取舍（W13，`app.writeback.link_select`）：`_compile` 分两遍。第一遍（E4a 起挪到去重之前，不读库）：全部判出来的
  章节对过一遍四条规则（不看已有提案：`occupied_old_notes` 为空，不记计数），留下的互链整篇一次交给强模型挑，
  所以取舍的请求只由这次的判断决定，和库里已有的提案无关；被去重拦下的互链也会被多问一句，换来的是同样的笔记
  得到同样的请求。第二遍和以前一样在 `BEGIN IMMEDIATE` 里去重、过规则（带 `occupied_old_notes`，计数按这一遍记），
  再按去重指纹套用取舍的结论：留下的条目 `reason` 换成“方向前缀 + 点过去得到什么”的一句话，没留的不建条目、
  记进 `links_not_selected`。第二遍留下的互链都是第一遍问过的（去重只会让候选变少：被去重拦下的互链所在的旧笔记
  整篇被 P4 去掉，其余旧笔记的候选和第一遍相同、P4 选出的也相同）；万一有没有结论的，同样不建条目、记进
  `links_not_selected`。取舍失败（请求失败、两次回复都不合格、任何异常）时全部照规则版
  留下、`links_select_failed = 1`，不让分析失败。合并、取代、不动的章节对不受取舍的任何影响。开关
  `KS_RELATION_LINK_SELECT`（默认开，`off` 时和 W13 之前完全一样）。取舍算在 `compiling` 阶段里，它的每次
  请求都进这次分析的账本（`prompt_version` 是实际用的提示词版本），轨迹进 `traces.jsonl`。取舍那一次调用带不带思考
  由 `KS_RELATION_LINK_SELECT_THINKING` 管（E3a：`on` 带思考，请求和以前相同，提示词 `link_select_v1`；`off` 只给
  这一次调用关掉思考，提示词换成 `link_select_v2`（E3c），判断的调用不受影响；空着时取
  `DEFAULT_LINK_SELECT_THINKING`，现在是带思考；别的值在入口检查里拒绝）。
- 判断（E2）：各章节（新笔记的每个新章节一组）用线程池同时交给判断器，同时在跑的上限是
  `KS_RELATION_JUDGE_CONCURRENCY`（默认 20，即每篇章节数的上限；1 就是一节一节判）；结果按分组原来的顺序收，
  后面的一切（单 L3 规则、编译、条目顺序）和一节一节判时相同。每次模型调用有墙钟截止时间
  `KS_RELATION_CALL_DEADLINE_S`（默认 110 秒，互链取舍那次调用、查证的每一步也用它），判断阶段有每篇预算
  `KS_RELATION_NOTE_BUDGET_S`（默认 220 秒，从进入 judging 算起，到点不再发新请求；不管查证）；两个都可以写 `off`。
  某一节没判成（请求失败、超时、预算用完、两次回复都读不了）只记进 `judge_failed_sections`、不出条目，其余照常；
  判过的节全部因为请求失败没判成（一个成功的都没有）时才整次失败（`judging` / `chat_unavailable`）。
- 初判（E3b2）：每次分析开头读一次生效的规范（`guide.live.load_active_guide`）。有就用 B+
  （`BJudge(system="Bplus", guide=…, prompt_version=GUIDE_PROMPT_VERSION)`，系统消息末尾接规范的渲染文本），没有就用
  B（`PROMPT_VERSION`）；规范文件坏了整次拒绝（`invalid_guide`），不悄悄退回不带规范的判断。初判那一次调用关掉思考
  （`JUDGE_THINKING`）；查证和互链取舍用的是没关思考的那份调用配置。结果里的 `prompt_version` 是实际用的那个。
- 查证（E3b2，开关 `KS_RELATION_VERIFY`，默认开）：判断全部回来、过完单 L3 规则之后，`verify.should_escalate`
  （默认门槛）挑出要查的对；有至少一对时进入 `verifying` 阶段，没有就直接去 `compiling`。每一对交给同一个
  `Verifier("C", 规范或空规范, vault=LiveVault(库目录, 排除目录, hidden_paths=[这篇笔记]), guarded=True,
  pair_deadline_s=KS_RELATION_VERIFY_DEADLINE_S)`（默认 90 秒，可以写 `off`），上游的请求格式照初判的；几对同时查，
  并发上限同判断（`KS_RELATION_JUDGE_CONCURRENCY`）。每一对用查证的判断换掉初判，全部查完再过一遍单 L3 规则。
  没交结果、到点、模型服务不可用都走查证器自己的规则（合并或取代退成互链、标 `verify_incomplete`），查证里意外的异常
  也按“没交结果”处理：查证不让这次分析失败。查证交回的证据按出处归边（`item_evidence_from_verifier`）。
- 判断缓存（E4a，`app.relations.judge_cache`，开关 `KS_RELATION_JUDGE_CACHE`：空着或 on 是开，off 是关，不分大小写，
  别的值在入口检查里拒绝）：开着时每次分析打开 `judge_cache.sqlite3`，交给初判、查证（两个 `RunContext`）和互链取舍，
  分析结束（含失败）时关掉。每一次模型调用先按完整请求的哈希查缓存，命中就不发请求（账本照样记一行，零 token、带
  `cache_hit`）；被调用方采用了的回复才写进去。`analyze_note(cache_not_before=…)` 原样传到每一次调用：这一刻之前写进
  缓存的回复不算数，这次分析自己新写的仍然算数（“重新分析”用它）。`chat_cache_hits` 是这次账本里命中的对话行数，
  `usage.chat.calls` 只数真的发出去的请求。缓存出任何错都当成没命中、没写成，不让分析失败。
- 小模型分流（M4d，`app.relations.small_model_scorer`，开关 `KS_RELATION_SMALL_MODEL`：空着或 off 是关（默认），on 是开，
  不分大小写，别的值在入口检查里拒绝；关着时另外三个变量不读，一切和 M4d 之前逐字相同）：开着时在判断阶段、发初判之前，
  把这篇笔记全部章节对的文字（和评测同一个文字模板 `app.relations.small_model.pair_texts`）交给本地小模型打分，按
  `<模型目录>/routing.json` 里这种接法的温度和阈值分流：一个新章节的候选全部接住，这几对就用小模型的结论（系统 `D`、
  标记 `small_model`，关系只会是不动或互链，把握是校准后的概率），这一节不发初判；其余的新章节照旧发初判，请求和不分流时
  相同。小模型接住的对是定论，不送查证（评测就是这样算接走的章节的；`_verify` 跳过带 `small_model` 标记的判断）；其余
  的单 L3 规则、强模型判的对的查证、互链规则和取舍、编译都不改。交给强模型的节全部因为请求本身失败没判成时照旧整次失败
  （`judging` / `chat_unavailable`），不管小模型接走了几节；小模型接走了全部的节（没有交给强模型的）时不失败。小模型接住的
  互链没有理由：取舍成功时用取舍写的那一句（和以前一样），取舍关着或失败时是固定的一句 `SMALL_MODEL_LINK_REASON`；
  不动的条目同样是固定的一句 `SMALL_MODEL_NONE_REASON`。模型目录 `KS_RELATION_SMALL_MODEL_DIR`，接法
  `KS_RELATION_SMALL_MODEL_RULE`（`none_link` 不动和互链都接，默认；`none_only` 只接不动），空闲释放
  `KS_RELATION_SMALL_MODEL_IDLE_S`（秒，默认 300），本地打分的时限 `small_model_scorer.DEFAULT_SCORE_LIMIT_S`。
  没装依赖、没有模型目录、参数文件缺 / 读不了 / 对不上、加载失败、打分出错或内存不够、到时限还没打完（时限在每一批
  之前查，打完了的分数不作废）：这一篇全部交给强模型，原因记进计数，分析不失败。小模型不进账本（不花钱）。计数见 `AnalysisResult`。
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import secrets
import sqlite3
import threading
import time
from typing import Any

from app.config import ROOT_DIR, Settings
from app.contracts.writeback import ItemEvidence, ItemStatus, NoteRole, Relation
from app.indexing.store import connect_sqlite, initialize_index_db
from app.path_semantics import PathContractError, normalize_to_vault_relative, resolve_vault_relative
from app.relations.candidates import (
    build_section_recall_context,
    parse_new_note_stable,
    recall_sections,
    section_ref_from_v2,
)
from app.relations.contracts import CandidatePair, Evidence, NoteVersion, PairJudgment, SectionRef, UsageRecord
from app.relations.guide.live import load_active_guide
from app.relations.judge_cache import CACHE_HIT_FLAG, FILENAME as JUDGE_CACHE_FILENAME, JudgeCache
from app.relations.judges.base import RunContext, enforce_single_l3
from app.relations.judges.single_call import UNJUDGED_FLAGS, BJudge
from app.relations.ledger import Ledger, cost_of
from app.relations.live_inputs import (
    DEFAULT_K_EVAL_V2,
    DEFAULT_K_RECALL,
    MAX_CANDIDATES_PER_OLD_NOTE,
    MIN_CANDIDATE_BODY_CHARS,
    candidate_section_ref,
    eligible_sections,
    note_version_from_raw,
)
from app.relations.llm import THINKING_DISABLED, load_chat_config
from app.relations.materials import build_materials_v2
from app.relations import small_model_scorer
from app.relations.small_model import RULES as SMALL_MODEL_RULES, pair_texts as small_model_pair_texts
from app.relations.small_model_scorer import FALLBACK_SCORE_FAILED, SmallModelUnavailable, fallback_code
from app.relations.snapshot import (
    DEFAULT_EMBED_CACHE_FILENAME,
    CachedEmbedder,
    EmbedCache,
    _is_excluded,
    load_embedding_config,
    sync_index,
)
# 查证器的“没交结果”和轨迹开头这两个函数是 verify 的内部函数：查证里意外抛了异常时，用它们按同一条规则收尾。
from app.relations.verify import (
    RETREAT_UNSUPPORTED_FLAG,
    Outcome,
    Verifier,
    _incomplete_judgment,
    _trajectory_head,
    should_escalate,
)
from app.relations.verify_tools import LiveVault
from app.writeback.compile import (
    DroppedPair,
    JudgedPair,
    SectionInput,
    build_relation_proposal,
    filter_new_pairs,
    pair_dedup_key,
)
from app.writeback.fingerprint import read_note_text
from app.writeback.link_rules import (
    DEFAULT_LINK_MIN_CONFIDENCE,
    LinkCandidate,
    apply_link_rules,
    min_confidence_pct,
    note_links_to,
)
from app.writeback.link_select import STATUS_OK, LinkToSelect, LinkVerdict, select_links
from app.writeback.store import save_relation_proposal


# ---------------------------------------------------------------- 常量

LIVE_DATASET_VERSION = "live-v2"
LIVE_SOURCE = "live"
LIVE_SPLIT = "live"
# E3b2 初判的请求格式（E3 评测的结论）：没有生效的规范时用 B 的 `b_v3`，有时用 B+ 的 `bplus_v2`（两个都是 E3a 的
# 新格式：召回原因只写通道名；系统消息分别和 b_v2 / bplus_v1 相同）。
PROMPT_VERSION = "b_v3"
GUIDE_PROMPT_VERSION = "bplus_v2"
# E3b2 初判那一次调用不带推理（E3 评测的结论；`ChatModelConfig.thinking`）。查证的每一步、互链取舍不受它影响。
JUDGE_THINKING = THINKING_DISABLED

INDEX_DB_FILENAME = "index.sqlite3"
EMBED_CACHE_FILENAME = DEFAULT_EMBED_CACHE_FILENAME
RUNS_DIRNAME = "runs"
LEDGER_FILENAME = "ledger.jsonl"
TRACES_FILENAME = "traces.jsonl"
TRAJECTORIES_FILENAME = "trajectories.jsonl"

ENV_EXCLUDE_DIRS = "KS_RELATION_EXCLUDE_DIRS"
ENV_MAX_SECTIONS = "KS_RELATION_MAX_SECTIONS_PER_NOTE"
DEFAULT_MAX_SECTIONS_PER_NOTE = 20
ENV_LINK_MIN_CONFIDENCE = "KS_RELATION_LINK_MIN_CONFIDENCE"
# W13 互链取舍的开关：空着、on、1、true 是开（默认）；off、0、false 是关；不分大小写。
ENV_LINK_SELECT = "KS_RELATION_LINK_SELECT"
LINK_SELECT_ON_VALUES = frozenset({"", "on", "1", "true"})
LINK_SELECT_OFF_VALUES = frozenset({"off", "0", "false"})
# E3a 互链取舍那一次调用的思考：on 是带思考（请求和 E3a 之前相同，提示词 link_select_v1）；off 是只给这一次调用
# 关掉思考（E3c 起提示词换成 link_select_v2）；空着时用 `DEFAULT_LINK_SELECT_THINKING`；不分大小写。
ENV_LINK_SELECT_THINKING = "KS_RELATION_LINK_SELECT_THINKING"
LINK_SELECT_THINKING_ON_VALUE = "on"
LINK_SELECT_THINKING_OFF_VALUE = "off"
# 空着时的取值（E3c 收成一个常量，换默认值只改这一行）：None 是带思考，THINKING_DISABLED 是关掉。现在是带思考。
DEFAULT_LINK_SELECT_THINKING: str | None = None
# E2：判断的并发、每次调用的截止时间、每篇判断阶段的预算。后两个写 `off`（不分大小写）是不设上限。
# 并发上限也管查证同时查几对（E3b2）。
ENV_JUDGE_CONCURRENCY = "KS_RELATION_JUDGE_CONCURRENCY"
DEFAULT_JUDGE_CONCURRENCY = DEFAULT_MAX_SECTIONS_PER_NOTE  # 一篇的章节一次全发出去
# 调用截止的规则：受它管的调用里实测单次最长耗时的 1.5 倍、向上取整到 10 秒；每篇预算是它的 2 倍。E3b2 的取值：
# 初判（不带推理）最长 4.2 秒、查证的一步最长 36.1 秒（E3 开发段的账本），互链取舍（带思考）最长 70.6 秒（“改之前”
# 的账本），取最长的 70.6 秒：70.6 × 1.5 = 105.9 → 110 秒，预算 220 秒。
ENV_CALL_DEADLINE = "KS_RELATION_CALL_DEADLINE_S"
DEFAULT_CALL_DEADLINE_S = 110.0
ENV_NOTE_BUDGET = "KS_RELATION_NOTE_BUDGET_S"
DEFAULT_NOTE_BUDGET_S = 220.0
LIMIT_OFF_VALUE = "off"
# E3b2 查证的开关：空着或 on 是开（默认），off 是关；不分大小写；别的值拒绝。
ENV_VERIFY = "KS_RELATION_VERIFY"
VERIFY_ON_VALUES = frozenset({"", "on"})
VERIFY_OFF_VALUE = "off"
# E3b2 查证每一对的墙钟上限（秒），写 `off` 是不设。规则同调用截止：M3 六批正式运行的 349 对里每对查证最长 55 秒
# （中位 10 秒，第 95 百分位 33 秒），55 × 1.5 = 82.5 → 90 秒。防挂死的保险，正常情况下碰不到。
ENV_VERIFY_DEADLINE = "KS_RELATION_VERIFY_DEADLINE_S"
DEFAULT_VERIFY_DEADLINE_S = 90.0
# E4a 判断缓存的开关：空着或 on 是开（默认），off 是关；不分大小写；别的值拒绝（写法照 `KS_RELATION_VERIFY`）。
ENV_JUDGE_CACHE = "KS_RELATION_JUDGE_CACHE"
JUDGE_CACHE_ON_VALUES = frozenset({"", "on"})
JUDGE_CACHE_OFF_VALUE = "off"
# M4d 小模型分流的开关：空着或 off 是关（默认），on 是开；不分大小写；别的值拒绝。开着时才读后三个：模型目录（里面有模型
# 文件和 routing.json；空着或不是目录时退回强模型）、接法（空着是 none_link；不分大小写；不是两种之一就拒绝）、空闲多少
# 秒释放模型（空着是 300；不是有限的正数就拒绝）。四个变量共用一个拒绝短名。
ENV_SMALL_MODEL = "KS_RELATION_SMALL_MODEL"
SMALL_MODEL_ON_VALUE = "on"
SMALL_MODEL_OFF_VALUES = frozenset({"", "off"})
ENV_SMALL_MODEL_DIR = "KS_RELATION_SMALL_MODEL_DIR"
ENV_SMALL_MODEL_RULE = "KS_RELATION_SMALL_MODEL_RULE"
DEFAULT_SMALL_MODEL_RULE = "none_link"
ENV_SMALL_MODEL_IDLE = "KS_RELATION_SMALL_MODEL_IDLE_S"
# 小模型的判断：系统 `D`（评测里分流后系统的小模型那一部分也记成 D）加这个标记。
SMALL_MODEL_FLAG = "small_model"
# 小模型接住的对没有初判写的理由（M4d 卡第 7 项）：互链在取舍关着或失败时用这一句（取舍成功时换成取舍写的那一句），
# 不动的条目也用固定的一句；都不编理由，只说明是谁判的。
SMALL_MODEL_LINK_REASON = "本地小模型判为互链，没有写理由。"
SMALL_MODEL_NONE_REASON = "本地小模型判为不动，没有写理由。"
DEFAULT_PRICES_PATH = ROOT_DIR / "eval" / "relations" / "prices.json"

PHASE_INDEXING = "indexing"
PHASE_RECALLING = "recalling"
PHASE_JUDGING = "judging"
PHASE_COMPILING = "compiling"
# 每次分析都会依次进入的四个阶段。
PHASES = (PHASE_INDEXING, PHASE_RECALLING, PHASE_JUDGING, PHASE_COMPILING)
# E3b2：查证开着、而且至少有一对要查时才进入，在 judging 和 compiling 之间。
PHASE_VERIFYING = "verifying"

# 入口检查（流程第 1 步）拒绝的原因短名。
REJECT_INVALID_JOB_ID = "invalid_job_id"
REJECT_JOB_DIR_NOT_EMPTY = "job_dir_not_empty"
REJECT_INVALID_PATH = "invalid_path"
REJECT_ABSOLUTE_PATH = "absolute_path"
REJECT_NOT_CANONICAL = "not_canonical"
REJECT_NOT_MARKDOWN = "not_markdown"
REJECT_VAULT_MISSING = "vault_missing"
REJECT_OUTSIDE_VAULT = "outside_vault"
REJECT_NOT_FOUND = "not_found"
REJECT_EXCLUDED = "excluded_dir"
REJECT_CHAT_NOT_CONFIGURED = "chat_not_configured"
REJECT_EMBEDDING_NOT_CONFIGURED = "embedding_not_configured"
REJECT_INVALID_MAX_SECTIONS = "invalid_max_sections"
REJECT_INVALID_LINK_MIN_CONFIDENCE = "invalid_link_min_confidence"
REJECT_INVALID_LINK_SELECT = "invalid_link_select"
REJECT_INVALID_LINK_SELECT_THINKING = "invalid_link_select_thinking"
REJECT_INVALID_JUDGE_CONCURRENCY = "invalid_judge_concurrency"
REJECT_INVALID_CALL_DEADLINE = "invalid_call_deadline"
REJECT_INVALID_NOTE_BUDGET = "invalid_note_budget"
# E3b2：生效的规范文件读不了或不合格；查证的开关或每对上限（`KS_RELATION_VERIFY` / `KS_RELATION_VERIFY_DEADLINE_S`）
# 不合法（两个变量共用一个短名）。
REJECT_INVALID_GUIDE = "invalid_guide"
REJECT_INVALID_VERIFY = "invalid_verify"
# E4a：判断缓存的开关 `KS_RELATION_JUDGE_CACHE` 不合法。
REJECT_INVALID_JUDGE_CACHE = "invalid_judge_cache"
# M4d：小模型分流的开关、接法或空闲秒数不合法。
REJECT_INVALID_SMALL_MODEL = "invalid_small_model"

# 中途失败（规则 3）的原因短名；其他异常用异常类名。
FAIL_CHAT_UNAVAILABLE = "chat_unavailable"
FAIL_EMBEDDING_UNAVAILABLE = "embedding_unavailable"
FAIL_NEW_NOTE_UNREADABLE = "new_note_unreadable"

# `UNJUDGED_FLAGS`（上面从判断器导入）：判断状态是 ok、但这一对其实没有被判过——模型没给这个候选
# （`missing_in_output`）或给了认不出的关系（`invalid_relation_in_output`，判断器把它记成 none）。当成判断失败，
# 不出条目（规则 4 的同一个理由：不能把没判过的当“不动”存下来）。E4a 起这组标记定义在 `single_call` 里，
# 判断器也按它决定一条回复写不写进判断缓存。

# E3b2 查证交回的证据：程序核对后标的出处（`verify.materials_shown` 的四个材料标签）→ 条目的哪一侧。
# 出处是动作结果的（`动作:…`）和没核对到的（出处为空）不在这里，不进条目。
VERIFY_NEW_LOCATIONS = frozenset({"材料:新章节正文", "材料:新笔记目录"})
VERIFY_OLD_LOCATIONS = frozenset({"材料:候选章节正文", "材料:候选笔记目录"})

_JOB_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
_REPLAY_DIR_ENV = "KS_REPLAY_DIR"
_ANALYZE_LOCK = threading.Lock()
_TRAJECTORY_LOCK = threading.Lock()


# ---------------------------------------------------------------- 对外类型


class AnalyzeRejected(ValueError):
    """入口检查不通过：没有做任何模型调用，也没有写线上数据目录和产品库。`reason` 是原因短名。"""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class AnalyzeFailed(RuntimeError):
    """分析中途失败（规则 3）：整次作废，不出提案。`phase` 是失败时的阶段名，`reason` 是原因短名。"""

    def __init__(self, phase: str, reason: str) -> None:
        super().__init__(f"{phase}: {reason}")
        self.phase = phase
        self.reason = reason


@dataclass(frozen=True)
class AnalyzeDeps:
    """测试和调用方可以换掉的东西（见模块说明）。

    - `env`：读 `KS_RELATION_*` 配置的来源（对话、向量、排除目录、每篇章节上限、互链的把握门槛、
      互链取舍的开关 `KS_RELATION_LINK_SELECT` 和它的思考 `KS_RELATION_LINK_SELECT_THINKING`、E2 的判断并发 /
      调用截止 / 每篇预算、E3b2 查证的开关 `KS_RELATION_VERIFY` 和每对上限 `KS_RELATION_VERIFY_DEADLINE_S`、
      E4a 判断缓存的开关 `KS_RELATION_JUDGE_CACHE`、M4d 小模型分流的 `KS_RELATION_SMALL_MODEL*`）；None 时用 `os.environ`。
    - `prices`：价格表（`eval/relations/prices.json` 的格式）；None 时读那个文件，读不到就当全部没有价格。
    - `new_proposal_id`：生成提案号；None 时 `prop_` + 12 位随机十六进制。
    """

    env: Mapping[str, str] | None = None
    prices: Mapping[str, Any] | None = None
    new_proposal_id: Callable[[], str] | None = None


@dataclass(frozen=True)
class UsageTotals:
    """一类调用的用量。`cost` 只含有价格的调用（价格表的币种）；没有价格的调用数在 `unpriced_calls`，
    不按 0 计进 `cost`。`calls` 是账本行数（每次真实的请求一行，含失败重试）；E4a 起对话的合计不含判断缓存命中的行
    （它们没有发请求，token 和费用都是 0，单独数在 `AnalysisResult.chat_cache_hits`），`calls` 仍是真的发出去的请求数。"""

    calls: int = 0
    failed_calls: int = 0
    input_tokens: int = 0
    cached_input_tokens: int = 0
    output_tokens: int = 0
    cost: float = 0.0
    priced_calls: int = 0
    unpriced_calls: int = 0


@dataclass(frozen=True)
class AnalysisUsage:
    """这次分析的用量，全部从账本算（`usage_from_ledger`）。

    `embed_index` 是建索引时的向量调用（账本里 `new_note_key` 为空），`embed_note` 是给这篇笔记自己的
    章节段落算向量（`new_note_key` 是这篇笔记）。"""

    chat: UsageTotals
    embed_index: UsageTotals
    embed_note: UsageTotals
    currency: str | None = None

    @property
    def total(self) -> UsageTotals:
        parts = (self.chat, self.embed_index, self.embed_note)
        return UsageTotals(
            calls=sum(part.calls for part in parts),
            failed_calls=sum(part.failed_calls for part in parts),
            input_tokens=sum(part.input_tokens for part in parts),
            cached_input_tokens=sum(part.cached_input_tokens for part in parts),
            output_tokens=sum(part.output_tokens for part in parts),
            cost=round(sum(part.cost for part in parts), 6),
            priced_calls=sum(part.priced_calls for part in parts),
            unpriced_calls=sum(part.unpriced_calls for part in parts),
        )


@dataclass(frozen=True)
class AnalysisResult:
    """一次分析的结果：只有路径、计数、耗时、用量和提案号，没有笔记内容。

    章节：`sections_total`（解析出的全部章节）、`sections_eligible`（正文不少于 150 字）、
    `sections_over_limit`（合格但超出每篇上限、没召回没判断）、`sections_recalled`（召回过的）、
    `sections_without_candidates`（召回到 0 个可用候选、不调判断）、`sections_judged`（调过判断的）。
    候选：`candidate_pairs`（送去判断的章节对）、`candidates_dropped`（路径不规范、出了库目录或读不出来，丢掉）。
    判断：`judge_failed_sections` / `judge_failed_pairs`（没判成，状态 failed：重试后仍是坏 JSON，或者 E2 起
    请求失败、超时、预算用完）、`judge_unjudged_pairs`（状态 ok 但模型没给这一对，见 `UNJUDGED_FLAGS`）；这三类都不出条目。
    `judge_request_failed_sections`（E2）是 `judge_failed_sections` 里因为请求失败、超时或预算用完没判成的节数
    （只给报表和排查看）。
    条目：`items_pending` / `items_recorded` / `items_failed`（编译失败）是存进去的提案里的条目数，
    `items_deduped` 是被去重拦下的章节对数。没有提案时前三个是 0。
    互链规则（W11，在去重之后）：`links_already_linked`（P1 两篇之间已有链接）、`links_low_confidence`
    （P2 把握低于门槛）、`links_diary`（P3 两篇都是日期命名）、`links_same_old_note`（P4 同一篇旧笔记的
    多余几对，含“这两篇之间已经提过一条互链”时这次对这篇旧笔记的全部互链）是被各条规则去掉、没有建条目的
    互链对数，一对只记在最先命中的那一条上；
    `links_min_confidence_pct` 是这次用的门槛乘 100 后四舍五入。没有判断结果时前四个是 0。
    互链取舍（W13，在四条规则之后）：`links_select_on`（开关开着是 1，关着是 0）、`links_select_input`（送去取舍的
    互链对数，即第一遍里——E4a 起在去重之前、不看已有提案——过了四条规则的；没调用时是 0）、`links_not_selected`
    （取舍后没留、没有建条目的互链对数，第二遍里数，含万一没有结论的）、`links_select_failed`（这次取舍失败、退回了
    规则版是 1，否则 0）。被去重拦下的互链也算在 `links_select_input` 里，但不算进 `links_not_selected`。
    查证（E3b2）：`pairs_escalated`（送去查证的章节对数）、`verify_delivered`（查证交了结果的）、`verify_changed`
    （交了结果、而且最终的关系——再过一遍单 L3 规则之后——和初判不同的；和评测 `verify.verify_run` 的 changed 同一个
    算法）、`verify_incomplete`（没交结果的：步数用完、到点、模型服务不可用、结果两次不合格、意外的异常）、
    `verify_retreat_blocked`（交了结果、但撤回合并或取代没有凭据、被防线拦下维持初判的）。查证开着时是整数（没有要查的
    对时全是 0）；关着时为空，任务的 counts 里没有这几个键（和 E3b2 之前的任务一样）。`prompt_version` 是初判实际用的
    版本（`PROMPT_VERSION` 或 `GUIDE_PROMPT_VERSION`）。
    判断缓存（E4a）：`chat_cache_hits` 是这次分析的账本里带 `cache_hit` 的对话行数（没发请求、直接用了缓存的调用）。
    开关开着时是整数；关着时为空，任务的 counts 里没有这个键（写法照查证的几个计数）。
    小模型分流（M4d）：`small_model_sections`（小模型打过分的新章节数；退回时是 0）、`small_model_taken`（其中候选全部
    接住、没发初判的）、`small_model_ms`（本地这一步的毫秒数：读参数文件、需要时加载模型、打分）、`small_model_fallback`
    （0 是用上了；退回强模型时是原因的编号，`small_model_scorer.FALLBACK_REASONS` 里的位置 + 1）。开关开着时是整数（没有
    章节对时全是 0）；关着时为空，任务的 counts 里没有这几个键。`sections_judged` 含小模型接走的节。
    """

    job_id: str
    note_path: str
    proposal_id: str | None
    sections_total: int
    sections_eligible: int
    sections_over_limit: int
    sections_recalled: int
    sections_without_candidates: int
    sections_judged: int
    candidate_pairs: int
    candidates_dropped: int
    judge_failed_sections: int
    judge_failed_pairs: int
    judge_unjudged_pairs: int
    judge_request_failed_sections: int
    items_pending: int
    items_recorded: int
    items_failed: int
    items_deduped: int
    links_already_linked: int
    links_low_confidence: int
    links_diary: int
    links_same_old_note: int
    links_min_confidence_pct: int
    links_select_on: int
    links_select_input: int
    links_not_selected: int
    links_select_failed: int
    phase_seconds: dict[str, float]
    total_seconds: float
    usage: AnalysisUsage
    chat_model: str
    embed_model: str
    prompt_version: str
    pairs_escalated: int | None = None
    verify_delivered: int | None = None
    verify_changed: int | None = None
    verify_incomplete: int | None = None
    verify_retreat_blocked: int | None = None
    chat_cache_hits: int | None = None
    small_model_sections: int | None = None
    small_model_taken: int | None = None
    small_model_ms: int | None = None
    small_model_fallback: int | None = None
    index_stats: dict[str, int] = field(default_factory=dict)
    run_dir: str = ""

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["usage"]["total"] = asdict(self.usage.total)
        return data


@dataclass(frozen=True)
class SmallModelSettings:
    """M4d：开关开着时读到的三个设置（`_small_model_settings`）。`model_dir` 为空表示没设模型目录（退回强模型）。"""

    model_dir: Path | None
    rule: str = DEFAULT_SMALL_MODEL_RULE
    idle_s: float = small_model_scorer.DEFAULT_IDLE_S


# ---------------------------------------------------------------- 入口


def analyze_note(
    *,
    note_path: str,
    settings: Settings,
    job_id: str,
    deps: AnalyzeDeps | None = None,
    on_phase: Callable[[str], None] | None = None,
    cache_not_before: datetime | None = None,
    resume: bool = False,
) -> AnalysisResult:
    """分析一篇笔记（流程见 W6b 卡第 1 节）。同步函数；同一进程里同时只跑一次。

    入口检查不通过抛 `AnalyzeRejected`（没有任何调用）；向量或对话服务不可用等中途失败抛 `AnalyzeFailed`
    （不出提案）。`on_phase` 在 `indexing` / `recalling` / `judging` /（有对要查证时）`verifying` / `compiling`
    每个阶段开始时回调。

    `cache_not_before`（E4a）：原样传到每一次模型调用——判断缓存里在这一刻之前写进去的回复都不算数，这次分析自己
    新写的仍然算数（“重新分析、不用上次的结果”：调用方给出任务被提交的时刻）。None（默认）时缓存里的都算数；
    判断缓存关着时不起作用。

    `resume`（E4b1）：这个任务号上次被打断、现在接着做。为真时运行目录里已经有东西不算错，整个流程重走一遍，账本、
    轨迹都接着往后追加（打断之前的行留着，所以结果里的用量和 `chat_cache_hits` 是前后加在一起的）；判过的调用靠
    判断缓存命中。为假（默认）时运行目录里已经有东西照旧拒绝（`job_dir_not_empty`）。运行目录是个文件时两种都拒绝。
    """
    deps = deps or AnalyzeDeps()
    env: Mapping[str, str] = deps.env if deps.env is not None else os.environ
    started = time.monotonic()

    # ---- 流程第 1 步：检查（不做任何调用，不写任何东西）
    if not isinstance(job_id, str) or _JOB_ID_RE.fullmatch(job_id) is None:
        raise AnalyzeRejected(REJECT_INVALID_JOB_ID)
    vault_dir = Path(settings.vault_dir).expanduser()
    if not vault_dir.is_dir():
        raise AnalyzeRejected(REJECT_VAULT_MISSING)
    vault_dir = vault_dir.resolve()
    exclude_dirs = live_exclude_dirs(vault_dir, env)
    note_path = check_note_path(note_path, vault_dir=vault_dir, exclude_dirs=exclude_dirs)

    chat_config = load_chat_config(env)
    if not (chat_config.base_url and chat_config.model):
        raise AnalyzeRejected(REJECT_CHAT_NOT_CONFIGURED)
    embed_config = load_embedding_config(env)
    if not (embed_config.base_url and embed_config.model):
        raise AnalyzeRejected(REJECT_EMBEDDING_NOT_CONFIGURED)
    max_sections = _max_sections_per_note(env)
    link_min_confidence = _link_min_confidence(env)
    link_select_on = _link_select_on(env)
    link_select_thinking = _link_select_thinking(env)
    judge_concurrency = _judge_concurrency(env)
    call_deadline_s = _seconds_or_off(env, ENV_CALL_DEADLINE, DEFAULT_CALL_DEADLINE_S, REJECT_INVALID_CALL_DEADLINE)
    note_budget_s = _seconds_or_off(env, ENV_NOTE_BUDGET, DEFAULT_NOTE_BUDGET_S, REJECT_INVALID_NOTE_BUDGET)
    verify_on = _verify_on(env)
    verify_deadline_s = _seconds_or_off(env, ENV_VERIFY_DEADLINE, DEFAULT_VERIFY_DEADLINE_S, REJECT_INVALID_VERIFY)
    judge_cache_on = _judge_cache_on(env)
    small_model = _small_model_settings(env)
    # 调用截止时间放进对话配置：判断、查证的每一步和互链取舍的每一次调用都带着它。这份配置不关思考（查证、取舍用它），
    # 初判那一次在 `_Run._judge` 里另外关掉。
    chat_config = replace(chat_config, call_deadline_s=call_deadline_s)
    prices = deps.prices if deps.prices is not None else load_default_prices()

    live_dir = Path(settings.relation_live_dir).expanduser().resolve()
    guide = _active_guide(live_dir)
    run_dir = live_dir / RUNS_DIRNAME / job_id
    with _ANALYZE_LOCK:
        # 任务号对应的运行目录已经有东西：不往别人的账本里追加（在锁里查，两个同号的任务不会都通过）。
        # 接着做的任务（E4b1 `resume`）往自己上次的运行目录里追加。
        if run_dir.exists() and (not run_dir.is_dir() or (not resume and any(run_dir.iterdir()))):
            raise AnalyzeRejected(REJECT_JOB_DIR_NOT_EMPTY)
        with _parse_root(live_dir):
            return _Run(
                note_path=note_path,
                settings=settings,
                job_id=job_id,
                vault_dir=vault_dir,
                live_dir=live_dir,
                run_dir=run_dir,
                exclude_dirs=exclude_dirs,
                chat_config=chat_config,
                embed_config=embed_config,
                max_sections=max_sections,
                link_min_confidence=link_min_confidence,
                link_select_on=link_select_on,
                link_select_thinking=link_select_thinking,
                judge_concurrency=judge_concurrency,
                note_budget_s=note_budget_s,
                guide=guide,
                verify_on=verify_on,
                verify_deadline_s=verify_deadline_s,
                judge_cache_on=judge_cache_on,
                cache_not_before=cache_not_before,
                small_model=small_model,
                prices=prices,
                new_proposal_id=deps.new_proposal_id or new_proposal_id,
                on_phase=on_phase,
                started=started,
            ).run()


def check_note_path(raw_path: object, *, vault_dir: Path, exclude_dirs: Sequence[str]) -> str:
    """流程第 1 步 + 规则 8：返回规范的库内相对路径，不满足就抛 `AnalyzeRejected`。

    顺序：空 / 不是字符串 → 绝对路径 → `.`、`..`、空段等（`invalid_path`）→ 规范化后和传入的不一样
    （反斜杠等，`not_canonical`）→ 不是 `.md` → 解析符号链接后出了库目录 → 文件不存在 → 在排除目录里。
    `vault_dir` 要已经 resolve 过。
    """
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise AnalyzeRejected(REJECT_INVALID_PATH)
    if (
        raw_path.startswith(("/", "\\"))
        or PurePosixPath(raw_path).is_absolute()
        or PureWindowsPath(raw_path).is_absolute()
    ):
        raise AnalyzeRejected(REJECT_ABSOLUTE_PATH)
    try:
        normalized = normalize_to_vault_relative(raw_path, vault_root=vault_dir)
    except PathContractError as exc:
        raise AnalyzeRejected(REJECT_INVALID_PATH) from exc
    if normalized != raw_path:
        raise AnalyzeRejected(REJECT_NOT_CANONICAL)
    if PurePosixPath(raw_path).suffix != ".md":
        raise AnalyzeRejected(REJECT_NOT_MARKDOWN)
    try:
        resolved = resolve_vault_relative(raw_path, vault_root=vault_dir)
    except PathContractError as exc:
        raise AnalyzeRejected(REJECT_OUTSIDE_VAULT) from exc
    if not resolved.is_file():
        raise AnalyzeRejected(REJECT_NOT_FOUND)
    if _is_excluded(vault_dir / raw_path, worktree=vault_dir, exclude_dirs=exclude_dirs):
        raise AnalyzeRejected(REJECT_EXCLUDED)
    return raw_path


def live_exclude_dirs(vault_dir: Path, env: Mapping[str, str]) -> list[str]:
    """排除目录名 = `KS_RELATION_EXCLUDE_DIRS`（逗号分隔的目录名）+ 库里所有以 `.` 开头的目录名。

    和 `snapshot._is_excluded` 一样只按目录名比（任何一层叫这个名字的目录都排除）。以 `.` 开头的目录不往里走。
    """
    names = {name.strip().strip("/") for name in env.get(ENV_EXCLUDE_DIRS, "").split(",")}
    names.discard("")
    for _dirpath, dirnames, _filenames in os.walk(vault_dir):
        keep = []
        for dirname in dirnames:
            if dirname.startswith("."):
                names.add(dirname)
            elif dirname not in names:
                keep.append(dirname)
        dirnames[:] = keep
    return sorted(names)


def is_canonical_vault_path(path: str, *, vault_dir: Path) -> bool:
    """规则 8：`path` 过一遍 `normalize_to_vault_relative` 后不变、也不是绝对路径。"""
    if not isinstance(path, str) or not path or path.startswith(("/", "\\")):
        return False
    try:
        return normalize_to_vault_relative(path, vault_root=vault_dir) == path
    except PathContractError:
        return False


def first_add_time_of(stat_result: Any) -> datetime:
    """一篇笔记的“入库时间”（UTC）：文件的创建时间 `st_birthtime`（macOS 有）；平台不给这个字段时退回
    修改时间 `st_mtime`（W6b 卡 2.5 第 1 条）。`stat_result` 是 `os.stat` 的结果（测试里可以是假的）。"""
    birth = getattr(stat_result, "st_birthtime", None)
    if isinstance(birth, (int, float)) and not isinstance(birth, bool):
        return datetime.fromtimestamp(birth, tz=timezone.utc)
    return datetime.fromtimestamp(stat_result.st_mtime, tz=timezone.utc)


def new_proposal_id() -> str:
    """`prop_` + 12 位随机十六进制。"""
    return f"prop_{secrets.token_hex(6)}"


def load_default_prices(path: Path = DEFAULT_PRICES_PATH) -> dict[str, Any]:
    """读价格表；文件不在或坏了就返回空表（所有调用都算“没有价格”，不按 0 算）。"""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"models": {}}
    return data if isinstance(data, dict) else {"models": {}}


def usage_from_ledger(records: Sequence[UsageRecord], *, prices: Mapping[str, Any]) -> AnalysisUsage:
    """把一次分析的账本行汇总成 `AnalysisUsage`（W6c 在分析失败时也可以拿 `runs/<job_id>/ledger.jsonl` 算）。

    E4a：判断缓存命中的对话行（`is_cache_hit`）不算进对话的合计——`chat.calls` 是真的发出去的请求数；这些行的 token
    和费用本来就是 0，条数见 `count_cache_hits`。"""
    chat = [record for record in records if record.kind == "chat" and not is_cache_hit(record)]
    embed_index = [record for record in records if record.kind == "embedding" and record.new_note_key is None]
    embed_note = [record for record in records if record.kind == "embedding" and record.new_note_key is not None]
    currency = prices.get("currency")
    return AnalysisUsage(
        chat=_usage_totals(chat, prices),
        embed_index=_usage_totals(embed_index, prices),
        embed_note=_usage_totals(embed_note, prices),
        currency=currency if isinstance(currency, str) else None,
    )


def is_cache_hit(record: UsageRecord) -> bool:
    """E4a：这一行是判断缓存命中的对话行（没有发请求）。"""
    return record.kind == "chat" and CACHE_HIT_FLAG in record.flags


def count_cache_hits(records: Sequence[UsageRecord]) -> int:
    """E4a：账本里判断缓存命中的对话行数（`AnalysisResult.chat_cache_hits`）。"""
    return sum(1 for record in records if is_cache_hit(record))


def item_evidence_from(evidence: Sequence[Evidence]) -> list[ItemEvidence]:
    """判断器的证据 → 提案条目的证据。

    `source` 是 `new` 记新笔记一侧、`candidate` 记旧笔记一侧，认不出的丢掉；引文和说明都为空（只有空白也算空）
    的丢掉（规则 9）。判断器的证据没有单独的说明，`note` 留空，存储层会用引文的前 200 字当说明。
    """
    items: list[ItemEvidence] = []
    for entry in evidence:
        if entry.source == "new":
            side = NoteRole.NEW
        elif entry.source == "candidate":
            side = NoteRole.OLD
        else:
            continue
        quote = entry.quote or ""
        if not quote.strip():
            continue
        items.append(ItemEvidence(side=side, quote=quote, verified=bool(entry.verified)))
    return items


def item_evidence_from_verifier(evidence: Sequence[Evidence]) -> list[ItemEvidence]:
    """查证交回的证据 → 提案条目的证据（E3b2 卡第 3 节）。

    查证的 `source` 是模型自己写的（笔记路径或动作名），不可信；按程序核对后标的出处 `location` 归边：两个“新”的材料
    标签记新笔记一侧，两个“候选”的材料标签记旧笔记一侧（`VERIFY_NEW_LOCATIONS` / `VERIFY_OLD_LOCATIONS`）。出处是动作
    结果的（第三篇笔记、搜索到的行）不进条目，那句话的意思已经在查证给的一句理由里；没核对到的（出处为空）分不出是哪
    一侧，也不进。引文为空（只有空白也算空）的丢掉（规则 9）。提案的证据只有新、旧两侧（不改提案契约）。
    """
    items: list[ItemEvidence] = []
    for entry in evidence:
        if entry.location in VERIFY_NEW_LOCATIONS:
            side = NoteRole.NEW
        elif entry.location in VERIFY_OLD_LOCATIONS:
            side = NoteRole.OLD
        else:
            continue
        quote = entry.quote or ""
        if not quote.strip():
            continue
        items.append(ItemEvidence(side=side, quote=quote, verified=bool(entry.verified)))
    return items


def section_input_from(section: SectionRef, *, note_path: str) -> SectionInput:
    """`SectionRef` → 编译器的 `SectionInput`。行号用解析器给的（规则 10：只在多处相同时用来挑一处）。"""
    return SectionInput(
        note_path=note_path,
        text=section.text,
        heading_path=section.heading_path or None,
        section_id=section.section_id,
        start_line=section.start_line if section.start_line > 0 else 0,
        end_line=section.end_line if section.end_line > 0 else 0,
    )


# ---------------------------------------------------------------- 一次分析


@dataclass(frozen=True)
class _LinkSelectOutcome:
    """W13 第一遍 + 取舍的结果。`failed`：取舍没做成，第二遍退回规则版；否则 `verdicts` 是
    `{去重指纹: 结论}`（第一遍没有互链、没有调用时为空）。第一遍在去重之前（E4a），不读库。"""

    failed: bool
    verdicts: Mapping[str, LinkVerdict] = field(default_factory=dict)


class _Run:
    def __init__(
        self,
        *,
        note_path: str,
        settings: Settings,
        job_id: str,
        vault_dir: Path,
        live_dir: Path,
        run_dir: Path,
        exclude_dirs: list[str],
        chat_config,  # noqa: ANN001 - ChatModelConfig
        embed_config,  # noqa: ANN001 - EmbeddingConfig
        max_sections: int,
        link_min_confidence: float,
        link_select_on: bool,
        link_select_thinking: str | None,
        judge_concurrency: int,
        note_budget_s: float | None,
        guide: dict[str, Any] | None,
        verify_on: bool,
        verify_deadline_s: float | None,
        prices: Mapping[str, Any],
        new_proposal_id: Callable[[], str],
        on_phase: Callable[[str], None] | None,
        started: float,
        judge_cache_on: bool = False,
        cache_not_before: datetime | None = None,
        small_model: SmallModelSettings | None = None,
    ) -> None:
        self.note_path = note_path
        self.settings = settings
        self.job_id = job_id
        self.vault_dir = vault_dir
        self.live_dir = live_dir
        self.run_dir = run_dir
        self.index_db = live_dir / INDEX_DB_FILENAME
        self.exclude_dirs = exclude_dirs
        self.chat_config = chat_config
        self.embed_config = embed_config
        self.max_sections = max_sections
        self.link_min_confidence = link_min_confidence
        self.link_select_on = link_select_on
        self.link_select_thinking = link_select_thinking
        self.judge_concurrency = judge_concurrency
        self.note_budget_s = note_budget_s
        self.guide = guide
        self.prompt_version = GUIDE_PROMPT_VERSION if guide is not None else PROMPT_VERSION
        self.verify_on = verify_on
        self.verify_deadline_s = verify_deadline_s
        # E4a：开关开着时 `run()` 打开判断缓存（结束时关掉）；关着时一直是 None，所有调用都不走缓存。
        self.judge_cache_on = judge_cache_on
        self.cache_not_before = cache_not_before
        self.judge_cache: JudgeCache | None = None
        # 查证交了结果、没被防线拦下的对：章节对号 → 初判（整理证据时用，见 `_item_evidence`）。
        self.verified_initial: dict[str, PairJudgment] = {}
        self.prices = prices
        self.new_proposal_id = new_proposal_id
        self.on_phase = on_phase
        self.started = started
        self.phase: str | None = None
        self.phase_started = 0.0
        self.phase_seconds: dict[str, float] = {}
        self.counts: dict[str, int] = {
            "sections_total": 0,
            "sections_eligible": 0,
            "sections_over_limit": 0,
            "sections_recalled": 0,
            "sections_without_candidates": 0,
            "sections_judged": 0,
            "candidate_pairs": 0,
            "candidates_dropped": 0,
            "judge_failed_sections": 0,
            "judge_failed_pairs": 0,
            "judge_unjudged_pairs": 0,
            "judge_request_failed_sections": 0,
            "items_pending": 0,
            "items_recorded": 0,
            "items_failed": 0,
            "items_deduped": 0,
            "links_already_linked": 0,
            "links_low_confidence": 0,
            "links_diary": 0,
            "links_same_old_note": 0,
            "links_min_confidence_pct": min_confidence_pct(link_min_confidence),
            "links_select_on": 1 if link_select_on else 0,
            "links_select_input": 0,
            "links_not_selected": 0,
            "links_select_failed": 0,
        }
        if verify_on:
            self.counts.update(
                pairs_escalated=0, verify_delivered=0, verify_changed=0, verify_incomplete=0, verify_retreat_blocked=0
            )
        # M4d：开关关着时是 None，计数里没有小模型的几个键。
        self.small_model = small_model
        if small_model is not None:
            self.counts.update(small_model_sections=0, small_model_taken=0, small_model_ms=0, small_model_fallback=0)
        self.index_stats: dict[str, int] = {}
        self.proposal_id: str | None = None
        self.ledger = Ledger(run_dir / LEDGER_FILENAME)

    # -- 阶段

    def enter(self, phase: str) -> None:
        now = time.monotonic()
        if self.phase is not None:
            self.phase_seconds[self.phase] = round(now - self.phase_started, 6)
        self.phase, self.phase_started = phase, now
        if self.on_phase is not None:
            self.on_phase(phase)

    def run(self) -> AnalysisResult:
        cache: EmbedCache | None = None
        try:
            self.enter(PHASE_INDEXING)
            self.run_dir.mkdir(parents=True, exist_ok=True)
            if self.judge_cache_on:  # E4a：打不开也不抛，当成没有缓存（见 `JudgeCache`）
                self.judge_cache = JudgeCache(self.live_dir / JUDGE_CACHE_FILENAME)
            cache = EmbedCache(self.live_dir / EMBED_CACHE_FILENAME)
            embedder = CachedEmbedder(self.embed_config, cache, self.ledger, self.job_id)
            self._index(embedder)
            self.enter(PHASE_RECALLING)
            pairs = self._recall(embedder, cache)
            self.enter(PHASE_JUDGING)
            judgments = self._judge(pairs)
            if self.verify_on:
                judgments = self._verify(pairs, judgments)
            self.enter(PHASE_COMPILING)
            self._compile(pairs, judgments)
        except AnalyzeFailed:
            raise
        except Exception as exc:  # noqa: BLE001 - 规则 3：任何中途失败都让整次分析失败
            raise AnalyzeFailed(self.phase or PHASE_INDEXING, self._failure_reason(exc)) from exc
        finally:
            if cache is not None:
                cache.close()
            if self.judge_cache is not None:
                self.judge_cache.close()
        self.enter_end()
        records = self.ledger.records()
        return AnalysisResult(
            job_id=self.job_id,
            note_path=self.note_path,
            proposal_id=self.proposal_id,
            **self.counts,
            phase_seconds=dict(self.phase_seconds),
            total_seconds=round(time.monotonic() - self.started, 6),
            usage=usage_from_ledger(records, prices=self.prices),
            chat_model=self.chat_config.model,
            embed_model=self.embed_config.model,
            prompt_version=self.prompt_version,
            chat_cache_hits=count_cache_hits(records) if self.judge_cache_on else None,
            index_stats=dict(self.index_stats),
            run_dir=str(self.run_dir),
        )

    def enter_end(self) -> None:
        if self.phase is not None:
            self.phase_seconds[self.phase] = round(time.monotonic() - self.phase_started, 6)
            self.phase = None

    def _failure_reason(self, exc: Exception) -> str:
        # 向量服务不可用时 CachedEmbedder 抛 RuntimeError，最后一行向量账本是失败的。
        embedding_rows = [record for record in self.ledger.records() if record.kind == "embedding"]
        if embedding_rows and embedding_rows[-1].status == "failed":
            return FAIL_EMBEDDING_UNAVAILABLE
        return exc.__class__.__name__

    # -- 流程第 2 步：indexing

    def _index(self, embedder: CachedEmbedder) -> None:
        stats = sync_index(self.index_db, self.vault_dir, exclude_dirs=self.exclude_dirs, embedder=embedder)
        self.index_stats = {
            "scanned_notes": stats.scanned_notes,
            "created_notes": stats.created_notes,
            "updated_notes": stats.updated_notes,
            "skipped_unchanged_notes": stats.skipped_unchanged_notes,
            "deleted_notes": stats.deleted_notes,
            "embedded_segments": stats.embedded_segment_count,
            "cached_segments": stats.cached_segment_count,
        }

    # -- 流程第 3 步：recalling

    def _note_version(self, path: str, raw_text: str, resolved: Path) -> NoteVersion:
        """新笔记和候选笔记都走这里；“入库时间”见 `first_add_time_of`。E4a：判断缓存开着时再过一下
        `JudgeCache.first_seen`——这个路径以前见过就用记下的值，没见过就记下这次的值（模块说明）。"""
        first_add_time = first_add_time_of(resolved.stat())
        if self.judge_cache is not None:
            first_add_time = self.judge_cache.first_seen(path, first_add_time)
        return note_version_from_raw(
            note_key=path, path=path, commit="", first_add_time=first_add_time, raw_text=raw_text
        )

    def _candidate_note(self, path: str) -> NoteVersion | None:
        """候选笔记从磁盘读原文来建；路径不规范、出了库目录、读不出来的返回 None（丢掉并计数）。"""
        if not is_canonical_vault_path(path, vault_dir=self.vault_dir):
            return None
        try:
            resolved = resolve_vault_relative(path, vault_root=self.vault_dir)
            raw_text = read_note_text(resolved)
        except (PathContractError, OSError, ValueError):
            return None
        return self._note_version(path, raw_text, resolved)

    def _recall(self, embedder: CachedEmbedder, cache: EmbedCache) -> list[CandidatePair]:
        resolved = self.vault_dir / self.note_path
        raw_text = read_note_text(resolved)
        new_note = self._note_version(self.note_path, raw_text, resolved)
        parsed = parse_new_note_stable(new_note)
        eligible = eligible_sections(parsed.sections_v2)
        picked = eligible[: self.max_sections]
        self.counts["sections_total"] = len(parsed.sections_v2)
        self.counts["sections_eligible"] = len(eligible)
        self.counts["sections_over_limit"] = len(eligible) - len(picked)
        self.counts["sections_recalled"] = len(picked)

        # 线上没有谱系：路径就是笔记标识。不规范的路径也放进来（否则召回直接报错），取出来后再丢。
        lineage_index = {path: path for path in _indexed_note_paths(self.index_db)}
        # 索引已经同步完：笔记表、可当候选的章节表、全库段落的向量矩阵只和这篇笔记有关，建一次，
        # 这篇笔记的每个章节共用，不再每节重读一遍。
        context = (
            build_section_recall_context(
                self.index_db,
                new_note,
                cache=cache,
                model=self.embed_config.model,
                min_candidate_body_chars=MIN_CANDIDATE_BODY_CHARS,
            )
            if picked
            else None
        )
        candidate_notes: dict[str, NoteVersion | None] = {}
        pairs: list[CandidatePair] = []
        for section in picked:
            new_section = section_ref_from_v2(section)
            hits = recall_sections(
                self.index_db,
                new_section,
                new_note,
                lineage_index=lineage_index,
                k=DEFAULT_K_RECALL,
                max_per_note=MAX_CANDIDATES_PER_OLD_NOTE,
                embed_cache=cache,
                embed_model=self.embed_config.model,
                embedder=embedder,
                min_candidate_body_chars=MIN_CANDIDATE_BODY_CHARS,
                context=context,
            )[:DEFAULT_K_EVAL_V2]
            section_pairs = 0
            for hit in hits:
                candidate_section, section_note_path = candidate_section_ref(self.index_db, hit.section_id)
                if section_note_path != hit.note_key:
                    # 防御：召回给的笔记和索引里这一节所属的笔记必须是同一篇（消息里不放路径）。
                    raise ValueError(f"recalled section {hit.section_id} does not belong to its candidate note")
                if section_note_path not in candidate_notes:
                    candidate_notes[section_note_path] = self._candidate_note(section_note_path)
                candidate = candidate_notes[section_note_path]
                if candidate is None:
                    self.counts["candidates_dropped"] += 1
                    continue
                pairs.append(
                    CandidatePair(
                        pair_id=_live_pair_id(
                            self.job_id, new_note.note_key, new_section.section_id,
                            candidate.note_key, candidate_section.section_id,
                        ),
                        dataset_version=LIVE_DATASET_VERSION,
                        source=LIVE_SOURCE,
                        split=LIVE_SPLIT,
                        snapshot_commit="",
                        new_note=new_note,
                        candidate=candidate,
                        new_section=new_section,
                        candidate_section=candidate_section,
                        recall=hit.recall,
                        materials=build_materials_v2(new_note, new_section, candidate, candidate_section),
                    )
                )
                section_pairs += 1
            if section_pairs == 0:
                self.counts["sections_without_candidates"] += 1
        self.counts["candidate_pairs"] = len(pairs)
        return pairs

    # -- 流程第 4 步：judging

    def _judge(self, pairs: list[CandidatePair]) -> list[PairJudgment]:
        groups: dict[tuple[str, str], list[CandidatePair]] = {}
        for pair in pairs:
            assert pair.new_section is not None  # 线上的对一定有两个章节
            groups.setdefault((pair.new_note.note_key, pair.new_section.section_id), []).append(pair)
        group_list = list(groups.values())
        # M4d：开关开着时先让小模型看全部新章节；接走的节（分组的下标 → 这一节各对的判断）不发初判。关着时是空的。
        taken = self._small_model_judge(group_list) if self.small_model is not None and group_list else {}

        # E2：每篇的预算从进入判断阶段算起（M4d：小模型那一步之后）；到点后判断器不再发新请求，在途的请求也在这一刻截止。
        give_up_at = None if self.note_budget_s is None else time.monotonic() + self.note_budget_s
        ctx = RunContext(
            run_id=self.job_id,
            ledger=self.ledger,
            # E3b2：只有初判这一次调用关掉思考。
            chat_config=replace(self.chat_config, thinking=JUDGE_THINKING),
            out_dir=self.run_dir,
            give_up_at=give_up_at,
            judge_cache=self.judge_cache,
            cache_not_before=self.cache_not_before,
        )
        judge = (
            BJudge(system="Bplus", guide=self.guide, prompt_version=GUIDE_PROMPT_VERSION)
            if self.guide is not None
            else BJudge(prompt_version=PROMPT_VERSION)
        )
        judgments: list[PairJudgment] = []
        request_failed_sections = 0
        strong_groups = [group for index, group in enumerate(group_list) if index not in taken]
        strong = iter(self._judge_groups(judge, strong_groups, ctx))
        for index in range(len(group_list)):
            # 按分组原来的顺序收：接走的节用小模型的判断，其余的依次是强模型的。
            group_judgments = taken[index] if index in taken else next(strong)
            self.counts["sections_judged"] += 1
            if any(judgment.status == "failed" for judgment in group_judgments):
                # 没判成的节（坏 JSON、请求失败、超时、预算用完）：计数，不出条目，其余照常（E2）。
                self.counts["judge_failed_sections"] += 1
                if self._chat_call_failed(group_judgments):
                    request_failed_sections += 1
            judgments.extend(group_judgments)
        self.counts["judge_request_failed_sections"] = request_failed_sections
        if strong_groups and request_failed_sections == len(strong_groups):
            # 交给强模型判的节全部因为请求本身失败没判成（一个成功的都没有）：对话服务不可用，整次失败（规则 3）。
            # M4d：只看交给强模型的节——小模型接走了几节也照样失败，不然这次分析会悄悄缺了强模型该判的全部结论；
            # 小模型接走了全部的节（一节都没交给强模型）时不失败。开关关着时交给强模型的就是全部的节，和以前一样。
            raise AnalyzeFailed(PHASE_JUDGING, FAIL_CHAT_UNAVAILABLE)
        return enforce_single_l3(judgments, pairs)

    def _judge_groups(
        self, judge: BJudge, groups: list[list[CandidatePair]], ctx: RunContext
    ) -> list[list[PairJudgment]]:
        """各组交给判断器，结果按 `groups` 的顺序返回（不按完成的先后）。并发上限是 1 或只有一组时就在当前线程里
        一组一组判；否则用线程池同时判（判断器实例只读，账本和轨迹的追加各有锁）。某一组抛异常时，等已经交出去的
        都结束后再往外抛（不取消）。"""
        if self.judge_concurrency <= 1 or len(groups) <= 1:
            return [judge.judge_note(group, ctx) for group in groups]
        workers = min(self.judge_concurrency, len(groups))
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="relation-judge") as pool:
            futures = [pool.submit(judge.judge_note, group, ctx) for group in groups]
            return [future.result() for future in futures]

    def _chat_call_failed(self, judgments: list[PairJudgment]) -> bool:
        call_ids = {call_id for judgment in judgments for call_id in judgment.call_ids}
        status_by_call = {record.call_id: record.status for record in self.ledger.records()}
        return any(status_by_call.get(call_id) == "failed" for call_id in call_ids)

    # -- M4d：小模型分流（开关开着时，在初判之前）

    def _small_model_judge(self, groups: list[list[CandidatePair]]) -> dict[int, list[PairJudgment]]:
        """全部新章节交给小模型（`small_model_scorer.route_note`），返回接走的节：分组的下标 → 这一节各对的判断。

        任何问题（`SmallModelUnavailable` 的各种原因，或别的异常——按 `score_failed` 算）都退回强模型：返回空的，
        原因的编号记进 `small_model_fallback`，不往外抛。计数见 `AnalysisResult`。"""
        assert self.small_model is not None
        started = time.monotonic()
        try:
            routes = small_model_scorer.route_note(
                [[(pair.pair_id, *small_model_pair_texts(pair)) for pair in group] for group in groups],
                model_dir=self.small_model.model_dir,
                rule=self.small_model.rule,
                idle_s=self.small_model.idle_s,
                limit_s=small_model_scorer.DEFAULT_SCORE_LIMIT_S,
            )
        except Exception as exc:  # noqa: BLE001 - M4d：小模型的任何问题都退回强模型，不让分析失败
            reason = exc.reason if isinstance(exc, SmallModelUnavailable) else FALLBACK_SCORE_FAILED
            self.counts["small_model_fallback"] = fallback_code(reason)
            return {}
        finally:
            self.counts["small_model_ms"] = round((time.monotonic() - started) * 1000)
        self.counts["small_model_sections"] = len(groups)
        taken = {
            index: [
                self._small_model_judgment(pair, conclusion, confidence)
                for pair, (conclusion, confidence) in zip(group, route)
            ]
            for index, (group, route) in enumerate(zip(groups, routes))
            if route is not None
        }
        self.counts["small_model_taken"] = len(taken)
        return taken

    def _small_model_judgment(self, pair: CandidatePair, conclusion: str, confidence: float) -> PairJudgment:
        """小模型对一对的判断：关系是不动或互链，把握是校准后的概率，没有证据和调用；理由是固定的一句（模块说明）。"""
        return PairJudgment(
            run_id=self.job_id,
            system="D",
            pair_id=pair.pair_id,
            new_note_key=pair.new_note.note_key,
            relation=conclusion,
            confidence=confidence,
            status="ok",
            flags=[SMALL_MODEL_FLAG],
            reason=SMALL_MODEL_LINK_REASON if conclusion == Relation.LINK.value else SMALL_MODEL_NONE_REASON,
        )

    # -- E3b2：verifying（开关开着时，在判断之后、整理之前）

    def _verify(self, pairs: list[CandidatePair], judgments: list[PairJudgment]) -> list[PairJudgment]:
        """送去查证的对（`should_escalate`，默认门槛）用查证的判断换掉初判，再过一遍单 L3 规则；照评测的
        `verify.verify_run` 写（同一个查证器、同一条送检规则、同一个“改判”的算法），只是几对同时查。M4d：小模型接住的
        对（带 `small_model` 标记）不送。

        没有要查的对时什么都不做（不进 `verifying` 阶段）。每一对的轨迹（带最终的关系和标记）追加到这次分析的
        `trajectories.jsonl`，查证的每次调用进这次分析的账本（`RunContext.ledger`），计数见 `AnalysisResult`。"""
        pair_by_id = {pair.pair_id: pair for pair in pairs}
        # M4d：小模型接住的对是定论，不送查证（`should_escalate` 本身不改，评测脚本也用它）。
        escalated = [
            (pair_by_id[judgment.pair_id], judgment)
            for judgment in judgments
            if SMALL_MODEL_FLAG not in judgment.flags and should_escalate(judgment)
        ]
        self.counts["pairs_escalated"] = len(escalated)
        if not escalated:
            return judgments

        self.enter(PHASE_VERIFYING)
        verifier = Verifier(
            "C",
            self.guide if self.guide is not None else _empty_guide(),
            vault=LiveVault(self.vault_dir, self.exclude_dirs, hidden_paths=[self.note_path]),
            guarded=True,
            pair_deadline_s=self.verify_deadline_s,
            upstream_prompt_version=self.prompt_version,
        )
        # 查证的每一步带推理：用没有关掉思考的那份配置（每次调用的截止照旧）；不受判断阶段的每篇预算管。
        ctx = RunContext(
            run_id=self.job_id,
            ledger=self.ledger,
            chat_config=self.chat_config,
            out_dir=self.run_dir,
            judge_cache=self.judge_cache,
            cache_not_before=self.cache_not_before,
        )
        outcomes = self._check_pairs(verifier, escalated, ctx)

        replaced = {pair.pair_id: outcome.judgment for (pair, _initial), outcome in zip(escalated, outcomes)}
        final = enforce_single_l3([replaced.get(judgment.pair_id, judgment) for judgment in judgments], pairs)
        final_by_pair = {judgment.pair_id: judgment for judgment in final}
        lines: list[str] = []
        for (pair, initial), outcome in zip(escalated, outcomes):
            judgment = final_by_pair[pair.pair_id]
            changed = outcome.delivered and judgment.relation != initial.relation
            blocked = outcome.trajectory.get("guard") == RETREAT_UNSUPPORTED_FLAG
            self.counts["verify_delivered"] += outcome.delivered
            self.counts["verify_incomplete"] += not outcome.delivered
            self.counts["verify_changed"] += changed
            self.counts["verify_retreat_blocked"] += blocked
            if outcome.delivered and not blocked:
                self.verified_initial[pair.pair_id] = initial
            trajectory = {
                **outcome.trajectory,
                "final": {
                    "relation": judgment.relation.value,
                    "confidence": judgment.confidence,
                    "changed": changed,
                    "flags": list(judgment.flags),
                    "evidence": [item.model_dump() for item in judgment.evidence],
                    "reason": judgment.reason,
                },
            }
            lines.append(json.dumps(trajectory, ensure_ascii=False, default=str) + "\n")
        with _TRAJECTORY_LOCK, (self.run_dir / TRAJECTORIES_FILENAME).open("a", encoding="utf-8") as handle:
            handle.writelines(lines)
        return final

    def _check_pairs(
        self, verifier: Verifier, escalated: list[tuple[CandidatePair, PairJudgment]], ctx: RunContext
    ) -> list[Outcome]:
        """各对交给查证器，结果按 `escalated` 的顺序返回。线程池的写法和并发上限同 `_judge_groups`（查证器和
        `LiveVault` 可以在线程间共用）。某一对抛了意外的异常时按“没交结果”收尾（查证器自己的规则：合并或取代退成互链、
        标 `verify_incomplete`），轨迹的 `stop_reason` 记 `exception`、`error` 只记异常类名，不让这次分析失败。"""

        def check(item: tuple[CandidatePair, PairJudgment]) -> Outcome:
            pair, initial = item
            try:
                return verifier.check(pair, initial, ctx)
            except Exception as exc:  # noqa: BLE001 - E3b2：查证不让这次分析失败
                trajectory = _trajectory_head(pair, initial, ctx, "C")
                trajectory.update(
                    stop_reason="exception", error=exc.__class__.__name__, steps=[], result=None, call_ids=[], calls=0
                )
                return Outcome(_incomplete_judgment(initial, ctx=ctx, system="C", call_ids=[]), trajectory, False)

        if self.judge_concurrency <= 1 or len(escalated) <= 1:
            return [check(item) for item in escalated]
        workers = min(self.judge_concurrency, len(escalated))
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="relation-verify") as pool:
            futures = [pool.submit(check, item) for item in escalated]
            return [future.result() for future in futures]

    def _item_evidence(self, judgment: PairJudgment) -> list[ItemEvidence]:
        """条目的证据（E3b2 卡第 3 节）。查证交了结果、没被防线拦下的对：按出处归边（`item_evidence_from_verifier`）；
        归完一条都不剩、而最终的关系和初判相同时，用初判的证据。别的（初判、没交结果的、被防线拦下维持初判的）：证据
        本来就是初判的，照旧按 `source` 归边。"""
        initial = self.verified_initial.get(judgment.pair_id)
        if initial is None:
            return item_evidence_from(judgment.evidence)
        mapped = item_evidence_from_verifier(judgment.evidence)
        if not mapped and judgment.relation == initial.relation:
            return item_evidence_from(initial.evidence)
        return mapped

    # -- 流程第 5 步：compiling

    def _compile(self, pairs: list[CandidatePair], judgments: list[PairJudgment]) -> None:
        pair_by_id = {pair.pair_id: pair for pair in pairs}
        judged: list[JudgedPair] = []
        for judgment in judgments:
            if judgment.status != "ok":
                self.counts["judge_failed_pairs"] += 1
                continue
            if UNJUDGED_FLAGS.intersection(judgment.flags):
                self.counts["judge_unjudged_pairs"] += 1
                continue
            pair = pair_by_id[judgment.pair_id]
            assert pair.new_section is not None and pair.candidate_section is not None
            judged.append(
                JudgedPair(
                    relation=judgment.relation.value,
                    new_section=section_input_from(pair.new_section, note_path=pair.new_note.path),
                    old_section=section_input_from(pair.candidate_section, note_path=pair.candidate.path),
                    confidence=judgment.confidence,
                    reason=judgment.reason,
                    evidence=self._item_evidence(judgment),
                )
            )
        if not judged:
            return

        note_texts = self._current_note_texts(judged)
        # W13 第一遍 + 取舍（E4a 起在去重之前、不读库，所以也在打开产品库之前）：取舍的请求只由这次的判断决定。
        # 开关关着时什么都不做（None）。
        outcome = self._select_links(judged, note_texts) if self.link_select_on else None
        db_path = initialize_index_db(self.settings.index_db_path, settings=self.settings)
        connection = connect_sqlite(db_path)
        try:
            # 第二遍：去重、规则、编译、存库在同一个写事务里，读到的去重结果到存进去之间不会有别的写入插进来。
            connection.execute("BEGIN IMMEDIATE")
            try:
                kept, dropped = filter_new_pairs(connection, judged)
                self.counts["items_deduped"] = len(dropped)
                kept = self._apply_link_rules(kept, note_texts, occupied_old_notes=_proposed_link_old_notes(dropped))
                kept = self._apply_link_selection(kept, outcome)
                if kept:
                    proposal = build_relation_proposal(
                        proposal_id=self.new_proposal_id(),
                        new_note_path=self.note_path,
                        note_texts=note_texts,
                        pairs=kept,
                        analysis_run_id=self.job_id,
                    )
                    save_relation_proposal(connection, proposal=proposal, thread_id=self.job_id)
                    self.proposal_id = proposal.proposal_id
                    statuses = [item.status for item in proposal.items]
                    self.counts["items_pending"] = statuses.count(ItemStatus.PENDING)
                    self.counts["items_recorded"] = statuses.count(ItemStatus.RECORDED)
                    self.counts["items_failed"] = statuses.count(ItemStatus.FAILED)
                connection.commit()
            except BaseException:
                connection.rollback()
                raise
        finally:
            connection.close()

    def _apply_link_rules(
        self,
        pairs: list[JudgedPair],
        note_texts: Mapping[str, str],
        *,
        occupied_old_notes: frozenset[str] = frozenset(),
        count: bool = True,
    ) -> list[JudgedPair]:
        """W11 的四条规则（只管互链）：返回留下的章节对（顺序不变），去掉的按规则记进计数、不建条目。
        `occupied_old_notes` 见 `_proposed_link_old_notes`。`count=False`（W13 的第一遍）时不记计数。"""
        result = apply_link_rules(
            [self._link_candidate(pair, note_texts) for pair in pairs],
            min_confidence=self.link_min_confidence,
            occupied_old_notes=occupied_old_notes,
        )
        if count:
            self.counts["links_already_linked"] = result.already_linked
            self.counts["links_low_confidence"] = result.low_confidence
            self.counts["links_diary"] = result.diary
            self.counts["links_same_old_note"] = result.same_old_note
        return [pair for pair, keep in zip(pairs, result.keep) if keep]

    def _select_links(self, judged: list[JudgedPair], note_texts: Mapping[str, str]) -> _LinkSelectOutcome:
        """W13 第一遍 + 取舍（开关开着时调）。

        E4a 起第一遍在去重之前、不读库：全部判出来的章节对过一遍四条规则（`occupied_old_notes` 为空——不看已有提案，
        不记计数），留下的互链整篇调一次 `select_links`（带判断缓存）。这样取舍的输入不取决于数据库里已有的提案，同样的
        笔记得到同样的请求。取舍里的任何异常都当成失败，不往外抛。"""
        try:
            kept = self._apply_link_rules(judged, note_texts, count=False)
            links = [pair for pair in kept if Relation(pair.relation) == Relation.LINK]
            if not links:
                return _LinkSelectOutcome(failed=False)
            self.counts["links_select_input"] = len(links)
            selection = select_links(
                [_link_to_select(pair) for pair in links],
                chat_config=self.chat_config,
                ledger=self.ledger,
                run_id=self.job_id,
                new_note_key=self.note_path,
                out_dir=self.run_dir,
                thinking=self.link_select_thinking,
                cache=self.judge_cache,
                cache_not_before=self.cache_not_before,
            )
            if selection.status != STATUS_OK or len(selection.verdicts) != len(links):
                return _LinkSelectOutcome(failed=True)
            return _LinkSelectOutcome(
                failed=False,
                verdicts={pair_dedup_key(pair): verdict for pair, verdict in zip(links, selection.verdicts)},
            )
        except Exception:  # noqa: BLE001 - W13：取舍的任何失败都退回规则版，不让分析失败
            return _LinkSelectOutcome(failed=True)

    def _apply_link_selection(self, pairs: list[JudgedPair], outcome: _LinkSelectOutcome | None) -> list[JudgedPair]:
        """W13 第二遍：把取舍的结论套到过了去重和规则的章节对上（顺序不变）。只动互链；合并、取代、不动原样通过。

        - 开关关着（None）：原样返回。
        - 取舍失败：原样返回（规则版，`reason` 还是判断器的理由），`links_select_failed = 1`。
        - 取舍成功：结论是留的，`reason` 换成那一句话；不留的、万一没有结论的不建条目，记进 `links_not_selected`。
          按去重指纹对应，不按下标（第二遍去重之后留下的比第一遍少）。E4a 起第一遍在去重之前，第二遍留下的互链都是
          第一遍问过的（模块说明）；没有结论的只剩同一批里去重指纹相同、把握不同的几对这类极少的情形。"""
        if outcome is None:
            return pairs
        if outcome.failed:
            self.counts["links_select_failed"] = 1
            return pairs
        result: list[JudgedPair] = []
        for pair in pairs:
            if Relation(pair.relation) != Relation.LINK:
                result.append(pair)
                continue
            verdict = outcome.verdicts.get(pair_dedup_key(pair))
            sentence = verdict.sentence if verdict is not None else None
            if sentence is None:
                self.counts["links_not_selected"] += 1
                continue
            result.append(replace(pair, reason=sentence))
        return result

    @staticmethod
    def _link_candidate(pair: JudgedPair, note_texts: Mapping[str, str]) -> LinkCandidate:
        """P1 两个方向都看：新笔记链到旧笔记，或旧笔记链到新笔记。旧笔记读不出来（不在 `note_texts` 里）时
        算“没有链接”，照旧交给编译器（它记成 `note_missing`）。"""
        relation = Relation(pair.relation).value
        new_path, old_path = pair.new_section.note_path, pair.old_section.note_path
        new_text, old_text = note_texts.get(new_path), note_texts.get(old_path)
        already_linked = (
            relation == Relation.LINK.value
            and new_text is not None
            and old_text is not None
            and (note_links_to(new_text, new_path, old_path) or note_links_to(old_text, old_path, new_path))
        )
        return LinkCandidate(
            relation=relation,
            new_note_path=new_path,
            old_note_path=old_path,
            confidence=pair.confidence,
            already_linked=already_linked,
        )

    def _current_note_texts(self, judged: list[JudgedPair]) -> dict[str, str]:
        """涉及笔记的当前全文。新笔记读不出来整次失败；旧笔记读不出来就不放，编译器把条目记成 `note_missing`。"""
        try:
            texts = {self.note_path: read_note_text(self.vault_dir / self.note_path)}
        except (OSError, ValueError) as exc:
            raise AnalyzeFailed(PHASE_COMPILING, FAIL_NEW_NOTE_UNREADABLE) from exc
        for path in sorted({pair.old_section.note_path for pair in judged}):
            try:
                texts[path] = read_note_text(resolve_vault_relative(path, vault_root=self.vault_dir))
            except (PathContractError, OSError, ValueError):
                continue
        return texts


# ---------------------------------------------------------------- 小工具


@contextmanager
def _parse_root(live_dir: Path) -> Iterator[None]:
    """分析期间让 `relation_paths.shared_dir()` 指到 `<live_dir>/shared`（见模块说明），结束后还原。"""
    previous = os.environ.get(_REPLAY_DIR_ENV)
    os.environ[_REPLAY_DIR_ENV] = str(live_dir)
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop(_REPLAY_DIR_ENV, None)
        else:
            os.environ[_REPLAY_DIR_ENV] = previous


def _max_sections_per_note(env: Mapping[str, str]) -> int:
    raw = (env.get(ENV_MAX_SECTIONS) or "").strip()
    if not raw:
        return DEFAULT_MAX_SECTIONS_PER_NOTE
    try:
        value = int(raw)
    except ValueError as exc:
        raise AnalyzeRejected(REJECT_INVALID_MAX_SECTIONS) from exc
    if value < 1:
        raise AnalyzeRejected(REJECT_INVALID_MAX_SECTIONS)
    return value


def _judge_concurrency(env: Mapping[str, str]) -> int:
    """E2 `KS_RELATION_JUDGE_CONCURRENCY`：空着是默认值；不是正整数就拒绝（写法照 `_max_sections_per_note`）。"""
    raw = (env.get(ENV_JUDGE_CONCURRENCY) or "").strip()
    if not raw:
        return DEFAULT_JUDGE_CONCURRENCY
    try:
        value = int(raw)
    except ValueError as exc:
        raise AnalyzeRejected(REJECT_INVALID_JUDGE_CONCURRENCY) from exc
    if value < 1:
        raise AnalyzeRejected(REJECT_INVALID_JUDGE_CONCURRENCY)
    return value


def _seconds_or_off(env: Mapping[str, str], name: str, default: float, reject_reason: str) -> float | None:
    """E2 的调用截止时间、每篇预算：空着是 `default`；`off`（不分大小写）是不设上限（None）；
    否则必须是有限的正数（秒），不是就拒绝。"""
    raw = (env.get(name) or "").strip()
    if not raw:
        return default
    if raw.lower() == LIMIT_OFF_VALUE:
        return None
    try:
        value = float(raw)
    except ValueError as exc:
        raise AnalyzeRejected(reject_reason) from exc
    if not math.isfinite(value) or value <= 0:
        raise AnalyzeRejected(reject_reason)
    return value


def _link_to_select(pair: JudgedPair) -> LinkToSelect:
    """W13：一对互链 → 取舍的输入。只有两个章节的位置和正文，不带判断器的理由和把握（免得带着它的结论走）。"""
    return LinkToSelect(
        new_note_path=pair.new_section.note_path,
        new_heading_path=pair.new_section.heading_path,
        new_text=pair.new_section.text,
        old_note_path=pair.old_section.note_path,
        old_heading_path=pair.old_section.heading_path,
        old_text=pair.old_section.text,
    )


def _link_select_on(env: Mapping[str, str]) -> bool:
    """W13 的开关 `KS_RELATION_LINK_SELECT`：空着、on、1、true 是开；off、0、false 是关；不分大小写；别的值拒绝。"""
    raw = (env.get(ENV_LINK_SELECT) or "").strip().lower()
    if raw in LINK_SELECT_ON_VALUES:
        return True
    if raw in LINK_SELECT_OFF_VALUES:
        return False
    raise AnalyzeRejected(REJECT_INVALID_LINK_SELECT)


def _link_select_thinking(env: Mapping[str, str]) -> str | None:
    """E3a 的开关 `KS_RELATION_LINK_SELECT_THINKING`：on 是带思考（None，请求和以前相同）；off 是取舍那一次
    调用关掉思考（`"disabled"`）；空着时是 `DEFAULT_LINK_SELECT_THINKING`；不分大小写；别的值拒绝（写法照
    `_link_select_on`）。"""
    raw = (env.get(ENV_LINK_SELECT_THINKING) or "").strip().lower()
    if not raw:
        return DEFAULT_LINK_SELECT_THINKING
    if raw == LINK_SELECT_THINKING_ON_VALUE:
        return None
    if raw == LINK_SELECT_THINKING_OFF_VALUE:
        return THINKING_DISABLED
    raise AnalyzeRejected(REJECT_INVALID_LINK_SELECT_THINKING)


def _verify_on(env: Mapping[str, str]) -> bool:
    """E3b2 的开关 `KS_RELATION_VERIFY`：空着、on 是开；off 是关；不分大小写；别的值拒绝（写法照 `_link_select_on`）。"""
    raw = (env.get(ENV_VERIFY) or "").strip().lower()
    if raw in VERIFY_ON_VALUES:
        return True
    if raw == VERIFY_OFF_VALUE:
        return False
    raise AnalyzeRejected(REJECT_INVALID_VERIFY)


def _judge_cache_on(env: Mapping[str, str]) -> bool:
    """E4a 的开关 `KS_RELATION_JUDGE_CACHE`：空着、on 是开；off 是关；不分大小写；别的值拒绝（写法照 `_verify_on`）。"""
    raw = (env.get(ENV_JUDGE_CACHE) or "").strip().lower()
    if raw in JUDGE_CACHE_ON_VALUES:
        return True
    if raw == JUDGE_CACHE_OFF_VALUE:
        return False
    raise AnalyzeRejected(REJECT_INVALID_JUDGE_CACHE)


def _small_model_settings(env: Mapping[str, str]) -> SmallModelSettings | None:
    """M4d 的开关 `KS_RELATION_SMALL_MODEL`：空着、off 是关（None，另外三个变量不读）；on 是开；不分大小写；别的值拒绝
    （写法照 `_verify_on`，默认值相反）。开着时：模型目录 `KS_RELATION_SMALL_MODEL_DIR`（空着是 None，分析时退回强模型）；
    接法 `KS_RELATION_SMALL_MODEL_RULE`（空着是 `none_link`，不分大小写，不是 `none_link` / `none_only` 就拒绝）；空闲
    释放 `KS_RELATION_SMALL_MODEL_IDLE_S`（空着是 300 秒，不是有限的正数就拒绝）。"""
    raw = (env.get(ENV_SMALL_MODEL) or "").strip().lower()
    if raw in SMALL_MODEL_OFF_VALUES:
        return None
    if raw != SMALL_MODEL_ON_VALUE:
        raise AnalyzeRejected(REJECT_INVALID_SMALL_MODEL)
    rule = (env.get(ENV_SMALL_MODEL_RULE) or "").strip().lower() or DEFAULT_SMALL_MODEL_RULE
    if rule not in SMALL_MODEL_RULES:
        raise AnalyzeRejected(REJECT_INVALID_SMALL_MODEL)
    idle_raw = (env.get(ENV_SMALL_MODEL_IDLE) or "").strip()
    idle_s = small_model_scorer.DEFAULT_IDLE_S
    if idle_raw:
        try:
            idle_s = float(idle_raw)
        except ValueError as exc:
            raise AnalyzeRejected(REJECT_INVALID_SMALL_MODEL) from exc
        if not math.isfinite(idle_s) or idle_s <= 0:
            raise AnalyzeRejected(REJECT_INVALID_SMALL_MODEL)
    model_dir = (env.get(ENV_SMALL_MODEL_DIR) or "").strip()
    return SmallModelSettings(model_dir=Path(model_dir).expanduser() if model_dir else None, rule=rule, idle_s=idle_s)


def _active_guide(live_dir: Path) -> dict[str, Any] | None:
    """E3b2：生效的规范（`<线上数据目录>/guide/guide.json`），没有时为 None。文件在、但读不了或不合格就拒绝
    （`invalid_guide`）：不悄悄退回不带规范的判断——用户以为规范在生效而其实没有，比报错更糟。"""
    try:
        return load_active_guide(live_dir)
    except ValueError as exc:
        raise AnalyzeRejected(REJECT_INVALID_GUIDE) from exc


def _empty_guide() -> dict[str, Any]:
    """没有生效的规范时查证用的空规范：没有文件夹说明、没有规则（`vault` 的三项是空字符串和 0）。"""
    return {"vault": {"until_commit": "", "commits_scanned": 0, "notes": 0}, "kinds": [], "rules": []}


def _proposed_link_old_notes(dropped: Sequence[DroppedPair]) -> frozenset[str]:
    """W11 P4 的“已经提过”：被去重拦下（`already_proposed`）、这次又判成互链的那些对的旧笔记路径。

    去重指纹里带关系，所以命中的已有条目也是互链（待审的、批准过的、写进去的、拒绝过的都算）：这两篇之间
    已经提过一条互链，而且那两节没变，这次对同一篇旧笔记的别的互链不再提。同一批里重复的（`duplicate_in_batch`）
    不算。"""
    return frozenset(
        drop.pair.old_section.note_path
        for drop in dropped
        if drop.reason == "already_proposed" and Relation(drop.pair.relation) == Relation.LINK
    )


def _link_min_confidence(env: Mapping[str, str]) -> float:
    """W11 P2 的门槛：空着是 0.6；不是数、小于 0、大于 1（含 NaN、无穷）都拒绝。"""
    raw = (env.get(ENV_LINK_MIN_CONFIDENCE) or "").strip()
    if not raw:
        return DEFAULT_LINK_MIN_CONFIDENCE
    try:
        value = float(raw)
    except ValueError as exc:
        raise AnalyzeRejected(REJECT_INVALID_LINK_MIN_CONFIDENCE) from exc
    if math.isnan(value) or not 0.0 <= value <= 1.0:
        raise AnalyzeRejected(REJECT_INVALID_LINK_MIN_CONFIDENCE)
    return value


def _indexed_note_paths(db: Path) -> list[str]:
    connection = sqlite3.connect(db)
    try:
        return [row[0] for row in connection.execute("SELECT path FROM note ORDER BY path;")]
    finally:
        connection.close()


def _live_pair_id(
    job_id: str, new_key: str, new_section_id: str, candidate_key: str, candidate_section_id: str
) -> str:
    """`"p_" + sha1(新笔记|新章节|候选笔记|候选章节|任务号)[:12]`：和回放的 pair_id 同一种写法，
    快照提交那一格换成任务号（线上没有提交）。pair_id 不进判断器的输入。"""
    raw = f"{new_key}|{new_section_id}|{candidate_key}|{candidate_section_id}|{job_id}"
    return f"p_{hashlib.sha1(raw.encode('utf-8')).hexdigest()[:12]}"


def _usage_totals(records: Sequence[UsageRecord], prices: Mapping[str, Any]) -> UsageTotals:
    cost = 0.0
    priced = unpriced = 0
    for record in records:
        value = cost_of(record, prices)  # type: ignore[arg-type]
        if value is None:
            unpriced += 1
            continue
        priced += 1
        cost += value
    return UsageTotals(
        calls=len(records),
        failed_calls=sum(1 for record in records if record.status == "failed"),
        input_tokens=sum(record.input_tokens for record in records),
        cached_input_tokens=sum(record.cached_input_tokens for record in records),
        output_tokens=sum(record.output_tokens for record in records),
        cost=round(cost, 6),
        priced_calls=priced,
        unpriced_calls=unpriced,
    )
