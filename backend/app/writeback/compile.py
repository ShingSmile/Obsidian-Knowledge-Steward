"""把“哪两个章节是什么关系”编译成关系提案（W6a）：关系 → 补丁、合并稿、去重。

只做确定性的那一半：不读盘、不连库（`filter_new_pairs` 只读）、不调模型，同样的输入得到同样的输出。
标记的措辞和位置照 W2 卡第 4 节；规则编号指 W6a 卡“任务方案与取舍”。

几处要先知道的：
- 定位靠章节正文在笔记里的位置（规则 2），解析器给的行号只在多处相同时用来挑一处。
- “自己的标题”按 `heading_path` 找（规则 6.5.1，替换 2.4）：解析器会把一级标题和导语拼到第一个
  二到四级章节前面，相邻小章节会并成一个；自己的标题前面的行是“前缀”，补丁不碰它（6.5.2）。
- 属性区不算章节内容（6.5.3）：定位到的范围盖住属性区时，起点挪到属性区结尾之后。
- 互链不把判断依据写进笔记（6.6.1）：模板是 `相关：T(对方){{draft}}`，初稿是空串；审批面板要加说明时
  拼成 `" —— 说明"`。这个约定编译器不校验。
- 并在一起的几个小章节（6.6.2）：取代和“已合并到”的标记写明范围“从“甲”到“丙”这几节”。
- 属性区和代码围栏的判定逐条移植自插件执行器 `plugin/src/writeback/stepExecutor.ts`
  （`detectFrontmatter`、`computeFenceOpenAfter`、`originalInsertionGap`、`checkSafePositions`），
  正则也逐字移植（JS 的 `.` 不匹配 \\n \\r U+2028 U+2029，`$` 只匹配串尾）。
  编译器认为安全的位置，执行器一定也接受；判定不改宽也不改窄。
- 多行 `%% %%` 注释、`$$` 公式块、HTML 块没有当成不安全位置：执行器也没有，这里照它（W2 卡 14.3）。
- 编译失败的条目留在提案里，状态 `failed`，`status_detail` 写原因，不带操作、不带稿子。
  按下面的顺序检查，报第一个不满足的（`relation = none` 不检查，直接 `recorded`）：
    new_note_mismatch       新章节不在 `new_note_path` 这篇笔记里（本卡补定）
    same_note               新旧两节在同一篇笔记里（规则 1.3）
    note_missing            `note_texts` 里缺涉及的笔记（规则 1.4）
    locate_failed:new|old   章节正文在笔记里找不到、为空、多处相同而离 `start_line` 最近的不止一处、
                            多处相同又没有行号提示（`start_line <= 0`），或去掉属性区后没有内容
                            （规则 2.2、2.3、6.5.3、6.5.4）
    unlinkable_path         要链接的笔记路径里有 # | ^ [ ]（规则 4）
    empty_old_section       合并时旧章节有标题但没有正文（规则 4.1）
    no_safe_position        插入点或替换范围落在属性区、代码围栏里（规则 3）；合并稿结尾留着没闭合的
                            代码围栏（本卡补定）
    invalid_op:<规则短名>   `render_ops` 校验不过，短名取 `WritebackValidationError.rule`（规则 4.5）
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
import re
import sqlite3
from typing import Any

from app.contracts.workflow import RiskLevel
from app.contracts.writeback import (
    ItemEvidence,
    ItemStatus,
    NoteFingerprint,
    NoteRole,
    OpKind,
    OpPrimitive,
    ProposalItem,
    ProposalStatus,
    Relation,
    RelationProposal,
    SectionSnapshot,
    WritebackOp,
)
from app.writeback.fingerprint import (
    LogicalLine,
    dedup_key,
    derive_op_id,
    fingerprint,
    is_blank_line,
    is_marker_line,
    logical_lines,
    marker_token,
    physical_lines,
)
from app.writeback.ops import DRAFT_PLACEHOLDER, WritebackValidationError, render_ops
from app.writeback.store import DedupHit, find_items_by_dedup_keys


# ---------------------------------------------------------------- 常量

DETAIL_NEW_NOTE_MISMATCH = "new_note_mismatch"
DETAIL_SAME_NOTE = "same_note"
DETAIL_NOTE_MISSING = "note_missing"
DETAIL_LOCATE_FAILED_NEW = "locate_failed:new"
DETAIL_LOCATE_FAILED_OLD = "locate_failed:old"
DETAIL_UNLINKABLE_PATH = "unlinkable_path"
DETAIL_EMPTY_OLD_SECTION = "empty_old_section"
DETAIL_NO_SAFE_POSITION = "no_safe_position"
DETAIL_INVALID_OP_PREFIX = "invalid_op:"

# 规则 6.6.1：互链的初稿是空串（空串时渲染出来是“相关：[[…]] 标记串”，链接和标记之间正好一个空格）。
LINK_DRAFT_INITIAL = ""
MERGE_SOURCE_LINE = "以下并入自 {target}："

# 规则 6.2：这些状态的已有条目拦住同一个去重指纹；stale / failed / skipped 不拦。
BLOCKING_DEDUP_STATUSES: tuple[ItemStatus, ...] = (
    ItemStatus.PENDING,
    ItemStatus.APPROVED,
    ItemStatus.APPLIED,
    ItemStatus.PARTIAL,
    ItemStatus.REJECTED,
    ItemStatus.RECORDED,
)

_RISK_BY_RELATION = {
    Relation.MERGE: RiskLevel.HIGH,
    Relation.SUPERSEDE: RiskLevel.HIGH,
    Relation.LINK: RiskLevel.LOW,
    Relation.NONE: RiskLevel.LOW,
}

# 规则 2.4：最多 3 个空格缩进，1–6 个 #，后面是空白（空格、制表符）或行尾。
HEADING_RE = re.compile(r" {0,3}(#{1,6})(?:[ \t]|\Z)")
# 规则 4：标题文本或笔记路径里有这些字符，`[[…]]` 会被弄坏。
LINK_BREAKING_CHARS = frozenset("#|^[]")

# 以下三个正则逐字移植自 stepExecutor.ts（FRONTMATTER_OPEN / FENCE_OPEN / FENCE_CLOSE），用 re.match。
# JS 的 `.` 不匹配 \n \r U+2028 U+2029，`$`（没有 m 标志）只匹配串尾，所以写成 [^\n\r  ] 和 \Z。
FRONTMATTER_OPEN_RE = re.compile(r"---[ \t]*\Z")
FRONTMATTER_CLOSE = "---"
FENCE_OPEN_RE = re.compile(
    "[ \\t>]*(?:(?:[-+*]|[0-9]{1,9}[.)])[ \\t]+)?(`{3,}|~{3,})([^\\n\\r  ]*)\\Z"
)
FENCE_CLOSE_RE = re.compile(r"[ \t>]*(`{3,}|~{3,})[ \t]*\Z")


# ---------------------------------------------------------------- 输入

@dataclass(frozen=True)
class SectionInput:
    """一个章节：解析器的 `SectionV2` 里用得到的几个字段。`start_line` 是物理行号，只在多处相同时用。"""

    note_path: str
    text: str
    heading_path: str | None = None
    section_id: str | None = None
    start_line: int = 0
    end_line: int = 0


@dataclass(frozen=True)
class JudgedPair:
    """一次判断的结果：新章节和旧章节是什么关系。`evidence` 的元素是 `ItemEvidence`（或同字段的 dict）。"""

    relation: Relation | str
    new_section: SectionInput
    old_section: SectionInput
    confidence: float | None = None
    reason: str | None = None
    evidence: Sequence[ItemEvidence | Mapping[str, Any]] = ()


@dataclass(frozen=True)
class DroppedPair:
    """`filter_new_pairs` 拦下的一对。

    `reason`：`already_proposed`（库里已有拦得住的条目，`hits` 是命中的条目，含条目号、提案号、状态，
    最早的在前）或 `duplicate_in_batch`（同一批里前面已有同一个去重指纹，`duplicate_of` 是那一对的下标）。
    `index` 是这一对在输入里的下标。
    """

    index: int
    pair: JudgedPair
    dedup_key: str
    reason: str
    hits: tuple[DedupHit, ...] = ()
    duplicate_of: int | None = None


# ---------------------------------------------------------------- 对外函数

def build_relation_proposal(
    *,
    proposal_id: str,
    new_note_path: str,
    note_texts: Mapping[str, str],
    pairs: Iterable[JudgedPair],
    summary: str | None = None,
    analysis_run_id: str | None = None,
    created_at: datetime | None = None,
) -> RelationProposal:
    """把一批判断结果编译成一份关系提案（规则 1–5）。

    `note_texts` 是“笔记路径 → 当前全文”，由调用方读盘；指纹和补丁都按这份文本算。
    本函数不读盘、不连库、不调模型；给定 `created_at` 时同样的输入得到同样的输出
    （`created_at` 为空时取当前 UTC 时间，这是唯一不确定的地方）。
    """
    if created_at is None:
        created_at = datetime.now(timezone.utc)
    views: dict[str, _NoteView] = {}

    def view_of(path: str) -> _NoteView:
        if path not in views:
            views[path] = _NoteView(note_texts[path])
        return views[path]

    items = [
        _compile_item(
            proposal_id=proposal_id,
            ordinal=ordinal,
            new_note_path=new_note_path,
            note_texts=note_texts,
            view_of=view_of,
            pair=pair,
        )
        for ordinal, pair in enumerate(pairs)
    ]

    # 规则 1.8：新笔记一定有；每篇至少有一个待审条目的旧笔记各一条。顺序和存储层读回时一致
    # （新笔记在前，旧笔记按路径），存进去再读出来相等。
    notes: list[NoteFingerprint] = []
    if new_note_path in note_texts:
        notes.append(
            NoteFingerprint(
                note_path=new_note_path,
                role=NoteRole.NEW,
                base_fingerprint=fingerprint(note_texts[new_note_path]),
            )
        )
    pending_old_paths = sorted(
        {item.old_section.note_path for item in items if item.status == ItemStatus.PENDING}
    )
    notes.extend(
        NoteFingerprint(
            note_path=path,
            role=NoteRole.OLD,
            base_fingerprint=fingerprint(note_texts[path]),
        )
        for path in pending_old_paths
    )

    # 规则 1.9：没有待审条目就直接 done，只为留记录。
    has_pending = any(item.status == ItemStatus.PENDING for item in items)
    return RelationProposal(
        proposal_id=proposal_id,
        new_note_path=new_note_path,
        status=ProposalStatus.PENDING if has_pending else ProposalStatus.DONE,
        summary=summary if summary is not None else _default_summary(new_note_path, items),
        analysis_run_id=analysis_run_id,
        notes=notes,
        items=items,
        created_at=created_at,
        finished_at=None if has_pending else created_at,
    )


def build_merge_draft(*, old_body: str, new_body: str, source_link: str) -> str:
    """合并稿的模板拼接（规则 5，Q-003）。

    `old_body`：旧章节正文范围在笔记里的原文（物理行）；`new_body`：新章节的正文（有自己的标题就不含
    标题行）。两者都可以含系统标记行和 \\r\\n，这里会去掉。`source_link` 是 `T(新章节)`。

    1. 旧正文 = `old_body` 去掉系统标记行、去掉首尾空行。
    2. 新段落 = `new_body` 去掉系统标记行后按空行切段；代码围栏不切（围栏里的空行不算分段），
       围栏的判定和执行器同一套正则。
    3. 一段去掉所有空白、转小写后是旧正文同样处理后的子串，就算“旧的里已经有”，不加；
       新段落之间重复的只留第一次。
    4. 没有要加的段落 → 稿子就是旧正文；否则：旧正文、空行、`以下并入自 T(新)：`、空行、
       要加的段落（段间一个空行）。来源只标一次。
    """
    old_lines = _strip_blank_edges([line for line in physical_lines(old_body) if not is_marker_line(line)])
    old_text = "\n".join(old_lines)
    old_key = _squash(old_text)

    additions: list[str] = []
    seen: set[str] = set()
    new_lines = [line for line in physical_lines(new_body) if not is_marker_line(line)]
    for paragraph in _split_paragraphs(new_lines):
        key = _squash(paragraph)
        if key in old_key or key in seen:
            continue
        seen.add(key)
        additions.append(paragraph)

    if not additions:
        return old_text
    return "\n\n".join([old_text, MERGE_SOURCE_LINE.format(target=source_link), *additions])


def pair_dedup_key(pair: JudgedPair) -> str:
    """规则 1.7：`dedup_key(关系, 新笔记路径, 新章节 text, 旧笔记路径, 旧章节 text)`。"""
    return dedup_key(
        Relation(pair.relation),
        pair.new_section.note_path,
        pair.new_section.text,
        pair.old_section.note_path,
        pair.old_section.text,
    )


def filter_new_pairs(
    connection: sqlite3.Connection,
    pairs: Iterable[JudgedPair],
) -> tuple[list[JudgedPair], list[DroppedPair]]:
    """按去重指纹过滤已经提过的章节对（规则 6，Q-009）。只读库，不写。

    库里同一个指纹已有 pending / approved / applied / partial / rejected / recorded 的条目 → 拦下；
    stale / failed / skipped 不拦。同一批里指纹相同的只留第一个。
    要在编译之前调用：条目号和操作编号是按 `pairs` 的顺序推出来的。
    """
    pair_list = list(pairs)
    keys = [pair_dedup_key(pair) for pair in pair_list]
    hits = find_items_by_dedup_keys(connection, keys, statuses=BLOCKING_DEDUP_STATUSES)

    kept: list[JudgedPair] = []
    dropped: list[DroppedPair] = []
    first_index: dict[str, int] = {}
    for index, (pair, key) in enumerate(zip(pair_list, keys)):
        if key in hits:
            dropped.append(
                DroppedPair(
                    index=index,
                    pair=pair,
                    dedup_key=key,
                    reason="already_proposed",
                    hits=tuple(hits[key]),
                )
            )
            continue
        if key in first_index:
            dropped.append(
                DroppedPair(
                    index=index,
                    pair=pair,
                    dedup_key=key,
                    reason="duplicate_in_batch",
                    duplicate_of=first_index[key],
                )
            )
            continue
        first_index[key] = index
        kept.append(pair)
    return kept, dropped


def item_id_for(proposal_id: str, ordinal: int) -> str:
    """规则 1.1：`{proposal_id}_i{ordinal:03d}`。"""
    return f"{proposal_id}_i{ordinal:03d}"


# ---------------------------------------------------------------- 笔记视图：逻辑行、属性区、代码围栏


@dataclass(frozen=True)
class _Frontmatter:
    open_index: int
    # -1 表示没闭合。
    close_index: int


class _NoteView:
    """一篇笔记的逻辑行和安全位置判定。物理行下标从 0 起（= 物理行号 - 1），和执行器一致。"""

    def __init__(self, text: str) -> None:
        self.text = text
        self.norms = physical_lines(text)
        self.logical: list[LogicalLine] = logical_lines(text)
        self.stripped = [line.text.strip() for line in self.logical]
        self.frontmatter = _detect_frontmatter(self.logical, self.norms)
        if self.frontmatter is None:
            fence_start = 0
        elif self.frontmatter.close_index < 0:
            fence_start = len(self.norms)
        else:
            fence_start = self.frontmatter.close_index + 1
        self.fence_open_after = _compute_fence_open_after(self.norms, fence_start)
        self._heading_counts: dict[str, int] = {}
        for index, line in enumerate(self.norms):
            if HEADING_RE.match(line) and not self.in_fence(index):
                key = _heading_key(_heading_text(line))
                self._heading_counts[key] = self._heading_counts.get(key, 0) + 1

    def in_fence(self, index: int) -> bool:
        """物理行 `index` 是否在代码围栏里（前一行之后围栏是开着的）。"""
        return index > 0 and self.fence_open_after[index - 1]

    def heading_used_once(self, heading_text: str) -> bool:
        return self._heading_counts.get(_heading_key(heading_text), 0) == 1

    def physical_index(self, logical_number: int) -> int:
        return self.logical[logical_number - 1].physical - 1

    def logical_text(self, logical_number: int) -> str:
        return "" if logical_number == 0 else self.logical[logical_number - 1].text

    def first_logical_after(self, index: int) -> int:
        """物理行下标 `index` 之后的第一个逻辑行号；没有时返回逻辑行数 + 1。"""
        for line in self.logical:
            if line.physical - 1 > index:
                return line.n
        return len(self.logical) + 1

    # 照 stepExecutor.ts::checkSafePositions 的 gapProblem：gap = 插在物理行下标 gap 之后（-1 = 文件最前）。
    def _gap_unsafe(self, gap: int) -> bool:
        frontmatter = self.frontmatter
        if frontmatter is not None and (frontmatter.close_index < 0 or gap < frontmatter.close_index):
            return True
        return gap >= 0 and self.fence_open_after[gap]

    # 照 stepExecutor.ts::originalInsertionGap：anchor 之后紧跟的空行和标记行里最后一个标记行（没有就是 anchor）。
    def _original_insertion_gap(self, anchor: int) -> int:
        gap = anchor
        for index in range(anchor + 1, len(self.norms)):
            line = self.norms[index]
            if is_marker_line(line):
                gap = index
            elif not is_blank_line(line):
                break
        return gap

    def insert_is_safe(self, line: int) -> bool:
        """`insert_after(line)` 的落点执行器会不会接受（规则 3.2、3.4）。"""
        if line == 0 and self.logical and FRONTMATTER_OPEN_RE.match(self.logical[0].text):
            # 执行器 checkAnchors：line = 0 而第一个逻辑行是属性区开头，算定位不符。
            return False
        anchor = -1 if line == 0 else self.physical_index(line)
        return not (self._gap_unsafe(anchor) or self._gap_unsafe(self._original_insertion_gap(anchor)))

    def replace_is_safe(self, start: int, end: int) -> bool:
        """`replace_lines(start..end)` 的范围执行器会不会接受（规则 3.3）。

        范围前一个缝不在属性区、不在开着的围栏里，范围后一个缝也不在：等价于范围里没有属性区的行，
        并且范围只包含完整的围栏块（状态机在范围开头和结尾都是“关”）。
        """
        first = self.physical_index(start)
        last = self.physical_index(end)
        return not (self._gap_unsafe(first - 1) or self._gap_unsafe(last))


def _detect_frontmatter(logical: list[LogicalLine], norms: list[str]) -> _Frontmatter | None:
    # 照 stepExecutor.ts::detectFrontmatter：第一个逻辑行是 "---"（后面可以有空格）就算开头，
    # 只认正好是 "---" 的物理行作结尾。
    if not logical or not FRONTMATTER_OPEN_RE.match(logical[0].text):
        return None
    open_index = logical[0].physical - 1
    for index in range(open_index + 1, len(norms)):
        if norms[index] == FRONTMATTER_CLOSE:
            return _Frontmatter(open_index=open_index, close_index=index)
    return _Frontmatter(open_index=open_index, close_index=-1)


def _next_fence_state(state: tuple[str, int] | None, line: str) -> tuple[str, int] | None:
    # 照 stepExecutor.ts::computeFenceOpenAfter 的一步。配对按“同一种符号、长度不短于开头”。
    if state is None:
        match = FENCE_OPEN_RE.match(line)
        # 反引号围栏的 info string 里不能有反引号（```code``` 是行内代码，不是围栏）。
        if match and not (match.group(1)[0] == "`" and "`" in match.group(2)):
            return (match.group(1)[0], len(match.group(1)))
        return None
    match = FENCE_CLOSE_RE.match(line)
    if match and match.group(1)[0] == state[0] and len(match.group(1)) >= state[1]:
        return None
    return state


def _compute_fence_open_after(norms: list[str], start_index: int) -> list[bool]:
    """每个物理行之后是否处在没闭合的代码围栏里；`start_index` 之前（属性区）一律 False。"""
    open_after = [False] * len(norms)
    state: tuple[str, int] | None = None
    for index in range(start_index, len(norms)):
        state = _next_fence_state(state, norms[index])
        open_after[index] = state is not None
    return open_after


# ---------------------------------------------------------------- 标题和链接


def _heading_text(line: str) -> str:
    """规则 2.4：去掉开头的 #、首尾空白和结尾的 #。`line` 必须是标题行。"""
    match = HEADING_RE.match(line)
    assert match is not None
    rest = line[match.end(1):].strip(" \t")
    return rest.rstrip("#").strip(" \t")


