"""互链少提的四条规则（W11）：两篇笔记之间有没有链接、文件名是不是以日期开头、按顺序应用规则。

全是纯函数：不读盘、不连库、不调模型。线上分析（`analyze._Run._compile`）和冻结数据上的报表
（`eval/relations/link_rules_report.py`）用同一份实现。规则编号指 W11 卡“任务方案与取舍”第 0–2 节。

四条规则只管关系是互链的章节对，合并、取代、不动原样通过；顺序固定，一对只记在最先命中的那一条上：

    P1 already_linked   两篇之间已经有链接（新笔记链到旧笔记，或旧笔记链到新笔记）
    P2 low_confidence   把握低于门槛（没有把握值的按低于门槛算；门槛是 0 时这条不起作用）
    P3 diary            新旧两篇的文件名都以日期开头（流水账之间）
    P4 same_old_note    同一篇旧笔记只留把握最高的一对（没有把握值的排最后，并列留靠前的）；两篇之间已经提过
                        一条互链的（调用方给的 `occupied_old_notes`），这次的互链一条都不留

卡里没写、这里补定的（都在 W11 的报告里列出）：
- 认“已有链接”时，结尾是 `.md` 的目标一定算笔记，不再看“别的扩展名”（`笔记.v2.md` 不当成附件）。
- 表格里转义了竖线的双链 `[[目标\\|显示名]]`：竖线前那个反斜杠不算目标的一部分。
- Markdown 链接的地址以 `./`、`../`、`/` 开头时，解析出的库内路径和 `other_path` 整条比（不再按
  “只写文件名”或“只写路径后半段”放宽）。
- 文件名以日期开头只认卡里列的写法；年加月只认 `2026-11` 和 `2026年11月`（`2026.11`、`2026_11` 不算），
  周只认 `2026-W48` 这种（周数一到两位）。日期后面紧跟别的数字也算（`202611261530` 以 8 位数字开头）。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
import math
import re
import unicodedata
from urllib.parse import unquote

from app.writeback.compile import _next_fence_state
from app.writeback.fingerprint import physical_lines


# ---------------------------------------------------------------- 常量

DEFAULT_LINK_MIN_CONFIDENCE = 0.6

LINK_RELATION = "link"

RULE_ALREADY_LINKED = "already_linked"
RULE_LOW_CONFIDENCE = "low_confidence"
RULE_DIARY = "diary"
RULE_SAME_OLD_NOTE = "same_old_note"
RULE_ORDER = (RULE_ALREADY_LINKED, RULE_LOW_CONFIDENCE, RULE_DIARY, RULE_SAME_OLD_NOTE)

# 双链和嵌入：`[[…]]` / `![[…]]`，里面不能有方括号、不能跨行。
_WIKILINK_RE = re.compile(r"!?\[\[([^\[\]\n]+?)\]\]")
# Markdown 链接（不含图片）：`[字](地址)`、`[字](地址 "标题")`、`[字](<带空格的 地址>)`。
# 地址：尖括号里的任意字符（不含尖括号和换行），或者不含空白的一串（允许一层成对的圆括号）。
_MD_LINK_RE = re.compile(
    r"(?<!!)\[[^\]\n]*\]\(\s*"
    r"(?:<([^<>\n]*)>|((?:[^\s()]|\([^\s()]*\))+))"
    r"(?:\s+(?:\"[^\"\n]*\"|'[^'\n]*'|\([^()\n]*\)))?"
    r"\s*\)"
)
# 行内代码：一串反引号开头，同样长度的一串反引号结尾。
_INLINE_CODE_RE = re.compile(r"(?<!`)(`+)(?!`)(.+?)(?<!`)\1(?!`)")
# 协议开头（http:、mailto:、obsidian: 这类）的地址不算笔记链接。
_SCHEME_RE = re.compile(r"[a-zA-Z][a-zA-Z0-9+.-]*:")
# 最后一段的“别的扩展名”：2–5 位字母数字、不是纯数字。
_ATTACHMENT_EXT_RE = re.compile(r"\.([A-Za-z0-9]{2,5})\Z")
_MD_SUFFIX = ".md"

# 文件名开头的日期（只用 ASCII 数字）：
#   2026-11-26 / 2026.11.26 / 2026_11_26（同一种分隔符）、20261126、2026-11、2026年11月（含 2026年11月26日）、2026-W48
_DIARY_NAME_RE = re.compile(
    r"[0-9]{4}(?:"
    r"(?P<sep>[-._])[0-9]{1,2}(?P=sep)[0-9]{1,2}"
    r"|[0-9]{4}"
    r"|-[0-9]{1,2}"
    r"|年[0-9]{1,2}月"
    r"|-W[0-9]{1,2}"
    r")"
)


# ---------------------------------------------------------------- 两篇笔记之间有没有链接（第 1 节）


def note_links_to(text: str, own_path: str, other_path: str) -> bool:
    """`text`（路径为 `own_path` 的笔记全文）里有没有指向 `other_path` 的链接。

    两个路径都是库内相对路径（正斜杠，带 `.md`）。围栏代码块和行内代码里的不算，属性区里的照常算。
    认双链（含嵌入）和 Markdown 链接（不含图片），比较时两边都做 Unicode NFC 规范化、不分大小写。
    文件名相同的笔记有多篇时可能误判成“已有链接”（卡第 1 节第 5 条，接受）。
    """
    other = _comparable(_strip_md(other_path))
    other_name = other.rsplit("/", 1)[-1]
    own_folder = own_path.rsplit("/", 1)[0] if "/" in own_path else ""
    for line in _scannable_lines(text):
        for match in _WIKILINK_RE.finditer(line):
            target = _wikilink_target(match.group(1))
            if target and _matches(target, other, other_name):
                return True
        # 先把双链抹掉，免得 `[[甲]](注)` 里的 `[甲](注)` 被当成 Markdown 链接。
        rest = _WIKILINK_RE.sub(" ", line)
        for match in _MD_LINK_RE.finditer(rest):
            raw = match.group(1) if match.group(1) is not None else match.group(2)
            if _markdown_link_hits(raw, own_folder, other, other_name):
                return True
    return False


def _scannable_lines(text: str) -> list[str]:
    """去掉围栏代码块（围栏行本身也去掉）和行内代码之后的各行。围栏的判定和编译器、插件执行器同一套。"""
    lines: list[str] = []
    state: tuple[str, int] | None = None
    for line in physical_lines(text):
        before = state
        state = _next_fence_state(state, line)
        if before is not None or state is not None:
            continue
        lines.append(_INLINE_CODE_RE.sub(" ", line))
    return lines


def _wikilink_target(inner: str) -> str:
    """目标 = 第一个 `|` 之前、再取第一个 `#` 之前的部分，去掉首尾空白。"""
    target = inner.split("|", 1)[0]
    if "|" in inner and target.endswith("\\"):
        target = target[:-1]  # 表格里写成 `[[目标\|显示名]]`
    return target.split("#", 1)[0].strip()


def _markdown_link_hits(raw: str, own_folder: str, other: str, other_name: str) -> bool:
    raw = raw.strip()
    if not raw or raw.startswith("#") or _SCHEME_RE.match(raw):
        return False
    target = unquote(raw).split("#", 1)[0].strip()
    if not target:
        return False
    normalized = _normalize_target(target)
    if normalized is None:
        return False
    if normalized.startswith(("./", "../")):
        resolved = _resolve(own_folder, normalized)
    elif normalized.startswith("/"):
        resolved = _resolve("", normalized.lstrip("/"))
    else:
        return _matches(target, other, other_name)
    return resolved is not None and _comparable(resolved) == other


def _normalize_target(target: str) -> str | None:
    """第 1 节第 3 条：反斜杠换成正斜杠；结尾的 `.md`（不分大小写）去掉；最后一段带别的扩展名的是附件
    （返回 None）。"""
    target = target.replace("\\", "/")
    if target.casefold().endswith(_MD_SUFFIX):
        return target[: -len(_MD_SUFFIX)]
    extension = _ATTACHMENT_EXT_RE.search(target.rsplit("/", 1)[-1])
    if extension is not None and not extension.group(1).isdigit():
        return None
    return target


def _matches(target: str, other: str, other_name: str) -> bool:
    """第 1 节第 4 条：目标里没有 `/` 时比文件名；有 `/` 时等于 `other`，或 `other` 以 `/` 加目标结尾。"""
    normalized = _normalize_target(target)
    if normalized is None:
        return False
    wanted = _comparable(normalized.strip())
    if not wanted:
        return False
    if "/" not in wanted:
        return wanted == other_name
    return wanted == other or other.endswith("/" + wanted)


def _resolve(folder: str, relative: str) -> str | None:
    """把 `relative`（可以带 `.`、`..`）接在库内文件夹 `folder` 后面；出了库的范围返回 None。"""
    parts = [part for part in folder.split("/") if part]
    for part in relative.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            if not parts:
                return None
            parts.pop()
            continue
        parts.append(part)
    return "/".join(parts) if parts else None


def _strip_md(path: str) -> str:
    return path[: -len(_MD_SUFFIX)] if path.casefold().endswith(_MD_SUFFIX) else path


def _comparable(text: str) -> str:
    return unicodedata.normalize("NFC", text).casefold()


# ---------------------------------------------------------------- 文件名是不是以日期开头（第 2 节）


def is_diary_name(path: str) -> bool:
    """文件名（不看文件夹）以日期开头：`2026-11-26`、`2026.11.26`、`2026_11_26`、`20261126`、`2026-11`、
    `2026年11月`、`2026年11月26日`、`2026-W48`；月和日可以是一位数。`2026年度总结` 不算。"""
    name = path.rsplit("/", 1)[-1]
    return _DIARY_NAME_RE.match(name) is not None


# ---------------------------------------------------------------- 门槛


def check_min_confidence(value: float) -> float:
    """门槛必须是 0 到 1 之间（含两端）的数；不是时抛 `ValueError`（NaN、无穷也算不是）。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"min_confidence must be a number in [0, 1], got {value!r}")
    value = float(value)
    if math.isnan(value) or not 0.0 <= value <= 1.0:
        raise ValueError(f"min_confidence must be a number in [0, 1], got {value!r}")
    return value