def _heading_key(heading_text: str) -> str:
    # 判断“同一个标题文本”时忽略大小写和空白差异：往“算作重名、只链到笔记”的方向偏。
    return " ".join(heading_text.split()).casefold()


def _heading_matches_path(line: str, heading_path: str) -> bool:
    """规则 6.5.1：标题行的文本 `t` 满足 `heading_path == t` 或 `heading_path` 以 `" > " + t` 结尾。

    `t` 两种写法都认（本卡补定）：规则 2.4 的写法（去掉开头的 #、首尾空白、结尾的 #），和解析器拼
    `heading_path` 时的写法（# 之后去掉首尾空白，不去结尾的 #）。否则 `## 标题 ##` 这种行永远对不上。
    空的 `t` 不算。
    """
    match = HEADING_RE.match(line)
    assert match is not None
    parser_style = line[match.end(1):].strip()
    return any(
        text and (heading_path == text or heading_path.endswith(" > " + text))
        for text in (_heading_text(line), parser_style)
    )


def _note_link_path(note_path: str) -> str | None:
    """笔记路径去掉结尾的 `.md`；路径里有 # | ^ [ ] 或去掉后为空时返回 None。"""
    path = note_path[: -len(".md")] if note_path.endswith(".md") else note_path
    if not path or any(char in LINK_BREAKING_CHARS for char in path):
        return None
    return path


# ---------------------------------------------------------------- 定位


@dataclass(frozen=True)
class _Located:
    """章节在笔记里的位置：逻辑行号 `start..end`（从 1 起，闭区间，已去掉属性区）。

    `heading` 是自己的标题的逻辑行号（None = 没有自己的标题）；它前面、`start` 起的行是前缀。
    `link_heading` 是链接里用的标题文本（None = 只链到笔记）。
    """

    note_path: str
    view: _NoteView
    start: int
    end: int
    heading: int | None
    link_heading: str | None

    @property
    def has_heading(self) -> bool:
        return self.heading is not None

    @property
    def body_start(self) -> int:
        """正文的第一个逻辑行：有自己的标题时是标题之后（可能 > `end`，即没有正文）；没有时是 `start`。"""
        return self.heading + 1 if self.heading is not None else self.start


def _locate(view: _NoteView, section: SectionInput) -> _Located | None:
    """规则 2.1–2.3、6.5：逐行去掉首尾空白后，找和章节逻辑行完全相同的连续一段；多处取离 `start_line`
    最近的（没有行号提示或最近的不止一处就不猜）；去掉属性区；再找自己的标题。"""
    wanted = [line.text.strip() for line in logical_lines(section.text)]
    if not wanted:
        return None
    count = len(wanted)
    stripped = view.stripped
    candidates = [
        index
        for index in range(len(stripped) - count + 1)
        if stripped[index] == wanted[0] and stripped[index : index + count] == wanted
    ]
    if not candidates:
        return None
    if len(candidates) > 1:
        # 规则 6.5.4：多处相同又没有行号提示，不猜。
        if section.start_line <= 0:
            return None
        distances = [abs(view.logical[index].physical - section.start_line) for index in candidates]
        nearest = min(distances)
        if distances.count(nearest) > 1:
            return None
        start_index = candidates[distances.index(nearest)]
    else:
        start_index = candidates[0]
    start, end = start_index + 1, start_index + count

    # 规则 6.5.3：属性区不算章节内容。范围盖住了（闭合的）属性区，起点挪到属性区结尾之后的第一个逻辑行。
    # 没闭合的属性区不挪：没有“结尾”，而且执行器认为整篇都不安全，后面会报 no_safe_position。
    frontmatter = view.frontmatter
    if (
        frontmatter is not None
        and frontmatter.close_index >= 0
        and view.physical_index(start) <= frontmatter.close_index
    ):
        start = view.first_logical_after(frontmatter.close_index)
        if start > end:
            return None

    heading, link_heading = _own_heading(view, start, end, section.heading_path)
    return _Located(
        note_path=section.note_path,
        view=view,
        start=start,
        end=end,
        heading=heading,
        link_heading=link_heading,
    )