def min_confidence_pct(value: float) -> int:
    """门槛乘 100 后四舍五入成整数（0.6 → 60，0.625 → 63）。按十进制算，避免 0.575 × 100 = 57.4999… 这类误差。"""
    value = check_min_confidence(value)
    return int((Decimal(repr(value)) * 100).quantize(Decimal(1), rounding=ROUND_HALF_UP))


def is_low_confidence(confidence: float | None, min_confidence: float) -> bool:
    """P2：门槛是 0 时一律不算；否则没有把握值或者把握小于门槛的算（等于门槛的不算）。"""
    if min_confidence == 0:
        return False
    return confidence is None or confidence < min_confidence


# ---------------------------------------------------------------- 应用规则


@dataclass(frozen=True)
class LinkCandidate:
    """规则的输入：一个章节对。`already_linked` 由调用方用 `note_links_to` 两个方向算好；算不了
    （笔记读不出来）时给 False。"""

    relation: str  # "merge" / "supersede" / "link" / "none"
    new_note_path: str
    old_note_path: str
    confidence: float | None
    already_linked: bool


@dataclass(frozen=True)
class LinkRuleResult:
    """`keep[i]` 是第 i 个输入留不留；`dropped_by[i]` 是去掉它的规则名（`RULE_ORDER` 之一，留下的为 None）。
    四个计数是各条规则去掉的对数，一对只记在最先命中的那一条上。"""

    keep: tuple[bool, ...]
    dropped_by: tuple[str | None, ...]
    already_linked: int
    low_confidence: int
    diary: int
    same_old_note: int