def _own_heading(view: _NoteView, start: int, end: int, heading_path: str | None) -> tuple[int | None, str | None]:
    """规则 6.5.1：返回（自己的标题的逻辑行号，链接里用的标题文本），没有时是 None。

    `heading_path` 不为空：范围里（代码围栏外）第一个文本和 `heading_path` 末级对得上的标题行。
    `heading_path` 为空：范围第一个逻辑行是标题行就算自己的标题，但链接只指到笔记。
    """
    if heading_path:
        for number in range(start, end + 1):
            line = view.logical[number - 1]
            if (
                HEADING_RE.match(line.text)
                and not view.in_fence(line.physical - 1)
                and _heading_matches_path(line.text, heading_path)
            ):
                return number, _heading_text(line.text)
        return None, None
    first = view.logical[start - 1]
    if HEADING_RE.match(first.text) and not view.in_fence(first.physical - 1):
        return start, None
    return None, None


def _link_target(located: _Located) -> str | None:
    """规则 4 的 `T(章节)`；笔记路径不能链接时返回 None。"""
    path = _note_link_path(located.note_path)
    if path is None:
        return None
    heading = located.link_heading
    if (
        heading
        and not any(char in LINK_BREAKING_CHARS for char in heading)
        and located.view.heading_used_once(heading)
    ):
        return f"[[{path}#{heading}]]"
    return f"[[{path}]]"


def _heading_position(located: _Located) -> int:
    """规则 4 / 6.5.2 的 `H(章节)`：有自己的标题 → 标题行（前缀不动）；没有 → 这段第一个逻辑行的
    前一个逻辑行（全文第一行时为 0；起点挪过属性区时就是属性区结尾那一行）。"""
    return located.heading if located.heading is not None else located.start - 1


def _section_phrase(located: _Located) -> str:
    """规则 6.6.2：取代和“已合并到”标记里怎么称呼这一节。

    “这一组有几个标题”= 范围里从自己的标题起、和它同一级、在代码围栏外的标题行个数（没有自己的标题按 1 个）。
    1 个：`这一节`；2 个以上：`从“第一个”到“最后一个”这几节`。标题文本用规则 2.4 的写法，其余照原样。
    """
    if located.heading is None:
        return "这一节"
    view = located.view
    own = HEADING_RE.match(view.logical_text(located.heading))
    assert own is not None
    level = len(own.group(1))
    titles: list[str] = []
    for number in range(located.heading, located.end + 1):
        line = view.logical[number - 1]
        match = HEADING_RE.match(line.text)
        if match and len(match.group(1)) == level and not view.in_fence(line.physical - 1):
            titles.append(_heading_text(line.text))
    if len(titles) < 2:
        return "这一节"
    return f"从“{titles[0]}”到“{titles[-1]}”这几节"