def apply_link_rules(
    candidates: Sequence[LinkCandidate],
    *,
    min_confidence: float,
    occupied_old_notes: frozenset[str] = frozenset(),
) -> LinkRuleResult:
    """一次处理一篇新笔记的全部候选（卡第 2 节）。关系不是互链的全部保留、不计数；输入的相对顺序不变。
    `min_confidence` 不在 0 到 1 之间抛 `ValueError`。

    `occupied_old_notes`：和这篇新笔记之间已经提过一条互链的旧笔记路径（线上分析里是去重拦下的互链的旧笔记）。
    过了 P1–P3 的互链如果指向其中一篇，P4 直接去掉它（记在 `same_old_note` 上，不参与“每组留一个”的比较）。
    不传时没有这一步。"""
    min_confidence = check_min_confidence(min_confidence)
    dropped_by: list[str | None] = [None] * len(candidates)
    for index, candidate in enumerate(candidates):
        if candidate.relation != LINK_RELATION:
            continue
        if candidate.already_linked:
            dropped_by[index] = RULE_ALREADY_LINKED
        elif is_low_confidence(candidate.confidence, min_confidence):
            dropped_by[index] = RULE_LOW_CONFIDENCE
        elif is_diary_name(candidate.new_note_path) and is_diary_name(candidate.old_note_path):
            dropped_by[index] = RULE_DIARY

    remaining: list[int] = []
    for index, rule in enumerate(dropped_by):
        if rule is not None:
            continue
        candidate = candidates[index]
        if candidate.relation == LINK_RELATION and candidate.old_note_path in occupied_old_notes:
            dropped_by[index] = RULE_SAME_OLD_NOTE
        else:
            remaining.append(index)
    for index in same_old_note_drops(candidates, remaining):
        dropped_by[index] = RULE_SAME_OLD_NOTE

    return LinkRuleResult(
        keep=tuple(rule is None for rule in dropped_by),
        dropped_by=tuple(dropped_by),
        already_linked=dropped_by.count(RULE_ALREADY_LINKED),
        low_confidence=dropped_by.count(RULE_LOW_CONFIDENCE),
        diary=dropped_by.count(RULE_DIARY),
        same_old_note=dropped_by.count(RULE_SAME_OLD_NOTE),
    )


def same_old_note_drops(candidates: Sequence[LinkCandidate], indices: Sequence[int]) -> list[int]:
    """P4：`indices` 指到的候选里的互链按 `old_note_path` 分组，每组留把握最高的一个（没有把握值的排最后，
    并列留下标小的），返回其余的下标（从小到大）。"""
    best: dict[str, int] = {}
    dropped: list[int] = []
    for index in sorted(indices):
        candidate = candidates[index]
        if candidate.relation != LINK_RELATION:
            continue
        current = best.get(candidate.old_note_path)
        if current is None:
            best[candidate.old_note_path] = index
        elif _rank(candidate) > _rank(candidates[current]):
            dropped.append(current)
            best[candidate.old_note_path] = index
        else:
            dropped.append(index)
    return sorted(dropped)


def _rank(candidate: LinkCandidate) -> float:
    return candidate.confidence if candidate.confidence is not None else -math.inf