# ---------------------------------------------------------------- 条目


class _CompileFailure(Exception):
    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


def _compile_item(
    *,
    proposal_id: str,
    ordinal: int,
    new_note_path: str,
    note_texts: Mapping[str, str],
    view_of: Callable[[str], _NoteView],
    pair: JudgedPair,
) -> ProposalItem:
    relation = Relation(pair.relation)
    item_id = item_id_for(proposal_id, ordinal)
    base = ProposalItem(
        item_id=item_id,
        ordinal=ordinal,
        relation=relation,
        confidence=pair.confidence,
        risk_level=_RISK_BY_RELATION[relation],
        status=ItemStatus.PENDING,
        reason=pair.reason,
        new_section=_snapshot(pair.new_section),
        old_section=_snapshot(pair.old_section),
        evidence=[
            evidence if isinstance(evidence, ItemEvidence) else ItemEvidence.model_validate(evidence)
            for evidence in pair.evidence
        ],
        dedup_key=pair_dedup_key(pair),
    )
    if relation == Relation.NONE:
        return base.model_copy(update={"status": ItemStatus.RECORDED})

    try:
        ops, draft = _build_ops(
            proposal_id=proposal_id,
            item_id=item_id,
            relation=relation,
            new_note_path=new_note_path,
            note_texts=note_texts,
            view_of=view_of,
            pair=pair,
        )
        item = base.model_copy(update={"ops": ops, "draft": draft})
        try:
            render_ops(item)
        except WritebackValidationError as exc:
            raise _CompileFailure(f"{DETAIL_INVALID_OP_PREFIX}{exc.rule}") from exc
    except _CompileFailure as failure:
        return base.model_copy(update={"status": ItemStatus.FAILED, "status_detail": failure.detail})
    return item


def _build_ops(
    *,
    proposal_id: str,
    item_id: str,
    relation: Relation,
    new_note_path: str,
    note_texts: Mapping[str, str],
    view_of: Callable[[str], _NoteView],
    pair: JudgedPair,
) -> tuple[list[WritebackOp], str | None]:
    new_section, old_section = pair.new_section, pair.old_section
    new_path, old_path = new_section.note_path, old_section.note_path
    if new_path != new_note_path:
        raise _CompileFailure(DETAIL_NEW_NOTE_MISMATCH)
    if new_path == old_path:
        raise _CompileFailure(DETAIL_SAME_NOTE)
    if new_path not in note_texts or old_path not in note_texts:
        raise _CompileFailure(DETAIL_NOTE_MISSING)

    new = _locate(view_of(new_path), new_section)
    if new is None:
        raise _CompileFailure(DETAIL_LOCATE_FAILED_NEW)
    old = _locate(view_of(old_path), old_section)
    if old is None:
        raise _CompileFailure(DETAIL_LOCATE_FAILED_OLD)

    old_op_id = derive_op_id(proposal_id, item_id, old_path)
    new_op_id = derive_op_id(proposal_id, item_id, new_path)
    old_marker = marker_token(old_op_id)
    new_marker = marker_token(new_op_id)

    def target(located: _Located) -> str:
        link = _link_target(located)
        if link is None:
            raise _CompileFailure(DETAIL_UNLINKABLE_PATH)
        return link

    def insert(located: _Located, op_id: str, kind: OpKind, line: int, text: str) -> WritebackOp:
        if not located.view.insert_is_safe(line):
            raise _CompileFailure(DETAIL_NO_SAFE_POSITION)
        return WritebackOp(
            op_id=op_id,
            item_id=item_id,
            note_path=located.note_path,
            kind=kind,
            primitive=OpPrimitive.INSERT_AFTER,
            line=line,
            line_text=located.view.logical_text(line),
            text=text,
        )

    # 条目里的操作：旧笔记的在前，新笔记的在后（规则 4.2）。
    if relation == Relation.LINK:
        target_new, target_old = target(new), target(old)
        ops = [
            insert(old, old_op_id, OpKind.LINK, old.end,
                   f"> [!info] 相关：{target_new}{DRAFT_PLACEHOLDER} {old_marker}"),
            insert(new, new_op_id, OpKind.LINK, new.end,
                   f"> [!info] 相关：{target_old}{DRAFT_PLACEHOLDER} {new_marker}"),
        ]
        # 规则 6.6.1：reason 只留在条目上（面板里显示），不进稿子。
        return ops, LINK_DRAFT_INITIAL

    if relation == Relation.SUPERSEDE:
        target_new = target(new)
        ops = [
            insert(old, old_op_id, OpKind.SUPERSEDE_MARKER, _heading_position(old),
                   f"> [!warning] {_section_phrase(old)}已被 {target_new} 取代 {old_marker}"),
        ]
        return ops, None

    # 合并：旧章节正文换成“已并入”标记 + 合并稿，新章节标题下写“已合并到”。
    target_new, target_old = target(new), target(old)
    # 规则 4.1 / 6.5.2：正文范围从自己的标题之后算到范围末尾，前缀不进范围。
    body_start = old.body_start
    if body_start > old.end:
        raise _CompileFailure(DETAIL_EMPTY_OLD_SECTION)
    old_view = old.view
    if not old_view.replace_is_safe(body_start, old.end):
        raise _CompileFailure(DETAIL_NO_SAFE_POSITION)
    merge_body = WritebackOp(
        op_id=old_op_id,
        item_id=item_id,
        note_path=old_path,
        kind=OpKind.MERGE_BODY,
        primitive=OpPrimitive.REPLACE_LINES,
        line=body_start,
        line_text=old_view.logical_text(body_start),
        end_line=old.end,
        end_text=old_view.logical_text(old.end),
        # 标记行和稿子之间空一行：紧跟在引用块后面的行会被吞进 callout（W2 卡第 2 节）。
        text=f"> [!info] 已并入 {target_new} 的内容 {old_marker}\n\n{DRAFT_PLACEHOLDER}",
    )
    merged_marker = insert(new, new_op_id, OpKind.MERGED_MARKER, _heading_position(new),
                           f"> [!info] {_section_phrase(new)}已合并到 {target_old} {new_marker}")

    old_first = old_view.physical_index(body_start)
    old_last = old_view.physical_index(old.end)
    new_view = new.view
    # 新段落也从自己的标题之后取（规则 6.5.2），前缀不进合并稿；正文为空时切片为空。
    new_first = (
        new_view.physical_index(new.heading) + 1 if new.heading is not None else new_view.physical_index(new.start)
    )
    new_last = new_view.physical_index(new.end)
    draft = build_merge_draft(
        old_body="\n".join(old_view.norms[old_first : old_last + 1]),
        new_body="\n".join(new_view.norms[new_first : new_last + 1]),
        source_link=target_new,
    )
    if _leaves_fence_open(draft):
        # 稿子里带着没闭合的围栏（新章节结尾在围栏里）：写进旧笔记会把后面的内容都吞进代码块，
        # 和“章节结尾在没闭合的围栏里”同样处理（本卡补定，往“多拒”的方向）。
        raise _CompileFailure(DETAIL_NO_SAFE_POSITION)
    return [merge_body, merged_marker], draft


def _snapshot(section: SectionInput) -> SectionSnapshot:
    return SectionSnapshot(
        note_path=section.note_path,
        section_id=section.section_id,
        heading_path=section.heading_path,
        start_line=section.start_line,
        end_line=section.end_line,
        text=section.text,
    )


def _default_summary(new_note_path: str, items: list[ProposalItem]) -> str:
    pending = sum(1 for item in items if item.status == ItemStatus.PENDING)
    recorded = sum(1 for item in items if item.status == ItemStatus.RECORDED)
    failed = sum(1 for item in items if item.status == ItemStatus.FAILED)
    return f"{new_note_path}：待审 {pending} 条，不动 {recorded} 条，无法自动修改 {failed} 条"


# ---------------------------------------------------------------- 合并稿的小工具


def _squash(text: str) -> str:
    """去掉所有空白、转小写（规则 5.3）。"""
    return "".join(text.split()).lower()


def _strip_blank_edges(lines: list[str]) -> list[str]:
    start, end = 0, len(lines)
    while start < end and is_blank_line(lines[start]):
        start += 1
    while end > start and is_blank_line(lines[end - 1]):
        end -= 1
    return lines[start:end]


def _leaves_fence_open(text: str) -> bool:
    state: tuple[str, int] | None = None
    for line in physical_lines(text):
        state = _next_fence_state(state, line)
    return state is not None


def _split_paragraphs(lines: list[str]) -> list[str]:
    """按空行切段；代码围栏开着的时候空行不切（围栏整块留在一段里）。"""
    paragraphs: list[str] = []
    current: list[str] = []
    fence: tuple[str, int] | None = None

    def flush() -> None:
        body = _strip_blank_edges(current)
        if body:
            paragraphs.append("\n".join(body))
        current.clear()

    for line in lines:
        if fence is None and is_blank_line(line):
            flush()
            continue
        current.append(line)
        fence = _next_fence_state(fence, line)
    flush()
    return paragraphs
